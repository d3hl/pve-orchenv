#!/usr/bin/python
# -*- coding: utf-8 -*-
"""Provision, start or destroy the worker or OpenBot VM on Proxmox VE.

The module talks to the Proxmox API with the standard library only. TLS is always
verified against the CA file at ``ca_file``: the SSL context keeps hostname checking
and ``CERT_REQUIRED``, redirects are never followed and no proxy is consulted. The API
token secret comes from the play's environment lookup, is ``no_log`` and any response
or result that contains it is withheld.

Two fixed VM types exist: the worker (4 cores, 8192 MiB, 60 GiB, ``orca-worker`` tag)
and OpenBot (4 cores, 4096 MiB, 60 GiB, ``openbot`` tag). Every action first proves
from the token's own permission map and ACL list that it can see every guest, then
finds the VM by VMID, name and its type's tag. An existing VM is only changed when the
identity matches; unsafe drift is an error. A create only uses an operator-staged
image on import-capable storage and never downloads anything.
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import re
import ssl
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ansible.module_utils.basic import AnsibleModule

CEILING_MIB = 13312
E2E_VMIDS = frozenset({9901, 9902, 9903})

MIB = 1024 * 1024
GIB = 1024 * MIB

VOLID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*:import/[A-Za-z0-9._+-]+\.(?:qcow2|raw)$")
TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*![A-Za-z0-9][A-Za-z0-9._-]*$")
SECRET_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STORAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,62}$")
BRIDGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,62}$")
CIUSER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
SSH_KEY_RE = re.compile(r"^(?:ssh|ecdsa|sk)-[A-Za-z0-9@._+-]+ [A-Za-z0-9+/=]+(?: [^\r\n]*)?$")
DEVICE_KEY_RE = re.compile(
    r"^(?:scsi|virtio|sata|ide|net|hostpci|usb|unused|efidisk|tpmstate|serial|parallel)\d+$"
)
ALLOWED_DEVICE_KEYS = frozenset({"scsi0", "ide2", "net0", "serial0"})
FORBIDDEN_KEYS = ("cicustom", "args", "hookscript", "template")
SIZE_UNITS = {"M": MIB, "G": GIB, "T": 1024 * GIB}
MAX_DETAIL = 300
WITHHELD = "<withheld: contains the token secret>"
NOT_JSON = "<body is not JSON>"
RESULT_WITHHELD = "the result contains the token secret and was withheld"
SECRET_VIEW_RE = re.compile(r"[^0-9a-z]")
UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _secret_view(text: str) -> str:
    """The lower-case alphanumeric view used to compare secret echoes."""
    return SECRET_VIEW_RE.sub("", text.casefold())


def _decode_unicode_escapes(text: str) -> str:
    """Decode JSON ``\\uXXXX`` escapes once."""
    return UNICODE_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), text)


def _decoded_candidates(text: str) -> Iterator[str]:
    """The text and up to five rounds of percent, HTML and Unicode decoding."""
    yield text
    current = text
    for _ in range(5):
        start = current
        for decode in (urllib.parse.unquote, html.unescape, _decode_unicode_escapes):
            current = decode(current)
            yield current
        if current == start:
            break


def _contains_secret(secret: str, text: str) -> bool:
    """Whether ``text`` reveals the token secret in any case or encoding."""
    if not isinstance(secret, str) or not isinstance(text, str):
        return False
    needle = _secret_view(secret)
    if not needle:
        return False
    return any(needle in _secret_view(candidate) for candidate in _decoded_candidates(text))


class WorkerError(Exception):
    """A refusal or failure that is safe to report to the operator."""


@dataclass(frozen=True)
class VmType:
    """The fixed size and identity of one VM type."""

    label: str
    cores: int
    memory_mib: int
    disk_gib: int
    tag: str


VM_TYPES: dict[str, VmType] = {
    "worker": VmType("worker", 4, 8192, 60, "orca-worker"),
    "openbot": VmType("OpenBot", 4, 4096, 60, "openbot"),
}


@dataclass(frozen=True)
class Peer:
    """The optional identity of the other VM allowed to start on boot."""

    vmid: int
    name: str
    tag: str


@dataclass(frozen=True)
class Settings:
    """The operator-declared VM configuration."""

    node: str
    vmid: int
    name: str
    storage: str
    bridge: str
    image_volid: str
    image_size: int
    ci_user: str
    ssh_key: str
    ipv4_cidr: str
    gateway: str
    nameserver: str
    vm_type: VmType = VM_TYPES["worker"]
    peer: Peer | None = None


@dataclass(frozen=True)
class Guest:
    """One guest row from the node's qemu or lxc list."""

    vmid: int
    kind: str
    name: str
    tags: tuple[str, ...]
    status: str
    maxmem: int | None


class Api:
    """A small Proxmox API client that verifies TLS and never leaks the token."""

    def __init__(
        self,
        url: str,
        ca_file: str,
        token_id: str,
        token_secret: str,
        timeout: float = 30,
    ) -> None:
        if not isinstance(token_id, str) or not TOKEN_ID_RE.fullmatch(token_id):
            raise WorkerError("token_id must look like <user>@<realm>!<tokenname>")
        if not isinstance(token_secret, str) or not SECRET_RE.fullmatch(token_secret):
            raise WorkerError("token_secret must be a UUID")
        if not isinstance(ca_file, str) or not ca_file.strip():
            raise WorkerError("ca_file must name the Proxmox CA certificate file")
        self.host, self.port, self.prefix = self._parse_url(url)
        self.ca_file = ca_file
        self.token_id = token_id
        self.token_secret = token_secret
        self.timeout = timeout

    @staticmethod
    def _parse_url(url: str) -> tuple[str, int | None, str]:
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            raise WorkerError("api_url is not a valid URL") from None
        if parts.scheme != "https":
            raise WorkerError("api_url must use https")
        if parts.username is not None or parts.password is not None:
            raise WorkerError("api_url must not contain user information")
        if parts.query or parts.fragment or "?" in url or "#" in url:
            raise WorkerError("api_url must not contain a query or fragment")
        if not parts.hostname:
            raise WorkerError("api_url must name a host")
        try:
            port = parts.port
        except ValueError:
            raise WorkerError("api_url has an invalid port") from None
        return parts.hostname, port, parts.path.rstrip("/")

    def _redact(self, text: str) -> str:
        """Withhold a transport error that contains the secret in any encoding."""
        return WITHHELD if _contains_secret(self.token_secret, text) else text

    def _detail(self, text: str, body: bool = False) -> str:
        """Show a short, readable JSON body and never raw non-JSON bytes."""
        if body:
            try:
                value = json.loads(text)
                text = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError, RecursionError):
                return NOT_JSON
        return text[:MAX_DETAIL]

    def request(self, method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        """Run one API request and return the JSON ``data`` value."""
        method = method.upper()
        if method not in ("GET", "POST", "PUT", "DELETE"):
            raise WorkerError(f"unsupported HTTP method {method!r}")
        if not path.startswith("/"):
            raise WorkerError(f"invalid API path {path!r}")
        headers = {
            "Accept": "application/json",
            "Authorization": f"PVEAPIToken={self.token_id}={self.token_secret}",
        }
        target = f"{self.prefix}/api2/json{path}"
        body = None
        if params:
            encoded = urllib.parse.urlencode(params, doseq=True)
            if method in ("GET", "DELETE"):
                target = f"{target}?{encoded}"
            else:
                body = encoded.encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"

        connection = None
        status = 0
        reason = ""
        text = ""
        try:
            context = ssl.create_default_context(cafile=self.ca_file)
            connection = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.timeout, context=context
            )
            connection.request(method, target, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            reason = response.reason or ""
            text = response.read().decode("utf-8", "replace")
        except ValueError:
            raise WorkerError(
                f"{method} {path} was refused by the HTTP client: invalid request value"
            ) from None
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise WorkerError(
                self._redact(f"{method} {path} failed: {type(exc).__name__}: {exc}")
            ) from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass

        parsed: Any = None
        parsed_ok = False
        try:
            parsed = json.loads(text)
            parsed_ok = True
        except (TypeError, ValueError, RecursionError):
            parsed_ok = False

        tainted = _contains_secret(self.token_secret, reason) or _contains_secret(
            self.token_secret, text
        )
        if parsed_ok:
            try:
                serialised = json.dumps(parsed, ensure_ascii=False)
            except (TypeError, ValueError, RecursionError):
                serialised = text
            tainted = tainted or _contains_secret(self.token_secret, serialised)
        if tainted:
            if _contains_secret(self.token_secret, path):
                message = (
                    f"{method}: the response contains the token secret and was withheld"
                )
            else:
                message = (
                    f"{method} {path}: the response contains the token secret "
                    "and was withheld"
                )
            raise WorkerError(message) from None

        if status != 200:
            detail = (
                f"{method} {path} returned HTTP {status} "
                f"{self._detail(reason)}: {self._detail(text, body=True)}"
            )
            raise WorkerError(detail)
        if not parsed_ok:
            raise WorkerError(
                f"{method} {path} returned HTTP {status} {self._detail(reason)} "
                f"with invalid JSON: {self._detail(text, body=True)}"
            ) from None
        if not isinstance(parsed, dict) or "data" not in parsed:
            raise WorkerError(
                f"{method} {path} returned HTTP {status} {self._detail(reason)} "
                f"without a data object: {self._detail(text, body=True)}"
            )
        return parsed["data"]


def validate_settings(settings: Settings) -> None:
    """Reject values that could inject comma-separated Proxmox options."""
    for label, value, pattern in (
        ("node", settings.node, NODE_RE),
        ("name", settings.name, NAME_RE),
        ("storage", settings.storage, STORAGE_RE),
        ("bridge", settings.bridge, BRIDGE_RE),
        ("ci_user", settings.ci_user, CIUSER_RE),
    ):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise WorkerError(f"{label} {value!r} is not a safe {settings.vm_type.label} VM value")
    if not VOLID_RE.fullmatch(settings.image_volid or ""):
        raise WorkerError(f"image_volid {settings.image_volid!r} is not an import volume name")
    if isinstance(settings.image_size, bool) or not isinstance(settings.image_size, int) or settings.image_size <= 0:
        raise WorkerError("image_size must be a positive integer number of bytes")
    if not isinstance(settings.ssh_key, str) or not SSH_KEY_RE.fullmatch(settings.ssh_key):
        raise WorkerError("ssh_key must be one line of a supported public key")
    try:
        ipaddress.IPv4Interface(settings.ipv4_cidr)
    except ValueError:
        raise WorkerError(f"ipv4_cidr {settings.ipv4_cidr!r} is not a valid IPv4 interface") from None
    for label, value in (("gateway", settings.gateway), ("nameserver", settings.nameserver)):
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            raise WorkerError(f"{label} {value!r} is not a valid IPv4 address") from None


def validate_vmid(vmid: int) -> None:
    """Refuse the e2e VMIDs and the reserved low range before any API call."""
    if isinstance(vmid, bool) or not isinstance(vmid, int):
        raise WorkerError("vmid must be an integer")
    if vmid in E2E_VMIDS:
        raise WorkerError(f"refusing to touch e2e VMID {vmid}")
    if vmid < 100:
        raise WorkerError(f"refusing to touch reserved VMID {vmid}")


def parse_peer(
    vm_type: str,
    vmid: int,
    name: str,
    peer_vmid: str | None,
    peer_name: str | None,
) -> Peer | None:
    """Validate the optional peer VM identity for this VM type."""
    if vm_type not in VM_TYPES:
        raise WorkerError(f"unknown vm_type {vm_type!r}")
    raw_vmid = "" if peer_vmid is None else peer_vmid
    raw_name = "" if peer_name is None else peer_name
    if not isinstance(raw_vmid, str) or not isinstance(raw_name, str):
        raise WorkerError("peer_vmid and peer_name must be strings")
    raw_vmid = raw_vmid.strip()
    raw_name = raw_name.strip()
    if not raw_vmid and not raw_name:
        return None
    if not raw_vmid or not raw_name:
        raise WorkerError("peer_vmid and peer_name must both be set, or both be empty")
    if not re.fullmatch(r"[1-9][0-9]*", raw_vmid, flags=re.ASCII):
        raise WorkerError(f"peer_vmid {raw_vmid!r} must be a positive integer")
    try:
        peer_vmid_int = int(raw_vmid)
    except ValueError:
        raise WorkerError(f"peer_vmid {raw_vmid!r} must be a positive integer") from None
    validate_vmid(peer_vmid_int)
    if not NAME_RE.fullmatch(raw_name):
        raise WorkerError(f"peer_name {raw_name!r} is not a safe VM name")
    if peer_vmid_int == vmid:
        raise WorkerError(
            f"peer_vmid {peer_vmid_int} must differ from this VM's vmid {vmid}"
        )
    if raw_name == name:
        raise WorkerError(
            f"peer_name {raw_name!r} must differ from this VM's name {name!r}"
        )
    peer_key = "openbot" if vm_type == "worker" else "worker"
    return Peer(peer_vmid_int, raw_name, VM_TYPES[peer_key].tag)


def _validate_permission_map(data: Any) -> dict[str, dict[str, int]]:
    """Require the token's complete privilege map with integer propagation flags."""
    if not isinstance(data, dict):
        raise WorkerError("the token permission map is not an object")
    permissions: dict[str, dict[str, int]] = {}
    for path, privileges in data.items():
        if not isinstance(path, str) or not path.startswith("/"):
            raise WorkerError("the token permission map has a malformed path")
        if not isinstance(privileges, dict):
            raise WorkerError(f"the token permission map entry for {path} is not an object")
        checked: dict[str, int] = {}
        for privilege, value in privileges.items():
            if not isinstance(privilege, str) or not privilege:
                raise WorkerError(
                    f"the token permission map entry for {path} has a malformed privilege"
                )
            if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
                raise WorkerError(
                    f"the token permission map entry for {path} has a malformed value"
                )
            checked[privilege] = value
        permissions[path] = checked
    return permissions


def _validate_acl(entries: Any, permissions: dict[str, dict[str, int]]) -> None:
    """Require the complete, well-formed ACL list and every guest path in the map."""
    if not isinstance(entries, list):
        raise WorkerError("the token ACL list is not a list")
    if not entries:
        raise WorkerError("the token ACL list is empty")
    checked: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise WorkerError("the token ACL list has a malformed entry")
        path = entry.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            raise WorkerError("the token ACL list has an entry with a malformed path")
        if entry.get("type") not in ("user", "group", "token"):
            raise WorkerError(f"the token ACL entry for {path} has a malformed type")
        ugid = entry.get("ugid")
        if not isinstance(ugid, str) or not ugid:
            raise WorkerError(f"the token ACL entry for {path} has a malformed ugid")
        roleid = entry.get("roleid")
        if not isinstance(roleid, str) or not roleid:
            raise WorkerError(f"the token ACL entry for {path} has a malformed roleid")
        propagate = entry.get("propagate")
        if isinstance(propagate, bool) or not isinstance(propagate, int) or propagate not in (0, 1):
            raise WorkerError(f"the token ACL entry for {path} has a malformed propagate value")
        checked.append(entry)
    if not any(entry["path"] in ("/vms", "/") for entry in checked):
        raise WorkerError("the token ACL list does not include /vms")
    if not any(entry["path"] in ("/access", "/") for entry in checked):
        raise WorkerError("the token ACL list does not include /access")
    for entry in checked:
        path = entry["path"]
        if path.startswith("/vms/"):
            privileges = permissions.get(path)
            if not privileges or privileges.get("VM.Audit") != 1:
                raise WorkerError(
                    f"the token cannot audit every VM: the ACL lists {path} "
                    "without propagating VM.Audit"
                )
        if entry["roleid"] == "NoAccess" and (path == "/pool" or path.startswith("/pool/")):
            raise WorkerError(
                f"the token ACL has NoAccess at {path}, which can hide guests"
            )


def require_full_visibility(api: Api) -> None:
    """Refuse unless the token can audit every guest and its own ACL list."""
    data = api.request("GET", "/access/permissions")
    permissions = _validate_permission_map(data)
    vms = permissions.get("/vms")
    if not vms or vms.get("VM.Audit") != 1:
        raise WorkerError("the token cannot audit every VM: /vms lacks propagating VM.Audit")
    access = permissions.get("/access")
    if access is None or "Sys.Audit" not in access:
        raise WorkerError("the token cannot audit access control: /access lacks Sys.Audit")
    for path, privileges in permissions.items():
        if path.startswith("/vms/") and privileges.get("VM.Audit") != 1:
            raise WorkerError(f"the token cannot audit every VM: {path} lacks propagating VM.Audit")
    entries = api.request("GET", "/access/acl")
    _validate_acl(entries, permissions)


def split_tags(value: Any) -> tuple[str, ...]:
    """Split a Proxmox tag string on semicolons, commas and spaces."""
    if value is None:
        return ()
    if not isinstance(value, str):
        raise WorkerError("a tag list is not a string")
    return tuple(part for part in re.split(r"[;, ]+", value.strip()) if part)


def list_guests(api: Api, node: str) -> list[Guest]:
    """Return every VM and container the token can list on the node."""
    guests: list[Guest] = []
    seen: set[int] = set()
    for kind in ("qemu", "lxc"):
        rows = api.request("GET", f"/nodes/{node}/{kind}")
        if not isinstance(rows, list):
            raise WorkerError(f"the {kind} guest list is not a list")
        for row in rows:
            if not isinstance(row, dict):
                raise WorkerError(f"the {kind} guest list has a malformed row")
            raw_vmid = row.get("vmid")
            if isinstance(raw_vmid, bool):
                raise WorkerError("a guest row has a malformed vmid")
            if isinstance(raw_vmid, int):
                vmid = raw_vmid
            elif isinstance(raw_vmid, str) and raw_vmid.isdigit():
                vmid = int(raw_vmid)
            else:
                raise WorkerError("a guest row has a malformed vmid")
            status = row.get("status")
            if not isinstance(status, str):
                raise WorkerError(f"guest {vmid} has no readable status")
            name = row.get("name", "")
            if name is None:
                name = ""
            if not isinstance(name, str):
                raise WorkerError(f"guest {vmid} has a malformed name")
            tags = split_tags(row.get("tags"))
            maxmem: int | None = None
            if "maxmem" in row:
                raw_maxmem = row["maxmem"]
                if isinstance(raw_maxmem, bool) or not isinstance(raw_maxmem, int) or raw_maxmem <= 0:
                    raise WorkerError(f"guest {vmid} has an unreadable maxmem")
                maxmem = raw_maxmem
            if vmid in seen:
                raise WorkerError(f"guest VMID {vmid} is listed more than once")
            seen.add(vmid)
            guests.append(Guest(vmid, kind, name, tags, status, maxmem))
    return guests


def find_worker(api: Api, settings: Settings, guests: list[Guest]) -> tuple[Guest, dict] | None:
    """Return the matching guest and its config, or None if it is absent."""
    mine = [guest for guest in guests if guest.vmid == settings.vmid]
    for guest in guests:
        if guest.vmid == settings.vmid:
            continue
        if guest.name == settings.name:
            raise WorkerError(
                f"VMID {guest.vmid} already uses the {settings.vm_type.label} name {settings.name!r}"
            )
        if settings.vm_type.tag in guest.tags:
            raise WorkerError(
                f"VMID {guest.vmid} already carries the {settings.vm_type.tag} tag"
            )
    if not mine:
        return None
    guest = mine[0]
    if guest.kind != "qemu":
        raise WorkerError(f"VMID {settings.vmid} is a {guest.kind} container, not a VM")
    config = api.request("GET", f"/nodes/{settings.node}/qemu/{settings.vmid}/config")
    if not isinstance(config, dict):
        raise WorkerError(f"VM {settings.vmid} configuration is not an object")
    lock = config.get("lock")
    if lock:
        raise WorkerError(
            f"VM {settings.vmid} is locked by {lock!r}: an operation is running or was "
            "interrupted, and nothing was changed"
        )
    if str(config.get("name", "")) != settings.name:
        raise WorkerError(
            f"VM {settings.vmid} has name {config.get('name')!r}, not {settings.name!r}"
        )
    if settings.vm_type.tag not in split_tags(config.get("tags")):
        raise WorkerError(f"VM {settings.vmid} does not carry the {settings.vm_type.tag} tag")
    return guest, config


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _ssh_matches(value: Any, key: str) -> bool:
    if not isinstance(value, str):
        return False
    return urllib.parse.unquote(value).strip() == key.strip()


def _kv(value: Any) -> dict[str, str] | None:
    if not isinstance(value, str):
        return None
    result: dict[str, str] = {}
    for part in value.split(","):
        if "=" not in part:
            continue
        name, item = part.split("=", 1)
        result[name.strip()] = item.strip()
    return result


def _ipconfig(settings: Settings) -> str:
    return f"ip={settings.ipv4_cidr},gw={settings.gateway}"


def _disk_size(value: str) -> int | None:
    for option in value.split(",")[1:]:
        if option.startswith("size="):
            match = re.fullmatch(r"(\d+)([GMT])", option[len("size=") :])
            if not match:
                return None
            return int(match.group(1)) * SIZE_UNITS[match.group(2)]
    return None


def _volume_part(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(",", 1)[0]


def _volume_patterns(settings: Settings, kind: str) -> tuple[re.Pattern[str], ...]:
    """Anchored block and directory names Proxmox gives this VM's own volumes."""
    storage = re.escape(settings.storage)
    vmid = re.escape(str(settings.vmid))
    if kind == "disk":
        return (
            re.compile(rf"^{storage}:vm-{vmid}-disk-[0-9]+$"),
            re.compile(rf"^{storage}:{vmid}/vm-{vmid}-disk-[0-9]+\.(?:qcow2|raw)$"),
        )
    return (
        re.compile(rf"^{storage}:vm-{vmid}-cloudinit$"),
        re.compile(rf"^{storage}:{vmid}/vm-{vmid}-cloudinit\.(?:qcow2|raw)$"),
    )


def disk_volume_owned(settings: Settings, value: Any) -> bool:
    """Whether ``value`` is this VM's own disk volume on its own storage."""
    volume = _volume_part(value)
    return any(pattern.fullmatch(volume) for pattern in _volume_patterns(settings, "disk"))


def cloudinit_volume_owned(settings: Settings, value: Any) -> bool:
    """Whether ``value`` is this VM's own cloud-init drive on its own storage."""
    volume = _volume_part(value)
    return any(pattern.fullmatch(volume) for pattern in _volume_patterns(settings, "cloudinit"))


def drift(settings: Settings, config: dict, stopped: bool) -> tuple[dict[str, str], bool, list[str]]:
    """Compare a VM config with the desired VM type and classify the differences."""
    fixes: dict[str, str] = {}
    grow = False
    errors: list[str] = []
    vm_type = settings.vm_type

    def fix(key: str, matches: bool, value: str) -> None:
        if not matches:
            fixes[key] = value

    fix("cores", _text(config.get("cores")) == str(vm_type.cores), str(vm_type.cores))
    fix("cpu", _text(config.get("cpu")) in ("host", "cputype=host"), "host")
    fix(
        "memory",
        _text(config.get("memory")) in (str(vm_type.memory_mib), f"current={vm_type.memory_mib}"),
        str(vm_type.memory_mib),
    )
    fix("balloon", _text(config.get("balloon")) == "0", "0")
    fix("onboot", _text(config.get("onboot")) == "1", "1")
    fix("ciuser", _text(config.get("ciuser")) == settings.ci_user, settings.ci_user)
    fix(
        "sshkeys",
        _ssh_matches(config.get("sshkeys"), settings.ssh_key),
        urllib.parse.quote(settings.ssh_key.strip(), safe=""),
    )
    fix(
        "ipconfig0",
        _kv(config.get("ipconfig0")) == {"ip": settings.ipv4_cidr, "gw": settings.gateway},
        _ipconfig(settings),
    )
    fix("nameserver", _text(config.get("nameserver")) == settings.nameserver, settings.nameserver)
    fix("ciupgrade", _text(config.get("ciupgrade")) == "0", "0")

    scsi0 = config.get("scsi0")
    if not disk_volume_owned(settings, scsi0):
        errors.append("scsi0")
    else:
        size = _disk_size(scsi0)
        if size is None or size > vm_type.disk_gib * GIB:
            errors.append("scsi0")
        elif size < vm_type.disk_gib * GIB:
            grow = True

    ide2 = config.get("ide2")
    ide2_options = ide2.split(",")[1:] if isinstance(ide2, str) else []
    if not cloudinit_volume_owned(settings, ide2) or "media=cdrom" not in ide2_options:
        errors.append("ide2")

    net0 = config.get("net0")
    net_ok = False
    if isinstance(net0, str):
        tokens = net0.split(",")
        if tokens[0].split("=", 1)[0] == "virtio":
            net_ok = any(
                token == f"bridge={settings.bridge}" for token in tokens[1:]
            )
    if not net_ok:
        errors.append("net0")

    if _text(config.get("boot")) != "order=scsi0":
        errors.append("boot")
    if _text(config.get("scsihw")) != "virtio-scsi-single":
        errors.append("scsihw")
    if "sockets" in config and _text(config.get("sockets")) != "1":
        errors.append("sockets")
    if _text(config.get("serial0")) != "socket":
        errors.append("serial0")

    for key in config:
        if isinstance(key, str) and DEVICE_KEY_RE.fullmatch(key) and key not in ALLOWED_DEVICE_KEYS:
            errors.append(key)
    for key in FORBIDDEN_KEYS:
        if key in config:
            errors.append(key)

    if not stopped and (fixes or grow):
        errors.extend(fixes)
        if grow:
            errors.append("scsi0")
        fixes = {}
        grow = False

    return fixes, grow, sorted(set(errors))


def _drift_message(prefix: str, fixes: dict[str, str], grow: bool, errors: list[str]) -> str:
    keys = set(errors) | set(fixes)
    if grow:
        keys.add("scsi0")
    return f"{prefix}: " + ", ".join(sorted(keys))


def wait_task(api: Api, node: str, upid: Any, poll: float, timeout: float) -> None:
    """Poll a Proxmox task once every ``poll`` seconds until it stops OK."""
    if not isinstance(upid, str) or not upid.startswith("UPID:"):
        raise WorkerError(f"the API did not return a task UPID: {upid!r}")
    path = f"/nodes/{node}/tasks/{urllib.parse.quote(upid, safe='')}/status"
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        try:
            data = api.request("GET", path)
        except WorkerError as exc:
            raise WorkerError(f"polling task {upid} failed ({exc}); the VM was left as is") from None
        if not isinstance(data, dict):
            raise WorkerError(f"task {upid} returned an unreadable status; the VM was left as is")
        status = data.get("status")
        if status == "stopped":
            exitstatus = data.get("exitstatus")
            if exitstatus != "OK":
                raise WorkerError(
                    f"task {upid} finished with exit status {exitstatus!r}; the VM was left as is"
                )
            return
        if status not in ("queued", "running"):
            raise WorkerError(
                f"task {upid} returned unexpected status {status!r}; the VM was left as is"
            )
        if time.monotonic() >= deadline:
            raise WorkerError(f"timed out waiting for task {upid}; the VM was left as is")
        time.sleep(max(float(poll), 0.0))


def _check_image(api: Api, settings: Settings) -> None:
    image_storage = settings.image_volid.split(":", 1)[0]
    status = api.request("GET", f"/nodes/{settings.node}/storage/{image_storage}/status")
    if not isinstance(status, dict):
        raise WorkerError(f"storage {image_storage} status is not an object")
    content = status.get("content")
    if isinstance(content, str):
        supports_import = "import" in [item.strip() for item in content.split(",")]
    elif isinstance(content, list):
        supports_import = "import" in content
    else:
        supports_import = False
    if not supports_import:
        raise WorkerError(f"storage {image_storage} does not support import content")

    rows = api.request(
        "GET", f"/nodes/{settings.node}/storage/{image_storage}/content", {"content": "import"}
    )
    if not isinstance(rows, list):
        raise WorkerError(f"storage {image_storage} content is not a list")
    if not any(
        isinstance(row, dict) and row.get("volid") == settings.image_volid for row in rows
    ):
        raise WorkerError(f"image {settings.image_volid} is not present on storage {image_storage}")
    matches = [
        row for row in rows if isinstance(row, dict) and row.get("volid") == settings.image_volid
    ]
    if len(matches) != 1:
        raise WorkerError(f"image {settings.image_volid} is listed more than once")
    size = matches[0].get("size")
    if isinstance(size, bool) or not isinstance(size, int):
        raise WorkerError(f"image {settings.image_volid} has no readable size")
    if size != settings.image_size:
        raise WorkerError(
            f"image {settings.image_volid} is {size} bytes, not the recorded {settings.image_size}"
        )


def _create_params(settings: Settings) -> dict[str, Any]:
    vm_type = settings.vm_type
    return {
        "vmid": settings.vmid,
        "name": settings.name,
        "tags": vm_type.tag,
        "onboot": 1,
        "cores": vm_type.cores,
        "cpu": "host",
        "memory": vm_type.memory_mib,
        "balloon": 0,
        "scsihw": "virtio-scsi-single",
        "scsi0": f"{settings.storage}:0,import-from={settings.image_volid}",
        "ide2": f"{settings.storage}:cloudinit",
        "boot": "order=scsi0",
        "net0": f"virtio,bridge={settings.bridge}",
        "ostype": "l26",
        "serial0": "socket",
        "ciuser": settings.ci_user,
        "sshkeys": urllib.parse.quote(settings.ssh_key.strip(), safe=""),
        "ipconfig0": _ipconfig(settings),
        "nameserver": settings.nameserver,
        "ciupgrade": 0,
    }


def _read_config(api: Api, settings: Settings) -> dict:
    config = api.request("GET", f"/nodes/{settings.node}/qemu/{settings.vmid}/config")
    if not isinstance(config, dict):
        raise WorkerError(f"VM {settings.vmid} configuration is not an object")
    return config


def _update_existing(
    api: Api, settings: Settings, guest: Guest, config: dict, poll: float, timeout: float
) -> dict[str, Any]:
    stopped = guest.status == "stopped"
    fixes, grow, errors = drift(settings, config, stopped)
    if errors:
        raise WorkerError(_drift_message(f"refusing to change existing VM {settings.vmid}", fixes, grow, errors))
    if not fixes and not grow:
        return {"changed": False, "msg": f"{settings.vm_type.label} VM {settings.vmid} is already as configured"}
    if fixes:
        digest = config.get("digest")
        if not isinstance(digest, str) or not digest:
            raise WorkerError(
                f"VM {settings.vmid} configuration has no digest; refusing to change it"
            )
        body = dict(fixes)
        body["digest"] = digest
        api.request("PUT", f"/nodes/{settings.node}/qemu/{settings.vmid}/config", body)
    if grow:
        data = api.request(
            "PUT",
            f"/nodes/{settings.node}/qemu/{settings.vmid}/resize",
            {"disk": "scsi0", "size": f"{settings.vm_type.disk_gib}G"},
        )
        if isinstance(data, str):
            wait_task(api, settings.node, data, poll, timeout)
    fresh = _read_config(api, settings)
    left_fixes, left_grow, left_errors = drift(settings, fresh, True)
    if left_errors or left_fixes or left_grow:
        raise WorkerError(
            _drift_message(
                f"{settings.vm_type.label} VM {settings.vmid} still differs after the update",
                left_fixes,
                left_grow,
                left_errors,
            )
        )
    return {"changed": True, "msg": f"updated {settings.vm_type.label} VM {settings.vmid} ({settings.name})"}


def provision(api: Api, settings: Settings, poll: float, timeout: float) -> dict[str, Any]:
    """Create the VM or reconcile safely fixable drift on the existing one."""
    validate_settings(settings)
    validate_vmid(settings.vmid)
    require_full_visibility(api)
    guests = list_guests(api, settings.node)
    found = find_worker(api, settings, guests)
    if found is not None:
        guest, config = found
        return _update_existing(api, settings, guest, config, poll, timeout)

    _check_image(api, settings)
    data = api.request("POST", f"/nodes/{settings.node}/qemu", _create_params(settings))
    wait_task(api, settings.node, data, poll, timeout)
    data = api.request(
        "PUT",
        f"/nodes/{settings.node}/qemu/{settings.vmid}/resize",
        {"disk": "scsi0", "size": f"{settings.vm_type.disk_gib}G"},
    )
    if isinstance(data, str):
        wait_task(api, settings.node, data, poll, timeout)
    config = _read_config(api, settings)
    fixes, grow, errors = drift(settings, config, True)
    if errors or fixes or grow:
        raise WorkerError(
            _drift_message(f"created VM {settings.vmid} differs from the configuration", fixes, grow, errors)
        )
    return {"changed": True, "msg": f"created {settings.vm_type.label} VM {settings.vmid} ({settings.name})"}


def _check_e2e_guests(guests: list[Guest], settings: Settings) -> None:
    offenders = sorted(
        guest.vmid for guest in guests if guest.vmid in E2E_VMIDS and guest.status != "stopped"
    )
    if offenders:
        raise WorkerError(
            f"refusing to start the {settings.vm_type.label} VM: e2e guests are running: "
            + ", ".join(str(vmid) for vmid in offenders)
        )


def _check_onboot(api: Api, settings: Settings, guests: list[Guest]) -> None:
    offenders: list[int] = []
    for guest in guests:
        if guest.vmid == settings.vmid:
            continue
        config = api.request(
            "GET", f"/nodes/{settings.node}/{guest.kind}/{guest.vmid}/config"
        )
        if not isinstance(config, dict):
            raise WorkerError(f"guest {guest.vmid} configuration is not readable")
        if config.get("onboot") in (1, "1"):
            peer = settings.peer
            if (
                peer is not None
                and guest.kind == "qemu"
                and guest.vmid == peer.vmid
                and str(config.get("name", "")) == peer.name
                and peer.tag in split_tags(config.get("tags"))
            ):
                continue
            offenders.append(guest.vmid)
    if offenders:
        raise WorkerError(
            f"refusing to start the {settings.vm_type.label} VM: other guests start on boot: "
            + ", ".join(str(vmid) for vmid in sorted(offenders))
        )


def _check_memory(settings: Settings, guests: list[Guest]) -> None:
    total = 0
    for guest in guests:
        if guest.vmid == settings.vmid or guest.status == "stopped":
            continue
        if guest.maxmem is None:
            raise WorkerError(
                f"guest {guest.vmid} has no readable maxmem; refusing to start the {settings.vm_type.label} VM"
            )
        total += guest.maxmem
    memory_mib = settings.vm_type.memory_mib
    if total + memory_mib * MIB > CEILING_MIB * MIB:
        raise WorkerError(
            f"refusing to start the {settings.vm_type.label} VM: running guests use {total // MIB} MiB and "
            f"{memory_mib} MiB would exceed the {CEILING_MIB} MiB ceiling"
        )


def start(api: Api, settings: Settings, poll: float, timeout: float) -> dict[str, Any]:
    """Start the VM after proving it is safe to do so."""
    validate_settings(settings)
    validate_vmid(settings.vmid)
    require_full_visibility(api)
    guests = list_guests(api, settings.node)
    found = find_worker(api, settings, guests)
    if found is None:
        raise WorkerError(f"{settings.vm_type.label} VM {settings.vmid} does not exist; provision it first")
    guest, config = found
    if guest.status == "running":
        return {"changed": False, "msg": f"{settings.vm_type.label} VM {settings.vmid} is already running"}
    if guest.status != "stopped":
        raise WorkerError(
            f"{settings.vm_type.label} VM {settings.vmid} is {guest.status}, not stopped; refusing to start it"
        )
    fixes, grow, errors = drift(settings, config, True)
    if errors or fixes or grow:
        raise WorkerError(
            _drift_message(f"refusing to start VM {settings.vmid}", fixes, grow, errors)
            + "; run provision first"
        )
    _check_e2e_guests(guests, settings)
    _check_onboot(api, settings, guests)
    _check_memory(settings, guests)
    data = api.request("POST", f"/nodes/{settings.node}/qemu/{settings.vmid}/status/start")
    wait_task(api, settings.node, data, poll, timeout)
    return {"changed": True, "msg": f"started {settings.vm_type.label} VM {settings.vmid} ({settings.name})"}


def destroy(
    api: Api, settings: Settings, confirm: str, poll: float, timeout: float
) -> dict[str, Any]:
    """Destroy only the VM, after an explicit name confirmation."""
    if confirm != settings.name:
        raise WorkerError(
            f"refusing to destroy VM {settings.vmid}: confirm must equal the VM name {settings.name!r}"
        )
    validate_settings(settings)
    validate_vmid(settings.vmid)
    require_full_visibility(api)
    guests = list_guests(api, settings.node)
    found = find_worker(api, settings, guests)
    if found is None:
        return {"changed": False, "msg": f"{settings.vm_type.label} VM {settings.vmid} does not exist"}
    guest, _config = found
    if guest.status != "stopped":
        raise WorkerError(
            f"{settings.vm_type.label} VM {settings.vmid} is {guest.status}; shut it down before destroying it"
        )
    data = api.request(
        "DELETE",
        f"/nodes/{settings.node}/qemu/{settings.vmid}",
        {"purge": 1, "destroy-unreferenced-disks": 0},
    )
    wait_task(api, settings.node, data, poll, timeout)
    return {"changed": True, "msg": f"destroyed {settings.vm_type.label} VM {settings.vmid} ({settings.name})"}


def main() -> None:
    """Read the module arguments and run one lifecycle action."""
    module = AnsibleModule(
        argument_spec={
            "action": {"type": "str", "required": True, "choices": ["provision", "start", "destroy"]},
            "api_url": {"type": "str", "required": True},
            "ca_file": {"type": "str", "required": True},
            "token_id": {"type": "str", "required": True},
            "token_secret": {"type": "str", "required": True, "no_log": True},
            "node": {"type": "str", "required": True},
            "vmid": {"type": "int", "required": True},
            "name": {"type": "str", "required": True},
            "storage": {"type": "str", "required": True},
            "bridge": {"type": "str", "required": True},
            "image_volid": {"type": "str", "required": True},
            "image_size": {"type": "int", "required": True},
            "ci_user": {"type": "str", "required": True},
            "ssh_key": {"type": "str", "required": True},
            "ipv4_cidr": {"type": "str", "required": True},
            "gateway": {"type": "str", "required": True},
            "nameserver": {"type": "str", "required": True},
            "vm_type": {"type": "str", "default": "worker", "choices": ["worker", "openbot"]},
            "peer_vmid": {"type": "str", "default": ""},
            "peer_name": {"type": "str", "default": ""},
            "confirm": {"type": "str", "default": ""},
            "poll_interval": {"type": "float", "default": 2},
            "task_timeout": {"type": "int", "default": 900},
        },
        supports_check_mode=False,
    )
    params = module.params
    try:
        peer = parse_peer(
            params["vm_type"],
            params["vmid"],
            params["name"],
            params["peer_vmid"],
            params["peer_name"],
        )
        settings = Settings(
            node=params["node"],
            vmid=params["vmid"],
            name=params["name"],
            storage=params["storage"],
            bridge=params["bridge"],
            image_volid=params["image_volid"],
            image_size=params["image_size"],
            ci_user=params["ci_user"],
            ssh_key=params["ssh_key"],
            ipv4_cidr=params["ipv4_cidr"],
            gateway=params["gateway"],
            nameserver=params["nameserver"],
            vm_type=VM_TYPES[params["vm_type"]],
            peer=peer,
        )
        api = Api(params["api_url"], params["ca_file"], params["token_id"], params["token_secret"])
        action = params["action"]
        if action == "provision":
            result = provision(api, settings, params["poll_interval"], params["task_timeout"])
        elif action == "start":
            result = start(api, settings, params["poll_interval"], params["task_timeout"])
        else:
            result = destroy(
                api,
                settings,
                params["confirm"],
                params["poll_interval"],
                params["task_timeout"],
            )
    except WorkerError as exc:
        message = str(exc)
        if _contains_secret(params["token_secret"], message):
            message = RESULT_WITHHELD
        module.fail_json(msg=message)
        return
    message = result["msg"]
    if _contains_secret(params["token_secret"], message):
        message = RESULT_WITHHELD
    module.exit_json(changed=result["changed"], msg=message)


if __name__ == "__main__":
    main()
