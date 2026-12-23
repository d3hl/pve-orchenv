"""pve_worker_vm.py exercised against a fake Proxmox HTTPS API on 127.0.0.1.

Nothing here contacts a real host or runs a playbook. The module under test is loaded
from its role path, and every request goes to a throwaway TLS server whose CA and
server certificate are generated for this session only. The fake keeps all state in
memory and records every request so refusals can prove that nothing was written.
"""
from __future__ import annotations

import ast
import datetime as dt
import html
import http.client
import importlib.util
import ipaddress
import json
import re
import ssl
import sys
import threading
import traceback
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import yaml
from ansible.module_utils.testing import patch_module_args
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

# ansible-core only registers lookups after plugin loading; the ini lookup needs it.
init_plugin_loader([])

REPO = Path(__file__).resolve().parents[3]
MODULE_PATH = REPO / "ansible" / "roles" / "worker_vm" / "library" / "pve_worker_vm.py"
WORKER_PLAYBOOK = REPO / "ansible" / "worker.yml"
ROLE_DEFAULTS = REPO / "ansible" / "roles" / "worker_vm" / "defaults" / "main.yml"
ROLE_TASKS = REPO / "ansible" / "roles" / "worker_vm" / "tasks" / "main.yml"
E2E_VARS = REPO / "ansible" / "e2e_vars.yml"
WORKER_DOCS = REPO / "docs" / "worker-vm.md"

MIB = 1024 * 1024

TOKEN_ID = "worker@pve!orca"
TOKEN_SECRET = "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f"
MIXED_SECRET = "3F2b8C1e-0D4a-4C5b-9E8f-1A2b3C4d5E6f"

NAME = "orca-worker-vm"
VMID = 120
OPENBOT_NAME = "openbot-vm"
OPENBOT_VMID = 121
STORAGE = "local-lvm"
BRIDGE = "vmbr0"
IMAGE_STORAGE = "local"
IMAGE_VOLID = "local:import/debian-13-worker.qcow2"
IMAGE_SIZE = 2_147_483_648
CI_USER = "orca"
SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalWorkerTestKey orca@example"
CIDR = "192.0.2.20/24"
GATEWAY = "192.0.2.1"
NAMESERVER = "192.0.2.53"

# Non-UUID values a token secret can arrive as; every one must be refused
# before a connection is opened and without being echoed.
BAD_SECRETS = (
    "",
    " ",
    "Q7x+/=Zp9kLmN3rT",
    'ab"cd\\\\ef-4f7a',
    "3f2b8c1e0d4a4c5b9e8f1a2b3c4d5e6f",
    "{3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f}",
    "urn:uuid:3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f\n",
    " 3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6ff",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6g",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6\u0663",
    "3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f3f2b8c1e-0d4a-4c5b-9e8f-1a2b3c4d5e6f",
)

# What Proxmox requires to create a VM; the fake's ACL model enforces it.
CREATE_PRIVILEGES = (
    "VM.Allocate",
    "VM.Config.CDROM",
    "VM.Config.CPU",
    "VM.Config.Cloudinit",
    "VM.Config.Disk",
    "VM.Config.HWType",
    "VM.Config.Memory",
    "VM.Config.Network",
    "VM.Config.Options",
)

WORKER_PATH = f"/vms/{VMID}"
STORAGE_PATH = f"/storage/{STORAGE}"
IMAGE_STORAGE_PATH = f"/storage/{IMAGE_STORAGE}"
BRIDGE_PATH = f"/sdn/zones/localnetwork/{BRIDGE}"

ACTION_NAMES = ["provision", "start", "destroy"]

CA_FILE_ASSERT = "worker_vm_ca_file | trim | length > 0"


JSON_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _decode_unicode_escapes(text):
    return JSON_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), text)


def decoded_views(text):
    """The text as shown and after up to five rounds of the module's decodings."""
    yield text
    current = text
    for _ in range(5):
        start = current
        for decode in (urllib.parse.unquote, html.unescape, _decode_unicode_escapes):
            current = decode(current)
            yield current
        if current == start:
            break


def _compact(text):
    return re.sub(r"[^0-9a-z]", "", text.casefold())


def assert_no_secret(text):
    """No form, case or encoding of the secret, and no six-character fragment."""
    secret = TOKEN_SECRET.casefold()
    compact_secret = _compact(secret)
    fragments = {
        secret[index : index + 6] for index in range(len(secret) - 5)
    } | {
        compact_secret[index : index + 6]
        for index in range(len(compact_secret) - 5)
    }
    for view in decoded_views(text):
        folded = view.casefold()
        compact = _compact(view)
        assert secret not in folded, f"secret leaked in {view!r}"
        assert compact_secret not in compact, f"secret leaked in {view!r}"
        for fragment in fragments:
            assert fragment not in folded, f"secret fragment leaked: {fragment!r}"
            assert fragment not in compact, f"secret fragment leaked: {fragment!r}"


def rendered_error(info):
    """The message and the traceback the operator would see."""
    return str(info.value) + "\n" + "".join(traceback.format_exception(info.value))


def straddled(form):
    """Place ``form`` so that character 300 falls ten characters inside it."""
    return "P" * 290 + form + "y" * 40


def json_escaped(text):
    """JSON-escape every character, as ``\\u0033\\u0066...``."""
    return "".join(f"\\u{ord(character):04x}" for character in text)


def percent_encoded(text):
    """Percent-encode every character."""
    return "".join(f"%{ord(character):02X}" for character in text)


def html_encoded(text):
    """HTML-encode every character as a hexadecimal numeric entity."""
    return "".join(f"&#x{ord(character):x};" for character in text)


ECHO_CASES = (
    ("raw", TOKEN_SECRET, "value"),
    ("upper", TOKEN_SECRET.upper(), "value"),
    ("mixed", MIXED_SECRET, "value"),
    ("no_dashes", TOKEN_SECRET.replace("-", ""), "value"),
    ("extra_dashes", TOKEN_SECRET.replace("-", "--"), "value"),
    ("spaced", TOKEN_SECRET.replace("-", " - "), "value"),
    ("json_every", json_escaped(TOKEN_SECRET), "value"),
    ("json_dashes", TOKEN_SECRET.replace("-", "\\u002d"), "value"),
    ("percent_dashes", TOKEN_SECRET.replace("-", "%2D"), "value"),
    ("percent_every", percent_encoded(TOKEN_SECRET), "value"),
    ("html_every", html_encoded(TOKEN_SECRET), "value"),
    ("html_dashes", TOKEN_SECRET.replace("-", "&#45;"), "value"),
    ("double_percent", percent_encoded(percent_encoded(TOKEN_SECRET)), "value"),
    ("double_json", json_escaped(json_escaped(TOKEN_SECRET)), "value"),
    ("percent_then_json", percent_encoded(json_escaped(TOKEN_SECRET)), "value"),
    ("json_list", TOKEN_SECRET, "list"),
    ("json_key", TOKEN_SECRET, "key"),
    ("json_nested", TOKEN_SECRET, "nested"),
    ("mixed_nested", MIXED_SECRET, "nested"),
    ("mixed_json_every", json_escaped(MIXED_SECRET), "value"),
)

ECHO_KINDS = ("http_401", "http_500", "invalid_json", "missing_data", "http_200_data")


def json_body(form, shape):
    """A valid JSON body that embeds ``form`` as a value, list item or key."""
    if shape == "list":
        return f'["{form}"]'
    if shape == "key":
        return f'{{"{form}": 1}}'
    if shape == "nested":
        return f'{{"outer": {{"inner": ["{form}"]}}}}'
    return f'{{"value": "{form}"}}'


def data_body(form, shape):
    """A successful response body whose ``data`` embeds ``form``."""
    return '{"data": ' + json_body(form, shape) + "}"


def straddled_json_body(form, shape, outer_prefix="", outer_suffix=""):
    """The same body with ``form`` straddling character 300."""
    prefix = {
        "list": '["',
        "key": '{"',
        "nested": '{"outer": {"inner": ["',
    }.get(shape, '{"value": "')
    suffix = {
        "list": '"]',
        "key": '": 1}',
        "nested": '"]}}',
    }.get(shape, '"}')
    prefix = outer_prefix + prefix
    suffix = suffix + outer_suffix
    padding = "P" * max(0, 290 - len(prefix))
    return prefix + padding + form + "y" * 40 + suffix


def echo_error(kind, form, shape, straddle):
    """A fake response that echoes ``form`` in the reason and body."""
    reason = straddled(form) if straddle else form
    if kind == "invalid_json":
        body = '{"value": "' + ("P" * 288 if straddle else "") + form
    elif kind == "http_200_data":
        if straddle:
            body = straddled_json_body(form, shape, '{"data": ', "}")
        else:
            body = data_body(form, shape)
    elif straddle:
        body = straddled_json_body(form, shape)
    else:
        body = json_body(form, shape)
    status = {"http_401": 401, "http_500": 500}.get(kind, 200)
    return {"status": status, "reason": reason, "body": body}


def load_module():
    name = "pve_worker_vm_under_test"
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mod = load_module()


def test_mixed_secret_fixture_is_genuinely_mixed():
    assert MIXED_SECRET.casefold() == TOKEN_SECRET
    assert MIXED_SECRET != TOKEN_SECRET
    assert MIXED_SECRET != TOKEN_SECRET.upper()
    assert MIXED_SECRET != TOKEN_SECRET.lower()
    assert any(character.isupper() for character in MIXED_SECRET)
    assert any(character.islower() for character in MIXED_SECRET)
    assert mod.SECRET_RE.fullmatch(MIXED_SECRET)


# --- Fixtures ---------------------------------------------------------------


def _write_key(path, key):
    from cryptography.hazmat.primitives import serialization

    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )


def _write_cert(path, cert):
    from cryptography.hazmat.primitives import serialization

    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


@pytest.fixture(scope="session")
def certs(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    def new_key():
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def new_ca(common_name):
        key = new_key()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(dt.datetime(2020, 1, 1))
            .not_valid_after(dt.datetime(2050, 1, 1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        return key, cert

    ca_key, ca_cert = new_ca("pve-worker-test-ca")
    other_key, other_cert = new_ca("pve-worker-test-other-ca")

    server_key = new_key()
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pve-worker-test")]))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(dt.datetime(2020, 1, 1))
        .not_valid_after(dt.datetime(2050, 1, 1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    directory = tmp_path_factory.mktemp("pve-worker-certs")
    paths = SimpleNamespace(
        ca=directory / "ca.pem",
        other_ca=directory / "other-ca.pem",
        cert=directory / "server.pem",
        key=directory / "server.key",
    )
    _write_cert(paths.ca, ca_cert)
    _write_cert(paths.other_ca, other_cert)
    _write_cert(paths.cert, server_cert)
    _write_key(paths.key, server_key)
    del other_key
    return paths


def good_config(**overrides):
    config = {
        "name": NAME,
        "tags": "orca-worker",
        "cores": 4,
        "cpu": "host",
        "memory": 8192,
        "balloon": 0,
        "onboot": 1,
        "ciuser": CI_USER,
        "sshkeys": urllib.parse.quote(SSH_KEY, safe=""),
        "ipconfig0": f"ip={CIDR},gw={GATEWAY}",
        "nameserver": NAMESERVER,
        "ciupgrade": 0,
        "scsihw": "virtio-scsi-single",
        "scsi0": f"{STORAGE}:vm-{VMID}-disk-0,size=60G",
        "ide2": f"{STORAGE}:vm-{VMID}-cloudinit,media=cdrom",
        "net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0",
        "boot": "order=scsi0",
        "serial0": "socket",
        "digest": "digest-1",
    }
    config.update(overrides)
    return config


@dataclass
class Recorded:
    method: str
    path: str
    form: dict
    auth_present: bool


def _first_values(parsed):
    return {key: values[0] for key, values in parsed.items()}


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


WORKER_USER = "worker@pve"
ROLE_AUDIT = "OrcaWorkerAudit"
ROLE_ACL = "OrcaWorkerAcl"
ROLE_VM = "OrcaWorkerVm"
ROLE_VM_NO_AUDIT = "OrcaWorkerVmNoAudit"
ROLE_DISK = "OrcaWorkerDisk"
ROLE_IMAGE = "OrcaWorkerImage"
ROLE_NET = "OrcaWorkerNet"
DERIVED = object()


def default_roles():
    return {
        ROLE_AUDIT: {"VM.Audit"},
        ROLE_ACL: {"Sys.Audit"},
        ROLE_VM: set(CREATE_PRIVILEGES) | {"VM.Audit", "VM.PowerMgmt"},
        ROLE_VM_NO_AUDIT: set(CREATE_PRIVILEGES) | {"VM.PowerMgmt"},
        ROLE_DISK: {"Datastore.AllocateSpace"},
        ROLE_IMAGE: {"Datastore.Audit"},
        ROLE_NET: {"SDN.Use"},
    }


def acl_entry(path, kind, ugid, roleid, propagate=1):
    return {
        "path": path,
        "type": kind,
        "ugid": ugid,
        "roleid": roleid,
        "propagate": propagate,
    }


def default_acl():
    """The docs' grants, stated once for the owning user and once for the token."""
    entries = []
    for kind, ugid in (("user", WORKER_USER), ("token", TOKEN_ID)):
        entries.extend(
            (
                acl_entry("/vms", kind, ugid, ROLE_AUDIT, 1),
                acl_entry(WORKER_PATH, kind, ugid, ROLE_VM, 1),
                acl_entry("/access", kind, ugid, ROLE_ACL, 0),
                acl_entry(STORAGE_PATH, kind, ugid, ROLE_DISK, 1),
                acl_entry(IMAGE_STORAGE_PATH, kind, ugid, ROLE_IMAGE, 1),
                acl_entry(BRIDGE_PATH, kind, ugid, ROLE_NET, 1),
            )
        )
    return entries


def with_role(entries, path, roleid, propagate=1):
    """Replace the user and token grants at ``path`` with one role."""
    kept = [entry for entry in entries if entry["path"] != path]
    for kind, ugid in (("user", WORKER_USER), ("token", TOKEN_ID)):
        kept.append(acl_entry(path, kind, ugid, roleid, propagate))
    return kept


def without_path(entries, path):
    return [entry for entry in entries if entry["path"] != path]


def visible_permissions():
    """The token's well-formed effective map for the default grants."""
    return {
        "/vms": {"VM.Audit": 1},
        WORKER_PATH: {privilege: 1 for privilege in default_roles()[ROLE_VM]},
        "/access": {"Sys.Audit": 0},
        STORAGE_PATH: {"Datastore.AllocateSpace": 1},
        IMAGE_STORAGE_PATH: {"Datastore.Audit": 1},
        BRIDGE_PATH: {"SDN.Use": 1},
    }


class FakePve:
    """In-memory Proxmox API with injectable failures and a request log."""

    def __init__(self, certs):
        self.node = "pve-test"
        self.token_id = TOKEN_ID
        self.token_secret = TOKEN_SECRET
        self.expected_auth = f"PVEAPIToken={TOKEN_ID}={TOKEN_SECRET}"
        self.guests = {"qemu": {}, "lxc": {}}
        self.configs = {"qemu": {}, "lxc": {}}
        self.storage_status = {
            IMAGE_STORAGE: {"content": "iso,vztmpl,import"},
            STORAGE: {"content": "images,rootdir"},
        }
        self.storage_content = {
            IMAGE_STORAGE: [
                {"volid": IMAGE_VOLID, "size": IMAGE_SIZE, "content": "import"}
            ]
        }
        self.roles = default_roles()
        self.acl = default_acl()
        self.pool_members = {}
        self.permissions_override = DERIVED
        self.acl_override = DERIVED
        self.tasks = {}
        self.task_serial = 0
        self.next_task_states = []
        self.errors = {}
        self.default_error = None
        self.apply_config_updates = True
        self.log = []

        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

            def do_PUT(self):
                fake.handle(self, "PUT")

            def do_DELETE(self):
                fake.handle(self, "DELETE")

            def log_message(self, *args):
                pass

        self.httpd = QuietServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certs.cert), str(certs.key))
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    @property
    def url(self):
        return f"https://127.0.0.1:{self.port}"

    @property
    def permissions(self):
        """The token's effective map, or an injected malformed value."""
        if self.permissions_override is not DERIVED:
            return self.permissions_override
        return self.effective_permissions()

    @permissions.setter
    def permissions(self, value):
        self.permissions_override = value

    def derive_permissions(self):
        self.permissions_override = DERIVED

    def _token_entries(self, path=None):
        entries = [
            entry
            for entry in self.acl
            if isinstance(entry, dict)
            and entry.get("type") == "token"
            and entry.get("ugid") == TOKEN_ID
        ]
        if path is not None:
            entries = [entry for entry in entries if entry.get("path") == path]
        return entries

    def _merge(self, entries):
        if any(entry.get("roleid") == "NoAccess" for entry in entries):
            return {}
        privileges = {}
        for entry in entries:
            value = 1 if entry.get("propagate") == 1 else 0
            for privilege in self.roles.get(entry.get("roleid"), ()):
                privileges[privilege] = max(privileges.get(privilege, 0), value)
        return privileges

    def _guest_pool(self, vmid):
        for pool, members in self.pool_members.items():
            if vmid in members:
                return pool
        return None

    def _pool_hides(self, vmid):
        pool = self._guest_pool(vmid)
        if pool is None:
            return False
        for entry in self.acl:
            if not isinstance(entry, dict) or entry.get("roleid") != "NoAccess":
                continue
            path = entry.get("path")
            if path == "/pool":
                return True
            if isinstance(path, str) and path.startswith("/pool/"):
                if pool == path or pool.startswith(path + "/"):
                    return True
        return False

    @staticmethod
    def _guest_vmid(path):
        match = re.fullmatch(r"/vms/(\d+)", path)
        return int(match.group(1)) if match else None

    def effective_privileges(self, path):
        """The privileges effective for the token at ``path`` under Proxmox rules."""
        vmid = self._guest_vmid(path)
        if vmid is not None and self._pool_hides(vmid):
            return {}
        entries = self._token_entries(path)
        if entries:
            return self._merge(entries)
        if vmid is not None:
            pool = self._guest_pool(vmid)
            if pool is not None:
                pool_entries = self._token_entries(pool)
                if pool_entries:
                    return self._merge(pool_entries)
        parent = path.rstrip("/")
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0] or "/"
            entries = self._token_entries(parent)
            if entries:
                return self._merge(entries)
            if parent == "/":
                break
        return {}

    def privileges_for(self, path):
        return self.effective_privileges(path)

    def visible(self, vmid):
        return self.effective_privileges(f"/vms/{vmid}").get("VM.Audit") == 1

    def effective_permissions(self):
        paths = {"/vms", "/access"}
        for entry in self.acl:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                paths.add(entry["path"])
        for kind in self.guests.values():
            for vmid in kind:
                paths.add(f"/vms/{vmid}")
        permissions = {}
        for path in sorted(paths):
            privileges = self.effective_privileges(path)
            if privileges:
                permissions[path] = privileges
        return permissions

    def acl_response(self):
        if self.acl_override is not DERIVED:
            return self.acl_override
        if "Sys.Audit" not in self.effective_privileges("/access"):
            return []
        return [dict(entry) if isinstance(entry, dict) else entry for entry in self.acl]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def add_guest(
        self,
        vmid=VMID,
        kind="qemu",
        name=NAME,
        status="stopped",
        tags="orca-worker",
        maxmem=8192 * MIB,
        include_maxmem=True,
        config=None,
        **config_overrides,
    ):
        row = {"vmid": vmid, "name": name, "status": status, "tags": tags}
        if include_maxmem:
            row["maxmem"] = maxmem
        self.guests[kind][vmid] = row
        if config is None:
            if kind == "qemu":
                config = good_config(name=name, tags=tags, **config_overrides)
            else:
                config = {"name": name, "tags": tags, "onboot": 0, **config_overrides}
        self.configs[kind][vmid] = config

    def new_task(self, states=None):
        if states is None:
            states = (
                self.next_task_states.pop(0)
                if self.next_task_states
                else [{"status": "stopped", "exitstatus": "OK"}]
            )
        upid = f"UPID:{self.node}:00000000:00000000:00000000:qm:{self.task_serial}:root@pam:"
        self.task_serial += 1
        self.tasks[upid] = list(states)
        return upid

    def respond(self, handler, status, payload, reason=None, headers=None):
        if isinstance(payload, bytes):
            body = payload
        elif isinstance(payload, str):
            body = payload.encode()
        else:
            body = json.dumps(payload).encode()
        handler.send_response(status, reason)
        handler.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def handle(self, handler, method):
        parsed = urllib.parse.urlsplit(handler.path)
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        source = raw.decode() if method in ("POST", "PUT") else parsed.query
        form = _first_values(urllib.parse.parse_qs(source, keep_blank_values=True))
        auth = handler.headers.get("Authorization")
        self.log.append(Recorded(method, parsed.path, form, auth is not None))
        if auth != self.expected_auth:
            self.respond(handler, 401, {"data": None})
            return
        override = self.errors.get((method, parsed.path)) or self.default_error
        if override:
            self.respond(
                handler,
                override.get("status", 500),
                override.get("body", {}),
                override.get("reason"),
                override.get("headers"),
            )
            return
        status, payload = self.route(method, parsed.path, form)
        self.respond(handler, status, payload)

    def route(self, method, path, form):
        prefix = "/api2/json"
        if not path.startswith(prefix):
            return 404, {"data": None}
        path = path[len(prefix) :]

        if method == "GET" and path == "/access/permissions":
            return 200, {"data": self.permissions}

        if method == "GET" and path == "/access/acl":
            return 200, {"data": self.acl_response()}

        match = re.fullmatch(r"/nodes/([^/]+)/(qemu|lxc)", path)
        if match and method == "GET":
            node, kind = match.groups()
            if node != self.node:
                return 404, {"data": None}
            return 200, {
                "data": [row for vmid, row in self.guests[kind].items() if self.visible(vmid)]
            }

        match = re.fullmatch(r"/nodes/([^/]+)/(qemu|lxc)/(\d+)/config", path)
        if match:
            node, kind, raw_vmid = match.groups()
            vmid = int(raw_vmid)
            if node != self.node or vmid not in self.configs[kind]:
                return 404, {"data": None}
            if not self.visible(vmid):
                return 403, {"data": None}
            if method == "GET":
                return 200, {"data": dict(self.configs[kind][vmid])}
            if method == "PUT" and kind == "qemu":
                if self.apply_config_updates:
                    self.configs[kind][vmid].update(form)
                return 200, {"data": None}

        match = re.fullmatch(r"/nodes/([^/]+)/qemu/(\d+)/resize", path)
        if match and method == "PUT":
            node, raw_vmid = match.groups()
            vmid = int(raw_vmid)
            if node != self.node or vmid not in self.configs["qemu"]:
                return 404, {"data": None}
            config = self.configs["qemu"][vmid]
            storage = config["scsi0"].split(":", 1)[0]
            if self.privileges_for(f"/storage/{storage}").get("Datastore.AllocateSpace") != 1:
                return 403, {
                    "data": None,
                    "errors": {"privileges": "missing Datastore.AllocateSpace"},
                }
            parts = config["scsi0"].split(",")
            parts = [parts[0]] + [part for part in parts[1:] if not part.startswith("size=")]
            parts.append(f"size={form['size']}")
            config["scsi0"] = ",".join(parts)
            return 200, {"data": self.new_task()}

        if method == "POST" and path == f"/nodes/{self.node}/qemu":
            vmid = int(form["vmid"])
            granted = self.privileges_for(f"/vms/{vmid}")
            missing = [
                privilege for privilege in CREATE_PRIVILEGES if granted.get(privilege) != 1
            ]
            scsi0 = form.get("scsi0", "")
            storage = scsi0.split(":", 1)[0]
            image_volid = scsi0.split("import-from=", 1)[1].split(",", 1)[0] if "import-from=" in scsi0 else ""
            image_storage = image_volid.split(":", 1)[0]
            bridge = ""
            for token in form.get("net0", "").split(",")[1:]:
                if token.startswith("bridge="):
                    bridge = token[len("bridge=") :]
            for privilege_path, privilege in (
                (f"/storage/{storage}", "Datastore.AllocateSpace"),
                (f"/storage/{image_storage}", "Datastore.Audit"),
                (f"/sdn/zones/localnetwork/{bridge}", "SDN.Use"),
            ):
                if self.privileges_for(privilege_path).get(privilege) != 1:
                    missing.append(privilege)
            if missing:
                return 403, {
                    "data": None,
                    "errors": {"privileges": "missing " + ", ".join(missing)},
                }
            config = {key: value for key, value in form.items() if key != "vmid"}
            # Proxmox resolves the create-time shorthand to the VM's own volumes.
            config["scsi0"] = f"{storage}:vm-{vmid}-disk-0"
            config["ide2"] = f"{storage}:vm-{vmid}-cloudinit,media=cdrom"
            config["digest"] = "digest-created"
            self.configs["qemu"][vmid] = config
            self.guests["qemu"][vmid] = {
                "vmid": vmid,
                "name": form.get("name", ""),
                "status": "stopped",
                "tags": form.get("tags", ""),
                "maxmem": int(form.get("memory", "0")) * MIB,
            }
            return 200, {"data": self.new_task()}

        match = re.fullmatch(r"/nodes/([^/]+)/qemu/(\d+)/status/start", path)
        if match and method == "POST":
            node, raw_vmid = match.groups()
            vmid = int(raw_vmid)
            if node != self.node or vmid not in self.guests["qemu"]:
                return 404, {"data": None}
            return 200, {"data": self.new_task()}

        match = re.fullmatch(r"/nodes/([^/]+)/tasks/(.+)/status", path)
        if match and method == "GET":
            node, raw_upid = match.groups()
            if node != self.node:
                return 404, {"data": None}
            upid = urllib.parse.unquote(raw_upid)
            states = self.tasks.get(upid)
            if not states:
                return 404, {"data": None}
            state = states.pop(0) if len(states) > 1 else states[0]
            if isinstance(state, dict) and "__http__" in state:
                error = state["__http__"]
                return error.get("status", 500), error.get("body", {})
            return 200, {"data": state}

        match = re.fullmatch(r"/nodes/([^/]+)/qemu/(\d+)", path)
        if match and method == "DELETE":
            node, raw_vmid = match.groups()
            vmid = int(raw_vmid)
            if node != self.node or vmid not in self.guests["qemu"]:
                return 404, {"data": None}
            self.guests["qemu"].pop(vmid, None)
            self.configs["qemu"].pop(vmid, None)
            # Proxmox removes the VM's own ACLs together with the VM.
            if isinstance(self.acl, list):
                self.acl = [
                    entry
                    for entry in self.acl
                    if not (
                        isinstance(entry, dict)
                        and entry.get("path") == f"/vms/{vmid}"
                    )
                ]
            return 200, {"data": self.new_task()}

        match = re.fullmatch(r"/nodes/([^/]+)/storage/([^/]+)/status", path)
        if match and method == "GET":
            node, storage = match.groups()
            if node != self.node or storage not in self.storage_status:
                return 404, {"data": None}
            return 200, {"data": dict(self.storage_status[storage])}

        match = re.fullmatch(r"/nodes/([^/]+)/storage/([^/]+)/content", path)
        if match and method == "GET":
            node, storage = match.groups()
            if node != self.node or storage not in self.storage_content:
                return 404, {"data": None}
            return 200, {"data": list(self.storage_content[storage])}

        return 404, {"data": None}


@pytest.fixture
def fake(certs):
    server = FakePve(certs)
    try:
        yield server
    finally:
        server.close()


def make_settings(fake, **overrides):
    values = {
        "node": fake.node,
        "vmid": VMID,
        "name": NAME,
        "storage": STORAGE,
        "bridge": BRIDGE,
        "image_volid": IMAGE_VOLID,
        "image_size": IMAGE_SIZE,
        "ci_user": CI_USER,
        "ssh_key": SSH_KEY,
        "ipv4_cidr": CIDR,
        "gateway": GATEWAY,
        "nameserver": NAMESERVER,
    }
    values.update(overrides)
    return mod.Settings(**values)


def openbot_settings(fake, **overrides):
    values = {
        "vmid": OPENBOT_VMID,
        "name": OPENBOT_NAME,
        "vm_type": mod.VM_TYPES["openbot"],
    }
    values.update(overrides)
    return make_settings(fake, **values)


def grant_openbot(fake):
    fake.acl = with_role(fake.acl, f"/vms/{OPENBOT_VMID}", ROLE_VM)


def add_openbot(fake, **overrides):
    values = {
        "vmid": OPENBOT_VMID,
        "name": OPENBOT_NAME,
        "tags": "openbot",
        "maxmem": 4096 * MIB,
        "memory": 4096,
        "scsi0": f"{STORAGE}:vm-{OPENBOT_VMID}-disk-0,size=60G",
        "ide2": f"{STORAGE}:vm-{OPENBOT_VMID}-cloudinit,media=cdrom",
    }
    values.update(overrides)
    fake.add_guest(**values)


def own_vmid(direction):
    return VMID if direction == "worker" else OPENBOT_VMID


def peer_vmid(direction):
    return OPENBOT_VMID if direction == "worker" else VMID


def add_own_guest(fake, direction, status="stopped"):
    if direction == "worker":
        fake.add_guest(status=status)
    else:
        add_openbot(fake, status=status)


def own_settings_with_peer(fake, direction):
    if direction == "worker":
        return make_settings(
            fake, peer=mod.Peer(OPENBOT_VMID, OPENBOT_NAME, "openbot")
        )
    return openbot_settings(fake, peer=mod.Peer(VMID, NAME, "orca-worker"))


def own_settings_without_peer(fake, direction):
    if direction == "worker":
        return make_settings(fake)
    return openbot_settings(fake)


def add_peer_guest(
    fake,
    direction,
    *,
    vmid=None,
    name=None,
    tags=None,
    kind="qemu",
    onboot=1,
    status="running",
):
    if direction == "worker":
        expected_vmid, expected_name, expected_tag, memory = (
            OPENBOT_VMID,
            OPENBOT_NAME,
            "openbot",
            4096,
        )
    else:
        expected_vmid, expected_name, expected_tag, memory = (
            VMID,
            NAME,
            "orca-worker",
            8192,
        )
    vmid = expected_vmid if vmid is None else vmid
    name = expected_name if name is None else name
    tags = expected_tag if tags is None else tags
    if kind == "lxc":
        config = {"name": name, "tags": tags, "onboot": onboot}
    else:
        config = good_config(
            name=name,
            tags=tags,
            memory=memory,
            onboot=onboot,
            scsi0=f"{STORAGE}:vm-{vmid}-disk-0,size=60G",
            ide2=f"{STORAGE}:vm-{vmid}-cloudinit,media=cdrom",
        )
    fake.add_guest(
        vmid,
        kind=kind,
        name=name,
        tags=tags,
        status=status,
        maxmem=memory * MIB,
        config=config,
    )


def make_api(fake, certs, **overrides):
    url = overrides.pop("url", fake.url)
    ca_file = overrides.pop("ca_file", str(certs.ca))
    secret = overrides.pop("secret", TOKEN_SECRET)
    return mod.Api(url, ca_file, TOKEN_ID, secret, **overrides)


def writes(fake):
    return [entry for entry in fake.log if entry.method != "GET"]


def call_action(action, api, settings, confirm=NAME):
    if action == "provision":
        return mod.provision(api, settings, 0, 0)
    if action == "start":
        return mod.start(api, settings, 0, 0)
    return mod.destroy(api, settings, confirm, 0, 0)


def module_args(fake, certs, **overrides):
    args = {
        "action": "provision",
        "api_url": fake.url,
        "ca_file": str(certs.ca),
        "token_id": TOKEN_ID,
        "token_secret": TOKEN_SECRET,
        "node": fake.node,
        "vmid": VMID,
        "name": NAME,
        "storage": STORAGE,
        "bridge": BRIDGE,
        "image_volid": IMAGE_VOLID,
        "image_size": IMAGE_SIZE,
        "ci_user": CI_USER,
        "ssh_key": SSH_KEY,
        "ipv4_cidr": CIDR,
        "gateway": GATEWAY,
        "nameserver": NAMESERVER,
    }
    args.update(overrides)
    return args


# --- Api: TLS and transport --------------------------------------------------


def test_untrusted_ca_is_refused_without_a_request(fake, certs):
    api = make_api(fake, certs, ca_file=str(certs.other_ca))
    with pytest.raises(mod.WorkerError):
        api.request("GET", "/access/permissions")
    assert fake.log == []


def test_hostname_mismatch_is_refused(fake, certs):
    api = make_api(fake, certs, url=f"https://localhost:{fake.port}")
    with pytest.raises(mod.WorkerError):
        api.request("GET", "/access/permissions")
    assert fake.log == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8006",
        "https://user:pass@127.0.0.1:8006",
        "https://127.0.0.1:8006/?x=1",
        "https://127.0.0.1:8006/#fragment",
    ],
)
def test_bad_api_url_is_refused(fake, certs, url):
    with pytest.raises(mod.WorkerError):
        mod.Api(url, str(certs.ca), TOKEN_ID, TOKEN_SECRET)


def test_redirect_is_not_followed(fake, certs):
    fake.errors[("GET", "/api2/json/access/permissions")] = {
        "status": 302,
        "body": {"data": {"redirected": True}},
        "headers": {"Location": "/api2/json/access/permissions"},
    }
    api = make_api(fake, certs)
    with pytest.raises(mod.WorkerError) as info:
        api.request("GET", "/access/permissions")
    assert "302" in str(info.value)
    assert len(fake.log) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failures_are_reported(fake, certs, status):
    fake.default_error = {"status": status, "body": {"data": None}}
    api = make_api(fake, certs)
    with pytest.raises(mod.WorkerError) as info:
        api.request("GET", "/access/permissions")
    assert str(status) in str(info.value)


@pytest.mark.parametrize("body", ["{not json", [], {"no_data": 1}])
def test_malformed_responses_are_refused(fake, certs, body):
    fake.errors[("GET", "/api2/json/access/permissions")] = {"status": 200, "body": body}
    api = make_api(fake, certs)
    with pytest.raises(mod.WorkerError):
        api.request("GET", "/access/permissions")


def test_missing_data_key_is_refused(fake, certs):
    fake.errors[("GET", "/api2/json/access/permissions")] = {
        "status": 200,
        "body": {"value": 1},
    }
    api = make_api(fake, certs)
    with pytest.raises(mod.WorkerError) as info:
        api.request("GET", "/access/permissions")
    assert "data" in str(info.value)


def test_newline_secret_never_reaches_the_message(fake, certs):
    secret = "bad\nsecret-4f7a"
    with pytest.raises(mod.WorkerError) as info:
        mod.Api(fake.url, str(certs.ca), TOKEN_ID, secret)
    rendered = rendered_error(info)
    assert secret not in rendered
    assert "4f7a" not in rendered
    assert fake.log == []


@pytest.mark.parametrize("kind", ECHO_KINDS)
@pytest.mark.parametrize(
    "name,form,shape", ECHO_CASES, ids=[case[0] for case in ECHO_CASES]
)
@pytest.mark.parametrize("straddle", [False, True], ids=["plain", "straddled"])
def test_echoed_secret_is_withheld_through_api(fake, certs, kind, name, form, shape, straddle):
    fake.default_error = echo_error(kind, form, shape, straddle)
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))


@pytest.mark.parametrize("kind", ECHO_KINDS)
@pytest.mark.parametrize(
    "name,form,shape", ECHO_CASES, ids=[case[0] for case in ECHO_CASES]
)
@pytest.mark.parametrize("straddle", [False, True], ids=["plain", "straddled"])
def test_echoed_secret_is_withheld_through_main(fake, certs, capsys, kind, name, form, shape, straddle):
    fake.default_error = echo_error(kind, form, shape, straddle)
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    assert code != 0
    assert json.loads(out)["failed"] is True


def inject_data(fake, method, path, value):
    fake.errors[(method, path)] = {"status": 200, "body": {"data": value}}


def action_write(action, fake):
    if action == "provision":
        return "POST", f"/api2/json/nodes/{fake.node}/qemu"
    if action == "start":
        return "POST", f"/api2/json/nodes/{fake.node}/qemu/{VMID}/status/start"
    return "DELETE", f"/api2/json/nodes/{fake.node}/qemu/{VMID}"


TAINT_FORMS = (
    TOKEN_SECRET,
    TOKEN_SECRET.upper(),
    MIXED_SECRET,
    TOKEN_SECRET.replace("-", ""),
    html_encoded(TOKEN_SECRET),
    json_escaped(TOKEN_SECRET),
    percent_encoded(json_escaped(TOKEN_SECRET)),
)


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize("form", TAINT_FORMS)
def test_tainted_http_200_task_result_is_withheld(fake, certs, action, form):
    if action != "provision":
        fake.add_guest()
    method, path = action_write(action, fake)
    inject_data(fake, method, path, f"UPID:{form}")
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert len(writes(fake)) == 1
    if action == "destroy":
        assert VMID in fake.guests["qemu"]


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize("field", ["exitstatus", "status"])
@pytest.mark.parametrize("form", [TOKEN_SECRET, html_encoded(TOKEN_SECRET)])
def test_tainted_task_field_is_withheld(fake, certs, action, field, form):
    if action != "provision":
        fake.add_guest()
    state = {"status": "stopped", "exitstatus": "OK"}
    state[field] = form
    fake.next_task_states = [[state]]
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert len(writes(fake)) == 1


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize("field", ["name", "lock"])
@pytest.mark.parametrize("form", [TOKEN_SECRET, percent_encoded(TOKEN_SECRET)])
def test_tainted_config_field_is_withheld(fake, certs, action, field, form):
    fake.add_guest(config=good_config(**{field: form}))
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert writes(fake) == []


@pytest.mark.parametrize("form", [TOKEN_SECRET, html_encoded(TOKEN_SECRET)])
def test_tainted_permission_map_key_is_withheld(fake, certs, form):
    fake.permissions = {
        "/vms": {"VM.Audit": 1},
        "/access": {"Sys.Audit": 0},
        f"/vms/{form}": {"VM.Audit": 1},
    }
    with pytest.raises(mod.WorkerError) as info:
        mod.require_full_visibility(make_api(fake, certs))
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert len(fake.log) == 1


def test_tainted_acl_entry_is_withheld(fake, certs):
    fake.permissions = visible_permissions()
    fake.acl_override = [acl_entry(TOKEN_SECRET, "token", TOKEN_ID, ROLE_AUDIT)]
    with pytest.raises(mod.WorkerError) as info:
        mod.require_full_visibility(make_api(fake, certs))
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert writes(fake) == []


@pytest.mark.parametrize(
    "value",
    [
        {"outer": {"inner": [TOKEN_SECRET]}},
        {TOKEN_SECRET: {"outer": 1}},
    ],
)
def test_tainted_nested_success_data_is_withheld(fake, certs, value):
    inject_data(fake, "POST", f"/api2/json/nodes/{fake.node}/qemu", value)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))
    assert len(writes(fake)) == 1


@pytest.mark.parametrize(
    "form",
    [
        TOKEN_SECRET,
        TOKEN_SECRET.upper(),
        MIXED_SECRET,
        TOKEN_SECRET.replace("-", ""),
        TOKEN_SECRET.replace("-", "&#45;"),
        html_encoded(TOKEN_SECRET),
        percent_encoded(json_escaped(TOKEN_SECRET)),
    ],
)
def test_reason_only_echo_is_withheld_through_api(fake, certs, form):
    fake.default_error = {
        "status": 500,
        "reason": f"denied {form}",
        "body": {"data": None},
    }
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))


@pytest.mark.parametrize(
    "form",
    [TOKEN_SECRET, TOKEN_SECRET.replace("-", "&#45;"), percent_encoded(json_escaped(TOKEN_SECRET))],
)
@pytest.mark.parametrize("shape", ["value", "nested", "key"])
def test_body_only_echo_with_a_safe_reason_is_withheld(fake, certs, form, shape):
    fake.default_error = {
        "status": 200,
        "reason": "OK",
        "body": data_body(form, shape),
    }
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    assert "withheld" in str(info.value)
    assert_no_secret(rendered_error(info))


@pytest.mark.parametrize("form", [TOKEN_SECRET.replace("-", "&#45;"), percent_encoded(json_escaped(TOKEN_SECRET))])
def test_main_withholds_a_reason_only_echo(fake, certs, capsys, form):
    fake.default_error = {
        "status": 401,
        "reason": f"denied {form}",
        "body": {"data": None},
    }
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize("form", [TOKEN_SECRET, html_encoded(TOKEN_SECRET)])
def test_main_withholds_tainted_task_data(fake, certs, capsys, action, form):
    if action != "provision":
        fake.add_guest()
    method, path = action_write(action, fake)
    inject_data(fake, method, path, f"UPID:{form}")
    overrides = {"action": action}
    if action == "destroy":
        overrides["confirm"] = NAME
    code = run_main(module_args(fake, certs, **overrides))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True


def test_main_withholds_a_tainted_success_message(fake, certs, capsys, monkeypatch):
    monkeypatch.setattr(
        mod,
        "provision",
        lambda *args, **kwargs: {"changed": True, "msg": f"created {TOKEN_SECRET}"},
    )
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code == 0
    assert payload["changed"] is True
    assert "withheld" in payload["msg"]


def test_main_withholds_a_tainted_failure_message(fake, certs, capsys, monkeypatch):
    def refuse(*args, **kwargs):
        raise mod.WorkerError(f"refused {TOKEN_SECRET}")

    monkeypatch.setattr(mod, "provision", refuse)
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert "withheld" in payload["msg"]


def test_legitimate_proxmox_error_body_is_still_shown(fake, certs):
    fake.default_error = {
        "status": 500,
        "body": '{"data": null, "errors": {"vmid": "already exists"}}',
    }
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    assert "already exists" in str(info.value)
    assert "vmid" in str(info.value)
    assert_no_secret(rendered_error(info))


def test_legitimate_error_body_is_shown_without_escapes(fake, certs):
    fake.default_error = {
        "status": 500,
        "body": '{"data": null, "errors": {"value": "caf\\u00e9"}}',
    }
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    assert "caf\u00e9" in str(info.value)
    assert "\\u00e9" not in str(info.value)
    assert_no_secret(rendered_error(info))


def test_deeply_nested_body_is_not_shown(fake, certs):
    fake.default_error = {"status": 200, "body": "[" * 10000 + "]" * 10000}
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    rendered = rendered_error(info)
    assert "<body is not JSON>" in str(info.value)
    assert "[[[[" not in rendered
    assert_no_secret(rendered)


def test_invalid_header_value_hides_the_secret(fake, certs, monkeypatch):
    def refuse(*args, **kwargs):
        raise ValueError(f"invalid header value PVEAPIToken={TOKEN_ID}={TOKEN_SECRET}")

    monkeypatch.setattr(http.client.HTTPSConnection, "request", refuse)
    api = make_api(fake, certs)
    with pytest.raises(mod.WorkerError) as info:
        api.request("GET", "/access/permissions")
    rendered = rendered_error(info)
    assert_no_secret(rendered)
    assert "invalid header value" not in rendered
    assert fake.log == []


@pytest.mark.parametrize(
    "echo",
    [
        TOKEN_SECRET.upper(),
        percent_encoded(TOKEN_SECRET),
        json_escaped(TOKEN_SECRET),
        TOKEN_SECRET.replace("-", "&#45;"),
        percent_encoded(json_escaped(TOKEN_SECRET)),
        TOKEN_SECRET.replace("-", ""),
        MIXED_SECRET,
    ],
    ids=["upper", "percent", "json", "html_dashes", "percent_json", "no_dashes", "mixed"],
)
def test_transport_error_echo_is_withheld(fake, certs, monkeypatch, echo):
    def refuse(*args, **kwargs):
        raise OSError(f"connection reset {echo}")

    monkeypatch.setattr(http.client.HTTPSConnection, "request", refuse)
    with pytest.raises(mod.WorkerError) as info:
        make_api(fake, certs).request("GET", "/access/permissions")
    rendered = rendered_error(info)
    assert "connection reset" not in rendered
    assert_no_secret(rendered)


# --- Credentials -----------------------------------------------------------


@pytest.mark.parametrize("secret", BAD_SECRETS)
def test_non_uuid_secret_is_refused_before_any_connection(fake, certs, secret):
    with pytest.raises(mod.WorkerError) as info:
        mod.Api(fake.url, str(certs.ca), TOKEN_ID, secret)
    rendered = rendered_error(info)
    assert "token_secret must be a UUID" in str(info.value)
    if secret.strip():
        assert secret not in rendered
    assert TOKEN_SECRET not in rendered
    assert fake.log == []


@pytest.mark.parametrize("secret", [TOKEN_SECRET, TOKEN_SECRET.upper()])
def test_uuid_secret_is_accepted(fake, certs, secret):
    api = mod.Api(fake.url, str(certs.ca), TOKEN_ID, secret)
    assert api.token_secret == secret


@pytest.mark.parametrize(
    "token_id",
    [
        "",
        "worker",
        "worker@pve",
        "worker@pve!orca!extra",
        "worker@pve!or ca",
        "work/er@pve!orca",
        "worker@pve:realm!orca",
        "worker\x00@pve!orca",
        "worker@pv\te!orca",
    ],
)
def test_malformed_token_id_is_refused_before_any_connection(fake, certs, token_id):
    with pytest.raises(mod.WorkerError) as info:
        mod.Api(fake.url, str(certs.ca), token_id, TOKEN_SECRET)
    if token_id:
        assert token_id not in str(info.value)
    assert TOKEN_SECRET not in rendered_error(info)
    assert fake.log == []


@pytest.mark.parametrize("token_id", ["worker@pve!orca", "a.b-c_d@ldap-realm!token-1"])
def test_supported_token_ids_are_accepted(fake, certs, token_id):
    api = mod.Api(fake.url, str(certs.ca), token_id, TOKEN_SECRET)
    assert api.token_id == token_id


# --- CA file ----------------------------------------------------------------


@pytest.mark.parametrize("ca_file", ["", "   "], ids=["empty", "whitespace"])
def test_blank_ca_file_is_refused_before_any_connection(fake, certs, capsys, monkeypatch, ca_file):
    # With SSL_CERT_FILE trusting the fake's CA, a fallback to the system CA store
    # would reach the fake server; the refusal must come first.
    monkeypatch.setenv("SSL_CERT_FILE", str(certs.ca))
    with pytest.raises(mod.WorkerError) as info:
        mod.Api(fake.url, ca_file, TOKEN_ID, TOKEN_SECRET).request("GET", "/access/permissions")
    rendered = rendered_error(info)
    assert "ca_file" in str(info.value)
    assert TOKEN_ID not in rendered
    assert_no_secret(rendered)
    assert fake.log == []

    code = run_main(module_args(fake, certs, ca_file=ca_file))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert "ca_file" in payload["msg"]
    assert TOKEN_ID not in out + err
    assert fake.log == []


@pytest.mark.parametrize("ca_file", [None, 0, b"ca.pem"], ids=["none", "int", "bytes"])
def test_non_string_ca_file_is_refused_before_any_connection(fake, certs, monkeypatch, ca_file):
    monkeypatch.setenv("SSL_CERT_FILE", str(certs.ca))
    with pytest.raises(mod.WorkerError) as info:
        mod.Api(fake.url, ca_file, TOKEN_ID, TOKEN_SECRET)
    rendered = rendered_error(info)
    assert "ca_file" in str(info.value)
    assert TOKEN_ID not in rendered
    assert_no_secret(rendered)
    assert fake.log == []


# --- Visibility -------------------------------------------------------------


def test_full_visibility_reads_permissions_then_acl(fake, certs):
    mod.require_full_visibility(make_api(fake, certs))
    assert [entry.path for entry in fake.log] == [
        "/api2/json/access/permissions",
        "/api2/json/access/acl",
    ]


@pytest.mark.parametrize("value", [0, 1])
def test_full_visibility_accepts_either_sys_audit_flag(fake, certs, value):
    fake.permissions = dict(visible_permissions(), **{"/access": {"Sys.Audit": value}})
    mod.require_full_visibility(make_api(fake, certs))


def test_full_visibility_accepts_an_extra_guest_acl_with_audit(fake, certs):
    fake.add_guest(121, name="other", tags="", config={"onboot": 0})
    fake.acl = with_role(fake.acl, "/vms/121", ROLE_AUDIT)
    mod.require_full_visibility(make_api(fake, certs))


def test_full_visibility_accepts_a_pool_without_noaccess(fake, certs):
    fake.add_guest(121, name="other", tags="", config={"onboot": 0})
    fake.pool_members = {"/pool/orca": {121}}
    fake.acl = fake.acl + [
        acl_entry("/pool/orca", "user", WORKER_USER, ROLE_AUDIT, 1),
        acl_entry("/pool/orca", "token", TOKEN_ID, ROLE_AUDIT, 1),
    ]
    mod.require_full_visibility(make_api(fake, certs))


def test_full_visibility_accepts_noaccess_on_a_storage_path(fake, certs):
    fake.acl = fake.acl + [
        acl_entry("/storage/other", "user", WORKER_USER, "NoAccess", 1),
        acl_entry("/storage/other", "token", TOKEN_ID, "NoAccess", 1),
    ]
    mod.require_full_visibility(make_api(fake, certs))


@pytest.mark.parametrize(
    "permissions",
    [
        {},
        {"/vms": {"VM.Audit": 0}},
        {"/vms": {}},
        {"/vms": {"VM.Audit": 1}, "/vms/120": {"VM.Config.Options": 1}},
        {"/vms": {"VM.Audit": 1}, "/vms/120": {}},
        {"/vms": {"VM.Audit": 1}},
        {"/vms": {"VM.Audit": 1}, "/access": {}},
    ],
)
def test_partial_visibility_is_refused(fake, certs, permissions):
    fake.permissions = permissions
    with pytest.raises(mod.WorkerError):
        mod.require_full_visibility(make_api(fake, certs))


@pytest.mark.parametrize(
    "permissions",
    [
        [],
        "/vms",
        {120: {"VM.Audit": 1}},
        {"": {"VM.Audit": 1}},
        {"no-leading-slash": {"VM.Audit": 1}},
        {"/vms": []},
        {"/vms": {"VM.Audit": True}},
        {"/vms": {"VM.Audit": 2}},
        {"/vms": {"VM.Audit": "1"}},
        {"/vms": {1: 1}},
        {"/vms": {"VM.Audit": 1}, "/access": {"Sys.Audit": True}},
        {"/vms": {"VM.Audit": 1}, "/access": {"Sys.Audit": 2}},
        {"/vms": {"VM.Audit": 1}, "/access": {"Sys.Audit": 1}, "/vms/120": {"VM.Audit": 0}},
        {"/vms": {"VM.Audit": 1}, "/access": {"Sys.Audit": 1}, "/vms/120": {}},
    ],
)
def test_malformed_permission_maps_are_refused(fake, certs, permissions):
    fake.permissions = permissions
    with pytest.raises(mod.WorkerError):
        mod.require_full_visibility(make_api(fake, certs))


def test_visibility_map_not_an_object_is_refused(fake, certs):
    fake.permissions = []
    with pytest.raises(mod.WorkerError):
        mod.require_full_visibility(make_api(fake, certs))


ACL_BASELINE = default_acl()


def _acl_case(index, **changes):
    entries = [dict(entry) for entry in ACL_BASELINE]
    entries[index].update(changes)
    return entries


def _acl_case_without(index, key):
    entries = [dict(entry) for entry in ACL_BASELINE]
    del entries[index][key]
    return entries


ACL_MALFORMED = [
    {},
    "entries",
    [],
    [None],
    [1],
    _acl_case(0, path=None),
    _acl_case(0, path=120),
    _acl_case(0, type="role"),
    _acl_case(0, ugid=""),
    _acl_case(0, ugid=1),
    _acl_case(0, roleid=""),
    _acl_case(0, roleid=None),
    _acl_case(0, propagate=True),
    _acl_case(0, propagate=2),
    _acl_case(0, propagate="1"),
    _acl_case_without(0, "path"),
    _acl_case_without(0, "type"),
    _acl_case_without(0, "ugid"),
    _acl_case_without(0, "roleid"),
    _acl_case_without(0, "propagate"),
    without_path(ACL_BASELINE, "/vms"),
    without_path(ACL_BASELINE, "/access"),
    ACL_BASELINE + [None],
]


@pytest.mark.parametrize("entries", ACL_MALFORMED)
def test_malformed_acl_lists_are_refused(fake, certs, entries):
    fake.permissions = visible_permissions()
    fake.acl_override = entries
    with pytest.raises(mod.WorkerError):
        mod.require_full_visibility(make_api(fake, certs))


def test_acl_guest_path_missing_from_the_map_is_refused(fake, certs):
    permissions = visible_permissions()
    permissions.pop(WORKER_PATH)
    fake.permissions = permissions
    with pytest.raises(mod.WorkerError) as info:
        mod.require_full_visibility(make_api(fake, certs))
    assert WORKER_PATH in str(info.value)


def test_empty_acl_list_is_refused(fake, certs):
    fake.add_guest()
    fake.acl = without_path(fake.acl, "/access")
    fake.permissions = visible_permissions()
    with pytest.raises(mod.WorkerError) as info:
        mod.require_full_visibility(make_api(fake, certs))
    assert "empty" in str(info.value)


def test_missing_sys_audit_with_a_restricted_acl_blocks_start(fake, certs):
    fake.add_guest()
    fake.acl = without_path(fake.acl, "/access")
    assert fake.acl_response() == []
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "Sys.Audit" in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("pool", ["/pool", "/pool/orca", "/pool/orca/nested"])
def test_noaccess_on_a_pool_is_refused(fake, certs, pool):
    fake.acl = fake.acl + [acl_entry(pool, "token", TOKEN_ID, "NoAccess", 1)]
    with pytest.raises(mod.WorkerError) as info:
        mod.require_full_visibility(make_api(fake, certs))
    assert pool in str(info.value)


@pytest.mark.parametrize(
    "path", ["/api2/json/access/permissions", "/api2/json/access/acl"]
)
def test_visibility_request_failure_blocks_start(fake, certs, path):
    fake.add_guest()
    fake.errors[("GET", path)] = {"status": 403, "body": {"data": None}}
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


# --- Permission regression --------------------------------------------------


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_worker_path_role_without_audit_blocks_every_action(fake, certs, action):
    fake.add_guest()
    fake.acl = with_role(fake.acl, WORKER_PATH, ROLE_VM_NO_AUDIT)
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert "VM.Audit" in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_worker_path_role_with_audit_passes_the_visibility_guard(fake, certs, action):
    fake.add_guest()
    fake.acl = with_role(fake.acl, WORKER_PATH, ROLE_VM)
    api = make_api(fake, certs)
    mod.require_full_visibility(api)
    assert call_action(action, api, make_settings(fake))["changed"] is (action != "provision")


def test_create_needs_allocate_on_the_worker_path(fake, certs):
    fake.acl = with_role(fake.acl, WORKER_PATH, ROLE_AUDIT)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "VM.Allocate" in str(info.value)
    assert VMID not in fake.guests["qemu"]
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


def test_destroy_removes_only_the_worker_acl_until_grants_are_restored(fake, certs):
    fake.add_guest()
    original = [dict(entry) for entry in fake.acl]
    api = make_api(fake, certs)
    assert mod.destroy(api, make_settings(fake), NAME, 0, 0)["changed"] is True
    assert not [entry for entry in fake.acl if entry["path"] == WORKER_PATH]
    assert {entry["path"] for entry in fake.acl} == {
        "/vms",
        "/access",
        STORAGE_PATH,
        IMAGE_STORAGE_PATH,
        BRIDGE_PATH,
    }
    for path in (STORAGE_PATH, IMAGE_STORAGE_PATH, BRIDGE_PATH):
        assert [entry for entry in fake.acl if entry["path"] == path] == [
            entry for entry in original if entry["path"] == path
        ]

    before = len(fake.log)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(api, make_settings(fake), 0, 0)
    assert "VM.Allocate" in str(info.value)
    assert VMID not in fake.guests["qemu"]
    assert not [entry for entry in fake.log[before:] if entry.method == "DELETE"]

    fake.acl.extend(
        entry for entry in original if entry["path"] == WORKER_PATH
    )
    assert mod.provision(api, make_settings(fake), 0, 0)["changed"] is True


def test_create_needs_allocate_on_the_storage_path(fake, certs):
    fake.roles["OrcaWorkerVmDatastore"] = set(fake.roles[ROLE_VM]) | {
        "Datastore.AllocateSpace"
    }
    fake.acl = with_role(
        without_path(fake.acl, STORAGE_PATH), WORKER_PATH, "OrcaWorkerVmDatastore"
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "Datastore.AllocateSpace" in str(info.value)
    assert VMID not in fake.guests["qemu"]


def test_create_needs_audit_on_the_image_storage(fake, certs):
    fake.acl = without_path(fake.acl, IMAGE_STORAGE_PATH)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "Datastore.Audit" in str(info.value)
    assert VMID not in fake.guests["qemu"]


def test_create_needs_sdn_use_on_the_bridge(fake, certs):
    fake.acl = without_path(fake.acl, BRIDGE_PATH)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "SDN.Use" in str(info.value)
    assert VMID not in fake.guests["qemu"]


def test_resize_needs_allocate_on_the_storage_path(fake, certs):
    fake.add_guest(config=good_config(scsi0=f"{STORAGE}:vm-{VMID}-disk-0,size=32G"))
    fake.acl = without_path(fake.acl, STORAGE_PATH)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "Datastore.AllocateSpace" in str(info.value)
    assert [entry for entry in writes(fake) if entry.path.endswith("/resize")]


# --- Hidden guests ----------------------------------------------------------


HIDDEN_WAYS = (
    "guest_noaccess",
    "guest_no_audit",
    "pool",
    "pool_name",
    "pool_nested",
)

POOL_PATHS = {
    "pool": "/pool",
    "pool_name": "/pool/orca",
    "pool_nested": "/pool/orca/nested",
}


def hide_guest(fake, vmid, how):
    path = f"/vms/{vmid}"
    if how == "guest_noaccess":
        fake.acl = fake.acl + [
            acl_entry(path, "user", WORKER_USER, "NoAccess", 1),
            acl_entry(path, "token", TOKEN_ID, "NoAccess", 1),
        ]
    elif how == "guest_no_audit":
        fake.acl = with_role(fake.acl, path, ROLE_VM_NO_AUDIT)
    else:
        pool = POOL_PATHS[how]
        fake.pool_members = {pool: {vmid}}
        fake.acl = fake.acl + [
            acl_entry(pool, "user", WORKER_USER, "NoAccess", 1),
            acl_entry(pool, "token", TOKEN_ID, "NoAccess", 1),
        ]


def assert_visibility_refusal(info):
    error = str(info.value)
    assert "NoAccess" in error or "VM.Audit" in error or "Sys.Audit" in error


@pytest.mark.parametrize("how", HIDDEN_WAYS)
def test_hidden_running_e2e_vm_blocks_start(fake, certs, how):
    fake.add_guest()
    fake.add_guest(
        9901,
        name="e2e-node",
        tags="",
        status="running",
        maxmem=512 * MIB,
        config={"onboot": 0},
    )
    hide_guest(fake, 9901, how)
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert_visibility_refusal(info)
    assert writes(fake) == []


@pytest.mark.parametrize("how", HIDDEN_WAYS)
def test_hidden_running_onboot_container_blocks_start(fake, certs, how):
    fake.add_guest()
    fake.add_guest(
        130,
        kind="lxc",
        name="busy-container",
        tags="",
        status="running",
        maxmem=8192 * MIB,
        config={"name": "busy-container", "tags": "", "onboot": 1},
    )
    hide_guest(fake, 130, how)
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert_visibility_refusal(info)
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_hidden_guest_blocks_every_action(fake, certs, action):
    fake.add_guest()
    fake.add_guest(
        130,
        kind="lxc",
        name="busy-container",
        tags="",
        status="running",
        maxmem=8192 * MIB,
        config={"name": "busy-container", "tags": "", "onboot": 1},
    )
    hide_guest(fake, 130, "guest_noaccess")
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert_visibility_refusal(info)
    assert writes(fake) == []


# --- Guest listing and identity ---------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"data": "not a list"},
        {"data": {}},
        {"data": [{"vmid": "x", "status": "stopped"}]},
        {"data": [{"vmid": 120, "status": "stopped", "maxmem": "lots"}]},
    ],
)
def test_malformed_guest_list_is_refused(fake, certs, body):
    fake.errors[("GET", f"/api2/json/nodes/{fake.node}/qemu")] = {
        "status": 200,
        "body": body,
    }
    with pytest.raises(mod.WorkerError):
        mod.list_guests(make_api(fake, certs), fake.node)


def test_duplicate_guest_vmid_is_refused(fake, certs):
    fake.add_guest(VMID)
    fake.guests["lxc"][VMID] = {
        "vmid": str(VMID),
        "name": "duplicate",
        "status": "stopped",
        "tags": "",
        "maxmem": MIB,
    }
    with pytest.raises(mod.WorkerError):
        mod.list_guests(make_api(fake, certs), fake.node)


@pytest.mark.parametrize("status", [None, 1, ["running"]])
def test_guest_without_a_status_string_is_refused(fake, certs, status):
    fake.add_guest()
    fake.guests["qemu"][VMID]["status"] = status
    if status is None:
        del fake.guests["qemu"][VMID]["status"]
    with pytest.raises(mod.WorkerError):
        mod.list_guests(make_api(fake, certs), fake.node)


def test_guest_list_parses_vmid_tags_and_missing_name(fake, certs):
    fake.add_guest(VMID, tags="orca-worker;other one", include_maxmem=False)
    del fake.guests["qemu"][VMID]["name"]
    guests = mod.list_guests(make_api(fake, certs), fake.node)
    assert len(guests) == 1
    assert guests[0].vmid == VMID
    assert guests[0].name == ""
    assert guests[0].tags == ("orca-worker", "other", "one")
    assert guests[0].maxmem is None


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize(
    "permissions",
    [
        {},
        {
            "/vms": {"VM.Audit": 1},
            "/access": {"Sys.Audit": 0},
            "/vms/121": {},
        },
    ],
)
def test_visibility_refusal_blocks_every_action(fake, certs, action, permissions):
    fake.add_guest()
    fake.permissions = permissions
    with pytest.raises(mod.WorkerError):
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize("vmid", sorted(mod.E2E_VMIDS) + [99])
def test_e2e_and_low_vmids_are_refused_before_any_request(fake, certs, action, vmid):
    settings = make_settings(fake, vmid=vmid)
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), settings)
    assert str(vmid) in str(info.value)
    assert fake.log == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_name_mismatch_is_refused(fake, certs, action):
    fake.add_guest(config=good_config(name="another-vm"))
    with pytest.raises(mod.WorkerError):
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_tag_mismatch_is_refused(fake, certs, action):
    fake.add_guest(config=good_config(tags="another-tag"))
    with pytest.raises(mod.WorkerError):
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_worker_identity_under_another_vmid_is_refused(fake, certs, action):
    fake.add_guest(121, name=NAME, tags="orca-worker", config=good_config())
    with pytest.raises(mod.WorkerError):
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_container_with_the_worker_vmid_is_refused(fake, certs, action):
    fake.add_guest(VMID, kind="lxc", name="a-container", tags="")
    with pytest.raises(mod.WorkerError):
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert writes(fake) == []


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_locked_worker_vm_is_refused(fake, certs, action):
    fake.add_guest(config=good_config(lock="create"))
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert "create" in str(info.value)
    assert writes(fake) == []


def test_module_e2e_vmids_match_e2e_vars():
    definitions = yaml.safe_load(E2E_VARS.read_text())
    assert set(mod.E2E_VMIDS) == set(definitions["e2e_allowed_vmids"])


# --- Provision --------------------------------------------------------------


def expected_create_form():
    return {
        "vmid": str(VMID),
        "name": NAME,
        "tags": "orca-worker",
        "onboot": "1",
        "cores": "4",
        "cpu": "host",
        "memory": "8192",
        "balloon": "0",
        "scsihw": "virtio-scsi-single",
        "scsi0": f"{STORAGE}:0,import-from={IMAGE_VOLID}",
        "ide2": f"{STORAGE}:cloudinit",
        "boot": "order=scsi0",
        "net0": f"virtio,bridge={BRIDGE}",
        "ostype": "l26",
        "serial0": "socket",
        "ciuser": CI_USER,
        "sshkeys": urllib.parse.quote(SSH_KEY, safe=""),
        "ipconfig0": f"ip={CIDR},gw={GATEWAY}",
        "nameserver": NAMESERVER,
        "ciupgrade": "0",
    }


def test_create_sends_the_exact_form(fake, certs):
    result = mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is True
    creates = [
        entry
        for entry in writes(fake)
        if entry.method == "POST" and entry.path == "/api2/json/nodes/pve-test/qemu"
    ]
    assert len(creates) == 1
    assert creates[0].form == expected_create_form()
    assert "start" not in creates[0].form
    assert all("download-url" not in entry.path for entry in fake.log)


def test_unchanged_rerun_reports_no_change(fake, certs):
    fake.add_guest()
    result = mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is False
    assert writes(fake) == []


def test_create_stores_the_realized_volumes(fake, certs):
    assert mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)["changed"] is True
    config = fake.configs["qemu"][VMID]
    assert config["scsi0"].split(",")[0] == f"{STORAGE}:vm-{VMID}-disk-0"
    assert config["ide2"] == f"{STORAGE}:vm-{VMID}-cloudinit,media=cdrom"


def test_missing_image_is_refused(fake, certs):
    fake.storage_content[IMAGE_STORAGE] = []
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert IMAGE_VOLID in str(info.value)
    assert writes(fake) == []


def test_wrong_image_size_is_refused(fake, certs):
    fake.storage_content[IMAGE_STORAGE][0]["size"] = IMAGE_SIZE + 1
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert str(IMAGE_SIZE) in str(info.value)
    assert writes(fake) == []


def test_duplicate_image_row_is_refused(fake, certs):
    fake.storage_content[IMAGE_STORAGE].append(dict(fake.storage_content[IMAGE_STORAGE][0]))
    with pytest.raises(mod.WorkerError):
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_storage_without_import_content_is_refused(fake, certs):
    fake.storage_status[IMAGE_STORAGE] = {"content": "images,iso"}
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert IMAGE_STORAGE in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("exitstatus", ["1", "WARNINGS: 1"])
def test_failed_create_task_is_reported(fake, certs, exitstatus):
    fake.next_task_states = [[{"status": "stopped", "exitstatus": exitstatus}]]
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "UPID:" in str(info.value)
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


def test_task_timeout_is_reported_and_nothing_is_deleted(fake, certs):
    fake.next_task_states = [[{"status": "running", "exitstatus": None}]]
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "UPID:" in str(info.value)
    assert "left as is" in str(info.value)
    assert len([entry for entry in writes(fake) if entry.method == "POST"]) == 1
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


def test_task_polling_error_is_reported(fake, certs):
    fake.next_task_states = [
        [{"__http__": {"status": 500, "body": "task status unreadable"}}]
    ]
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "UPID:" in str(info.value)
    assert "left as is" in str(info.value)
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


def test_create_request_error_is_reported(fake, certs):
    fake.errors[("POST", f"/api2/json/nodes/{fake.node}/qemu")] = {
        "status": 500,
        "body": "create refused",
    }
    with pytest.raises(mod.WorkerError):
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


def test_interrupted_create_with_a_lock_is_never_replaced(fake, certs):
    fake.add_guest(config=good_config(lock="create"))
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "interrupted" in str(info.value)
    assert not [entry for entry in writes(fake) if entry.method in ("POST", "DELETE")]


@pytest.mark.parametrize("missing", ["scsi0", "ide2"])
def test_interrupted_create_without_required_devices_is_never_replaced(fake, certs, missing):
    config = good_config()
    config.pop(missing)
    fake.add_guest(config=config)
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert missing in str(info.value)
    assert not [entry for entry in writes(fake) if entry.method in ("POST", "DELETE")]


# --- Drift ------------------------------------------------------------------


@pytest.mark.parametrize(
    "key,bad,expected",
    [
        ("cores", 2, "4"),
        ("cpu", "kvm64", "host"),
        ("memory", 4096, "8192"),
        ("balloon", 1, "0"),
        ("onboot", 0, "1"),
        ("ciuser", "someone", CI_USER),
        (
            "sshkeys",
            urllib.parse.quote("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKey other@example", safe=""),
            urllib.parse.quote(SSH_KEY, safe=""),
        ),
        ("ipconfig0", "ip=198.51.100.5/24,gw=198.51.100.1", f"ip={CIDR},gw={GATEWAY}"),
        ("nameserver", "198.51.100.53", NAMESERVER),
        ("ciupgrade", 1, "0"),
    ],
)
def test_fixable_drift_is_classified(fake, key, bad, expected):
    settings = make_settings(fake)
    fixes, grow, errors = mod.drift(settings, good_config(**{key: bad}), True)
    assert fixes == {key: expected}
    assert grow is False
    assert errors == []


def test_equivalent_spellings_are_not_drift(fake):
    settings = make_settings(fake)
    config = good_config(
        cpu="cputype=host",
        memory="current=8192",
        sshkeys=SSH_KEY,
        scsi0=f"{STORAGE}:vm-{VMID}-disk-0,size=61440M",
    )
    assert mod.drift(settings, config, True) == ({}, False, [])


def test_smaller_disk_is_grown(fake):
    settings = make_settings(fake)
    config = good_config(scsi0=f"{STORAGE}:vm-{VMID}-disk-0,size=32G")
    assert mod.drift(settings, config, True) == ({}, True, [])


@pytest.mark.parametrize(
    "disk",
    [
        f"{STORAGE}:vm-{VMID}-disk-0,size=60G",
        f"{STORAGE}:vm-{VMID}-disk-12,size=60G",
        f"{STORAGE}:{VMID}/vm-{VMID}-disk-0.qcow2,size=60G",
        f"{STORAGE}:{VMID}/vm-{VMID}-disk-3.raw,size=60G",
    ],
)
def test_own_disk_volumes_are_accepted(fake, disk):
    assert mod.drift(make_settings(fake), good_config(scsi0=disk), True) == ({}, False, [])


@pytest.mark.parametrize(
    "drive",
    [
        f"{STORAGE}:vm-{VMID}-cloudinit,media=cdrom",
        f"{STORAGE}:{VMID}/vm-{VMID}-cloudinit.qcow2,media=cdrom",
        f"{STORAGE}:{VMID}/vm-{VMID}-cloudinit.raw,media=cdrom",
    ],
)
def test_own_cloudinit_drives_are_accepted(fake, drive):
    assert mod.drift(make_settings(fake), good_config(ide2=drive), True) == ({}, False, [])


BAD_VOLUMES = [
    ("scsi0", f"{STORAGE}:vm-999-disk-0,size=60G"),
    ("scsi0", f"{STORAGE}:vm-999-disk-0,size=32G"),
    ("scsi0", f"{STORAGE}:121/vm-121-disk-0.qcow2,size=60G"),
    ("scsi0", f"{STORAGE}:{VMID}/vm-121-disk-0.qcow2,size=60G"),
    ("scsi0", f"{STORAGE}:121/vm-{VMID}-disk-0.qcow2,size=60G"),
    ("scsi0", f"{STORAGE}:1/vm-{VMID}-disk-0.qcow2,size=32G"),
    ("scsi0", f"{STORAGE}:{VMID}/vm-{VMID}-disk-0.img,size=60G"),
    ("scsi0", f"{STORAGE}:{VMID}/disk-0.qcow2,size=60G"),
    ("scsi0", f"{STORAGE}:0,import-from={IMAGE_VOLID}"),
    ("scsi0", f"{STORAGE}:vm-{VMID}-disk-0"),
    ("scsi0", f"{STORAGE}:{VMID}/vm-{VMID}-disk-0,size=60G"),
    ("scsi0", f"other:vm-{VMID}-disk-0,size=60G"),
    ("ide2", f"{STORAGE}:iso/worker.iso,media=cdrom"),
    ("ide2", f"{STORAGE}:vm-{VMID}-cloudinit.qcow2,media=cdrom"),
    ("ide2", f"{STORAGE}:vm-999-cloudinit,media=cdrom"),
    ("ide2", f"{STORAGE}:{VMID}/vm-121-cloudinit.qcow2,media=cdrom"),
    ("ide2", f"{STORAGE}:121/vm-{VMID}-cloudinit.raw,media=cdrom"),
    ("ide2", f"{STORAGE}:{VMID}/vm-{VMID}-cloudinit.vmdk,media=cdrom"),
    ("ide2", f"{STORAGE}:cloudinit"),
    ("ide2", f"{STORAGE}:vm-{VMID}-cloudinit"),
    ("ide2", f"{STORAGE}:vm-{VMID}-cloudinit,media=disk"),
]


@pytest.mark.parametrize("key,value", BAD_VOLUMES)
def test_unsupported_or_foreign_volumes_are_unfixable(fake, key, value):
    fixes, grow, errors = mod.drift(make_settings(fake), good_config(**{key: value}), True)
    assert key in errors
    assert fixes == {}
    assert grow is False


@pytest.mark.parametrize("action", ["provision", "start"])
@pytest.mark.parametrize("key,value", BAD_VOLUMES)
def test_unsupported_or_foreign_volumes_refuse_without_writing(fake, certs, action, key, value):
    fake.add_guest(config=good_config(cpu="kvm64", **{key: value}))
    with pytest.raises(mod.WorkerError) as info:
        call_action(action, make_api(fake, certs), make_settings(fake))
    assert key in str(info.value)
    assert writes(fake) == []


def test_grow_after_interrupted_resize(fake, certs):
    fake.add_guest(config=good_config(scsi0=f"{STORAGE}:vm-{VMID}-disk-0,size=32G"))
    result = mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is True
    resizes = [entry for entry in writes(fake) if entry.path.endswith("/resize")]
    assert len(resizes) == 1
    assert resizes[0].form == {"disk": "scsi0", "size": "60G"}
    assert "size=60G" in fake.configs["qemu"][VMID]["scsi0"]


def test_fixable_drift_while_running_is_refused(fake, certs):
    fake.add_guest(status="running", config=good_config(cores=2))
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "cores" in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize(
    "key,bad,expected",
    [
        ("scsi0", None, "scsi0"),
        ("scsi0", f"other:vm-{VMID}-disk-0,size=60G", "scsi0"),
        ("scsi0", f"{STORAGE}:vm-{VMID}-disk-0,size=61G", "scsi0"),
        ("scsi0", f"{STORAGE}:vm-{VMID}-disk-0,size=hugeG", "scsi0"),
        ("ide2", f"{STORAGE}:iso/other.iso,media=cdrom", "ide2"),
        ("ide2", f"other:vm-{VMID}-cloudinit", "ide2"),
        ("net0", None, "net0"),
        ("net0", "e1000=AA:BB:CC:DD:EE:01,bridge=vmbr0", "net0"),
        ("net0", "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr1", "net0"),
        ("boot", "order=ide2", "boot"),
        ("scsihw", "virtio-scsi-pci", "scsihw"),
        ("sockets", 2, "sockets"),
        ("serial0", "/dev/ttyS0", "serial0"),
        ("scsi1", "local-lvm:vm-120-disk-1,size=1G", "scsi1"),
        ("net1", "virtio=AA:BB:CC:DD:EE:02,bridge=vmbr0", "net1"),
        ("unused0", "local-lvm:vm-120-disk-2", "unused0"),
        ("cicustom", "user=local:snippets/cloud.yml", "cicustom"),
        ("args", "-serial mon:stdio", "args"),
        ("hookscript", "local:snippets/hook.sh", "hookscript"),
        ("template", 1, "template"),
    ],
)
def test_unfixable_drift_is_an_error(fake, certs, key, bad, expected):
    settings = make_settings(fake)
    fixes, grow, errors = mod.drift(settings, good_config(**{key: bad}), True)
    assert expected in errors
    assert fixes == {}
    assert grow is False
    fake.add_guest(config=good_config(**{key: bad}))
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), settings, 0, 0)
    assert expected in str(info.value)
    assert writes(fake) == []


def test_mixed_fixable_and_unfixable_drift_changes_nothing(fake, certs):
    fake.add_guest(
        config=good_config(cores=2, scsi1="local-lvm:vm-120-disk-1,size=1G")
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "cores" in str(info.value)
    assert "scsi1" in str(info.value)
    assert writes(fake) == []


def test_drift_that_survives_the_update_is_an_error(fake, certs):
    fake.add_guest(config=good_config(cores=2))
    fake.apply_config_updates = False
    with pytest.raises(mod.WorkerError) as info:
        mod.provision(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "cores" in str(info.value)
    puts = [entry for entry in writes(fake) if entry.method == "PUT"]
    assert len(puts) == 1
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


# --- Start ------------------------------------------------------------------


def test_start_succeeds(fake, certs):
    fake.add_guest()
    result = mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is True
    starts = [
        entry
        for entry in writes(fake)
        if entry.method == "POST" and entry.path.endswith("/status/start")
    ]
    assert len(starts) == 1


def test_start_of_a_missing_vm_is_refused(fake, certs):
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_start_of_a_running_vm_reports_no_change(fake, certs):
    fake.add_guest(status="running")
    result = mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is False
    assert writes(fake) == []


@pytest.mark.parametrize("status", ["paused", "suspended"])
def test_start_of_an_unexpected_status_is_refused(fake, certs, status):
    fake.add_guest(status=status)
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_start_with_drift_is_refused(fake, certs):
    fake.add_guest(config=good_config(cores=2))
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "cores" in str(info.value)
    assert writes(fake) == []


def test_memory_exactly_at_the_ceiling_is_allowed(fake, certs):
    fake.add_guest()
    fake.add_guest(121, status="running", name="other", tags="", maxmem=5120 * MIB, config={"onboot": 0})
    result = mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert result["changed"] is True


def test_memory_one_byte_over_the_ceiling_is_refused(fake, certs):
    fake.add_guest()
    fake.add_guest(
        121, status="running", name="other", tags="", maxmem=5120 * MIB + 1,
        config={"onboot": 0},
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "13312" in str(info.value)
    assert writes(fake) == []


def test_running_container_is_counted(fake, certs):
    fake.add_guest()
    fake.add_guest(
        130, kind="lxc", name="a-container", tags="", status="running",
        maxmem=5120 * MIB + 1,
    )
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_paused_guest_is_counted(fake, certs):
    fake.add_guest()
    fake.add_guest(
        121, status="paused", name="other", tags="", maxmem=8192 * MIB,
        config={"onboot": 0},
    )
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_stopped_guests_are_not_counted(fake, certs):
    fake.add_guest()
    fake.add_guest(
        121, status="stopped", name="other", tags="", maxmem=999 * 1024 * MIB,
        config={"onboot": 0},
    )
    assert mod.start(make_api(fake, certs), make_settings(fake), 0, 0)["changed"] is True


@pytest.mark.parametrize("vmid,status", [(9901, "running"), (9902, "paused")])
def test_running_e2e_guest_blocks_the_start(fake, certs, vmid, status):
    fake.add_guest()
    fake.add_guest(vmid, name="e2e", tags="", status=status, maxmem=512 * MIB,
                   config={"onboot": 0})
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert str(vmid) in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
def test_another_guest_with_onboot_blocks_the_start(fake, certs, kind):
    fake.add_guest()
    fake.add_guest(121, kind=kind, name="other", tags="", maxmem=512 * MIB,
                   config={"onboot": "1"})
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert "121" in str(info.value)
    assert writes(fake) == []


def test_unreadable_guest_config_blocks_the_start(fake, certs):
    fake.add_guest()
    fake.add_guest(121, name="other", tags="", maxmem=512 * MIB, config={"onboot": 0})
    fake.errors[("GET", f"/api2/json/nodes/{fake.node}/qemu/121/config")] = {
        "status": 500,
        "body": "config unreadable",
    }
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_missing_maxmem_blocks_the_start(fake, certs):
    fake.add_guest()
    fake.add_guest(
        121, status="running", name="other", tags="", include_maxmem=False,
        config={"onboot": 0},
    )
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_partial_guest_list_blocks_the_start(fake, certs):
    fake.add_guest()
    fake.add_guest(121, name="other", tags="", maxmem=512 * MIB, config={"onboot": 0})
    fake.permissions = {
        "/vms": {"VM.Audit": 1},
        "/access": {"Sys.Audit": 0},
        "/vms/121": {"VM.Audit": 0},
    }
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert writes(fake) == []


def test_failed_start_task_is_reported(fake, certs):
    fake.add_guest()
    fake.next_task_states = [[{"status": "stopped", "exitstatus": "1"}]]
    with pytest.raises(mod.WorkerError):
        mod.start(make_api(fake, certs), make_settings(fake), 0, 0)
    assert not [entry for entry in writes(fake) if entry.method == "DELETE"]


# --- Destroy ----------------------------------------------------------------


@pytest.mark.parametrize("confirm", ["", "wrong-name", NAME.upper()])
def test_destroy_without_the_exact_confirmation_is_refused(fake, certs, confirm):
    fake.add_guest()
    with pytest.raises(mod.WorkerError):
        mod.destroy(make_api(fake, certs), make_settings(fake), confirm, 0, 0)
    assert fake.log == []


@pytest.mark.parametrize("overrides", [{"name": "another-vm"}, {"tags": "another-tag"}])
def test_destroy_of_a_mismatched_vm_is_refused(fake, certs, overrides):
    fake.add_guest(config=good_config(**overrides))
    with pytest.raises(mod.WorkerError):
        mod.destroy(make_api(fake, certs), make_settings(fake), NAME, 0, 0)
    assert writes(fake) == []


def test_destroy_of_an_e2e_vmid_is_refused(fake, certs):
    settings = make_settings(fake, vmid=9903)
    with pytest.raises(mod.WorkerError):
        mod.destroy(make_api(fake, certs), settings, NAME, 0, 0)
    assert fake.log == []


def test_destroy_of_a_running_vm_is_refused(fake, certs):
    fake.add_guest(status="running")
    with pytest.raises(mod.WorkerError):
        mod.destroy(make_api(fake, certs), make_settings(fake), NAME, 0, 0)
    assert writes(fake) == []


def test_destroy_of_an_absent_vm_reports_no_change(fake, certs):
    result = mod.destroy(make_api(fake, certs), make_settings(fake), NAME, 0, 0)
    assert result["changed"] is False
    assert writes(fake) == []


def test_destroy_sends_exactly_one_delete_for_the_worker(fake, certs):
    fake.add_guest()
    result = mod.destroy(make_api(fake, certs), make_settings(fake), NAME, 0, 0)
    assert result["changed"] is True
    deletes = [entry for entry in writes(fake) if entry.method == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0].path == f"/api2/json/nodes/{fake.node}/qemu/{VMID}"
    assert deletes[0].form == {"purge": "1", "destroy-unreferenced-disks": "0"}


def test_failed_destroy_task_is_reported(fake, certs):
    fake.add_guest()
    fake.next_task_states = [[{"status": "stopped", "exitstatus": "1"}]]
    with pytest.raises(mod.WorkerError):
        mod.destroy(make_api(fake, certs), make_settings(fake), NAME, 0, 0)
    deletes = [entry for entry in writes(fake) if entry.method == "DELETE"]
    assert len(deletes) == 1


# --- Secrecy through main() -------------------------------------------------


def run_main(args):
    with patch_module_args(args):
        with pytest.raises(SystemExit) as info:
            mod.main()
    return info.value.code


def main_output(capsys):
    captured = capsys.readouterr()
    assert_no_secret(captured.out + captured.err)
    return captured.out, captured.err


def test_main_success_reports_change_and_hides_the_secret(fake, certs, capsys):
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code == 0
    assert payload["changed"] is True
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code == 0
    assert payload["changed"] is False
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err


def test_main_refusal_hides_the_secret(fake, certs, capsys):
    code = run_main(module_args(fake, certs, vmid=9901))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err
    assert fake.log == []


def test_main_tls_failure_hides_the_secret(fake, certs, capsys):
    code = run_main(module_args(fake, certs, ca_file=str(certs.other_ca)))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err


def test_main_401_echo_hides_the_secret(fake, certs, capsys):
    quoted = urllib.parse.quote(TOKEN_SECRET, safe="")
    fake.default_error = {
        "status": 401,
        "reason": f"denied {TOKEN_SECRET}",
        "body": f"token {TOKEN_SECRET} or {quoted}",
    }
    code = run_main(module_args(fake, certs))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err
    assert quoted not in out and quoted not in err


def test_main_malformed_secret_hides_the_secret(fake, certs, capsys):
    code = run_main(module_args(fake, certs, token_secret="bad\nsecret"))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert "bad\nsecret" not in out and "bad\nsecret" not in err
    assert fake.log == []


@pytest.mark.parametrize("secret", BAD_SECRETS)
def test_main_refuses_a_non_uuid_secret_without_a_connection(fake, certs, capsys, secret):
    code = run_main(module_args(fake, certs, token_secret=secret))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert "token_secret" in out
    assert "Traceback" not in out + err
    if secret.strip():
        assert secret not in out and secret not in err
    assert fake.log == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_secret": ""},
        {"token_secret": "has space"},
        {"token_secret": "tab\there"},
        {"token_id": "worker"},
        {"token_id": "worker@pve!or ca"},
        {"token_id": "work\x00er@pve!orca"},
    ],
)
def test_main_rejects_bad_credentials_without_a_connection(fake, certs, capsys, overrides):
    code = run_main(module_args(fake, certs, **overrides))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert fake.log == []
    for value in overrides.values():
        if value.strip():
            assert value not in out and value not in err


def test_main_bad_argument_hides_the_secret(fake, certs, capsys):
    code = run_main(module_args(fake, certs, action="reboot"))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert TOKEN_SECRET not in out and TOKEN_SECRET not in err


# --- Peer identity ----------------------------------------------------------


def test_parse_peer_accepts_none_or_a_full_identity():
    assert mod.parse_peer("worker", VMID, NAME, "", "") is None
    assert mod.parse_peer("worker", VMID, NAME, None, None) is None
    assert mod.parse_peer("worker", VMID, NAME, "121", "openbot-vm") == mod.Peer(
        121, "openbot-vm", "openbot"
    )
    assert mod.parse_peer("openbot", OPENBOT_VMID, OPENBOT_NAME, "120", NAME) == mod.Peer(
        120, NAME, "orca-worker"
    )


@pytest.mark.parametrize("action", ACTION_NAMES)
@pytest.mark.parametrize(
    "peer_vmid,peer_name",
    [
        ("121", ""),
        ("", "openbot-vm"),
        ("0121", "openbot-vm"),
        ("12a", "openbot-vm"),
        ("-5", "openbot-vm"),
        ("99", "openbot-vm"),
        ("9901", "openbot-vm"),
        (str(VMID), "openbot-vm"),
        ("121", NAME),
        ("121", "bad,name"),
    ],
)
def test_main_refuses_a_bad_peer_before_any_request(
    fake, certs, capsys, action, peer_vmid, peer_name
):
    overrides = {
        "action": action,
        "peer_vmid": peer_vmid,
        "peer_name": peer_name,
    }
    if action == "destroy":
        overrides["confirm"] = NAME
    code = run_main(module_args(fake, certs, **overrides))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert fake.log == []


# --- OpenBot lifecycle ------------------------------------------------------


def test_openbot_create_sends_its_fixed_size(fake, certs):
    grant_openbot(fake)
    result = mod.provision(make_api(fake, certs), openbot_settings(fake), 0, 0)
    assert result["changed"] is True
    creates = [
        entry
        for entry in writes(fake)
        if entry.method == "POST"
        and entry.path == f"/api2/json/nodes/{fake.node}/qemu"
    ]
    assert len(creates) == 1
    form = creates[0].form
    assert form["cores"] == "4"
    assert form["memory"] == "4096"
    assert form["onboot"] == "1"
    assert form["tags"] == "openbot"
    assert form["name"] == OPENBOT_NAME
    assert form["vmid"] == str(OPENBOT_VMID)
    resizes = [entry for entry in writes(fake) if entry.path.endswith("/resize")]
    assert len(resizes) == 1
    assert resizes[0].form["size"] == "60G"
    assert (
        mod.provision(make_api(fake, certs), openbot_settings(fake), 0, 0)["changed"]
        is False
    )


def test_openbot_start_and_destroy(fake, certs):
    grant_openbot(fake)
    add_openbot(fake)
    result = mod.start(make_api(fake, certs), openbot_settings(fake), 0, 0)
    assert result["changed"] is True
    starts = [
        entry
        for entry in writes(fake)
        if entry.method == "POST"
        and entry.path == f"/api2/json/nodes/{fake.node}/qemu/{OPENBOT_VMID}/status/start"
    ]
    assert len(starts) == 1
    assert fake.guests["qemu"][OPENBOT_VMID]["status"] == "stopped"
    result = mod.destroy(
        make_api(fake, certs), openbot_settings(fake), OPENBOT_NAME, 0, 0
    )
    assert result["changed"] is True
    deletes = [entry for entry in writes(fake) if entry.method == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0].path == f"/api2/json/nodes/{fake.node}/qemu/{OPENBOT_VMID}"


@pytest.mark.parametrize("action", ACTION_NAMES)
def test_openbot_refuses_a_vm_with_the_worker_tag(fake, certs, action):
    grant_openbot(fake)
    add_openbot(fake, tags="orca-worker")
    with pytest.raises(mod.WorkerError):
        call_action(
            action, make_api(fake, certs), openbot_settings(fake), confirm=OPENBOT_NAME
        )
    assert writes(fake) == []


def test_openbot_memory_drift_is_fixed_to_4096(fake, certs):
    grant_openbot(fake)
    add_openbot(fake, memory=8192, maxmem=8192 * MIB)
    result = mod.provision(make_api(fake, certs), openbot_settings(fake), 0, 0)
    assert result["changed"] is True
    puts = [
        entry
        for entry in writes(fake)
        if entry.method == "PUT"
        and entry.path == f"/api2/json/nodes/{fake.node}/qemu/{OPENBOT_VMID}/config"
    ]
    assert len(puts) == 1
    assert puts[0].form["memory"] == "4096"


def test_openbot_messages_name_the_openbot_vm(fake, certs):
    with pytest.raises(mod.WorkerError) as info:
        mod.start(make_api(fake, certs), openbot_settings(fake), 0, 0)
    assert "OpenBot VM 121 does not exist" in str(info.value)


# --- Start beside the peer --------------------------------------------------


DIRECTIONS = ["worker", "openbot"]


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_start_beside_the_running_peer(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    result = mod.start(
        make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
    )
    assert result["changed"] is True
    starts = [
        entry
        for entry in writes(fake)
        if entry.method == "POST"
        and entry.path
        == f"/api2/json/nodes/{fake.node}/qemu/{own_vmid(direction)}/status/start"
    ]
    assert len(starts) == 1


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_start_beside_the_stopped_peer(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="stopped")
    result = mod.start(
        make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
    )
    assert result["changed"] is True
    starts = [
        entry
        for entry in writes(fake)
        if entry.method == "POST"
        and entry.path
        == f"/api2/json/nodes/{fake.node}/qemu/{own_vmid(direction)}/status/start"
    ]
    assert len(starts) == 1


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_peer_without_a_configured_identity_blocks_the_start(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    with pytest.raises(mod.WorkerError) as info:
        mod.start(
            make_api(fake, certs), own_settings_without_peer(fake, direction), 0, 0
        )
    assert str(peer_vmid(direction)) in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize(
    "case,overrides",
    [
        ("wrong-vmid", {"vmid": 122}),
        ("wrong-name", {"name": "another-vm"}),
        ("missing-tag", {"tags": ""}),
        ("wrong-tag", {"tags": "other"}),
        ("lxc-kind", {"kind": "lxc", "onboot": 1}),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_partial_peer_match_blocks_the_start(fake, certs, direction, case, overrides):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, **overrides)
    with pytest.raises(mod.WorkerError):
        mod.start(
            make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
        )
    assert writes(fake) == []


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_other_onboot_guest_beside_the_peer_blocks_the_start(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    fake.add_guest(
        130,
        name="third-vm",
        tags="",
        status="stopped",
        maxmem=512 * MIB,
        config={"name": "third-vm", "tags": "", "onboot": 1},
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.start(
            make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
        )
    message = str(info.value)
    assert "130" in message
    assert str(peer_vmid(direction)) not in message
    assert writes(fake) == []


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_one_more_guest_reaches_the_ceiling(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    fake.add_guest(
        130,
        name="third-vm",
        tags="",
        status="running",
        maxmem=1024 * MIB,
        config={"name": "third-vm", "tags": "", "onboot": 0},
    )
    result = mod.start(
        make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
    )
    assert result["changed"] is True


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_one_more_guest_above_the_ceiling_is_refused(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    fake.add_guest(
        130,
        name="third-vm",
        tags="",
        status="running",
        maxmem=1024 * MIB + 1,
        config={"name": "third-vm", "tags": "", "onboot": 0},
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.start(
            make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
        )
    assert "13312" in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_running_e2e_guest_blocks_the_start_beside_the_peer(fake, certs, direction):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    fake.add_guest(
        9901,
        name="e2e-node",
        tags="",
        status="running",
        maxmem=512 * MIB,
        config={"name": "e2e-node", "tags": "", "onboot": 0},
    )
    with pytest.raises(mod.WorkerError) as info:
        mod.start(
            make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
        )
    assert "9901" in str(info.value)
    assert writes(fake) == []


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize("target", ["peer", "other"])
def test_hidden_guest_blocks_the_start_beside_the_peer(fake, certs, direction, target):
    grant_openbot(fake)
    add_own_guest(fake, direction)
    add_peer_guest(fake, direction, onboot=1, status="running")
    if target == "other":
        fake.add_guest(
            130,
            name="third-vm",
            tags="",
            status="running",
            maxmem=512 * MIB,
            config={"name": "third-vm", "tags": "", "onboot": 0},
        )
        hide_guest(fake, 130, "guest_noaccess")
    else:
        hide_guest(fake, peer_vmid(direction), "guest_noaccess")
    with pytest.raises(mod.WorkerError) as info:
        mod.start(
            make_api(fake, certs), own_settings_with_peer(fake, direction), 0, 0
        )
    assert_visibility_refusal(info)
    assert writes(fake) == []


# --- VM types ---------------------------------------------------------------


def test_vm_types_are_exactly_worker_and_openbot():
    assert set(mod.VM_TYPES) == {"worker", "openbot"}
    worker = mod.VM_TYPES["worker"]
    openbot = mod.VM_TYPES["openbot"]
    assert (worker.label, worker.cores, worker.memory_mib, worker.disk_gib, worker.tag) == (
        "worker",
        4,
        8192,
        60,
        "orca-worker",
    )
    assert (openbot.label, openbot.cores, openbot.memory_mib, openbot.disk_gib, openbot.tag) == (
        "OpenBot",
        4,
        4096,
        60,
        "openbot",
    )


def test_settings_default_to_the_worker_type(fake):
    assert make_settings(fake).vm_type is mod.VM_TYPES["worker"]


def test_main_refuses_an_unknown_vm_type(fake, certs, capsys):
    code = run_main(module_args(fake, certs, vm_type="other"))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert fake.log == []


@pytest.mark.parametrize(
    "argument,value",
    [
        ("cores", 4),
        ("memory", 4096),
        ("memory_mib", 4096),
        ("disk", 60),
        ("disk_gib", 60),
        ("tag", "openbot"),
    ],
)
def test_main_has_no_size_argument(fake, certs, capsys, argument, value):
    code = run_main(module_args(fake, certs, **{argument: value}))
    out, err = main_output(capsys)
    payload = json.loads(out)
    assert code != 0
    assert payload["failed"] is True
    assert fake.log == []


# --- Ansible files ----------------------------------------------------------


def load_yaml(path):
    return yaml.safe_load(Path(path).read_text())


def test_worker_playbook_shape():
    playbook = load_yaml(WORKER_PLAYBOOK)
    assert isinstance(playbook, list) and len(playbook) == 2
    play = playbook[0]
    assert play["name"]
    assert play["hosts"] == "localhost"
    assert play["connection"] == "local"
    assert play["gather_facts"] is False
    assert [role["role"] for role in play["roles"]] == ["worker_vm"]
    assert play["roles"][0]["when"] == "worker_action != 'configure'"
    pre_tasks = play["pre_tasks"]
    assert len(pre_tasks) == 1
    assert pre_tasks[0]["name"]
    assertion = pre_tasks[0]["ansible.builtin.assert"]
    conditions = assertion["that"]
    assert isinstance(conditions, list)
    assert "worker_action is defined" in conditions
    match = re.search(r"\[([^\]]*)\]", conditions[1])
    allowed = ast.literal_eval(f"[{match.group(1)}]")
    assert set(allowed) == {"provision", "start", "destroy", "configure"}
    assert playbook[1]["name"] == "Configure the worker host"
    assert playbook[1]["hosts"] == "worker_host"


def test_role_defaults_read_the_gitignored_env_file():
    defaults = load_yaml(ROLE_DEFAULTS)
    assert defaults["worker_vm_env_file"] == "{{ playbook_dir }}/../config/worker.env"
    keys = {
        "worker_vm_api_url": "WORKER_PVE_API_URL",
        "worker_vm_ca_file": "WORKER_PVE_CA_FILE",
        "worker_vm_token_id": "WORKER_PVE_TOKEN_ID",
        "worker_vm_node": "WORKER_NODE",
        "worker_vm_vmid": "WORKER_VMID",
        "worker_vm_name": "WORKER_NAME",
        "worker_vm_storage": "WORKER_STORAGE",
        "worker_vm_bridge": "WORKER_BRIDGE",
        "worker_vm_image_volid": "WORKER_IMAGE_VOLID",
        "worker_vm_image_size": "WORKER_IMAGE_SIZE",
        "worker_vm_ci_user": "WORKER_CI_USER",
        "worker_vm_ssh_key": "WORKER_SSH_KEY",
        "worker_vm_ipv4_cidr": "WORKER_IPV4_CIDR",
        "worker_vm_gateway": "WORKER_GATEWAY",
        "worker_vm_nameserver": "WORKER_NAMESERVER",
    }
    for variable, env_key in keys.items():
        value = defaults[variable]
        assert "lookup('ansible.builtin.ini'" in value
        assert env_key in value
        assert "worker_vm_env_file" in value
    assert (
        "lookup('ansible.builtin.env', 'WORKER_PVE_TOKEN_SECRET')"
        in defaults["worker_vm_token_secret"]
    )
    assert "worker_confirm | default('')" in defaults["worker_vm_confirm"]


def test_role_task_passes_every_required_module_argument():
    tasks = load_yaml(ROLE_TASKS)
    assert isinstance(tasks, list) and tasks
    task = tasks[-1]
    assert "pve_worker_vm" in task
    assert task["name"]
    arguments = task["pve_worker_vm"]
    expected = {
        "action",
        "api_url",
        "ca_file",
        "token_id",
        "token_secret",
        "node",
        "vmid",
        "name",
        "storage",
        "bridge",
        "image_volid",
        "image_size",
        "ci_user",
        "ssh_key",
        "ipv4_cidr",
        "gateway",
        "nameserver",
        "peer_vmid",
        "peer_name",
        "confirm",
    }
    assert set(arguments) == expected
    assert "poll_interval" not in arguments
    assert "task_timeout" not in arguments
    assert arguments["token_secret"] == "{{ worker_vm_token_secret }}"
    assert arguments["action"] == "{{ worker_action }}"


def test_no_ansible_file_weakens_tls():
    for path in (WORKER_PLAYBOOK, ROLE_DEFAULTS, ROLE_TASKS):
        assert "validate_certs" not in Path(path).read_text()


@pytest.mark.parametrize(
    "content,expected_vmid,expected_name",
    [
        ("OTHER=1\n", "", ""),
        ("WORKER_OPENBOT_VMID=\nWORKER_OPENBOT_NAME=\n", "", ""),
        (
            "WORKER_OPENBOT_VMID=121\nWORKER_OPENBOT_NAME=openbot-vm\n",
            "121",
            "openbot-vm",
        ),
    ],
    ids=["absent", "empty", "set"],
)
def test_worker_role_reads_the_openbot_identity(
    tmp_path, content, expected_vmid, expected_name
):
    env_file = tmp_path / "worker.env"
    env_file.write_text(content)
    defaults = load_yaml(ROLE_DEFAULTS)
    templar = Templar(
        loader=DataLoader(), variables={"worker_vm_env_file": str(env_file)}
    )
    assert (
        templar.template(trust_as_template(defaults["worker_vm_openbot_vmid"]))
        == expected_vmid
    )
    assert (
        templar.template(trust_as_template(defaults["worker_vm_openbot_name"]))
        == expected_name
    )


def test_role_asserts_the_ca_file_setting_before_the_module():
    tasks = load_yaml(ROLE_TASKS)
    assert isinstance(tasks, list) and len(tasks) == 2
    assert tasks[0]["name"] == "Require the Proxmox CA file setting"
    assertion = tasks[0]["ansible.builtin.assert"]
    that = assertion["that"]
    if isinstance(that, str):
        that = [that]
    assert that == [CA_FILE_ASSERT]
    fail_msg = assertion["fail_msg"]
    assert "WORKER_PVE_CA_FILE" in fail_msg
    assert "{{" not in fail_msg and "{%" not in fail_msg
    assert tasks[1]["name"] == "Run the requested worker VM lifecycle action"
    assert "pve_worker_vm" in tasks[1]
    check = jinja2.Environment().compile_expression(that[0])
    for value in ("", "   ", "\t\n"):
        assert check(worker_vm_ca_file=value) is False
    assert check(worker_vm_ca_file="/etc/pve-orchenv/pve-ca.pem") is True


# --- Operator documentation -------------------------------------------------


def test_worker_docs_say_the_ca_file_setting_is_required():
    section = WORKER_DOCS.read_text().split("### Configuration", 1)[1].split(
        "### Image staging", 1
    )[0]
    text = " ".join(section.split())
    assert "`WORKER_PVE_CA_FILE` is required" in text
    assert (
        "an empty or whitespace-only value stops the play before any Proxmox API call"
        in text
    )


def test_worker_docs_scope_storage_and_bridge_grants():
    text = WORKER_DOCS.read_text()
    lines = text.splitlines()
    role_add = [line for line in lines if "pveum role add" in line]
    vm_roles = [line for line in role_add if "OrcaWorkerVm" in line]
    assert vm_roles
    for line in vm_roles:
        assert "Datastore" not in line

    storage_lines = [
        line for line in lines if "pveum acl modify /storage/local-lvm" in line
    ]
    assert len(storage_lines) == 2
    assert len([line for line in storage_lines if "--users" in line]) == 1
    assert len([line for line in storage_lines if "--tokens" in line]) == 1
    for line in storage_lines:
        match = re.search(r"--roles (\S+)", line)
        assert match, line
        role = match.group(1)
        assert any(
            f"role add {role} " in definition and "Datastore.AllocateSpace" in definition
            for definition in role_add
        ), line

    access_lines = [
        line
        for line in lines
        if "pveum acl modify /access --roles OrcaWorkerAcl" in line
    ]
    assert len(access_lines) == 2
    assert len([line for line in access_lines if "--users" in line]) == 1
    assert len([line for line in access_lines if "--tokens" in line]) == 1
    for line in access_lines:
        assert "--propagate 0" in line
    assert any(
        "role add OrcaWorkerAcl " in line and "Sys.Audit" in line for line in role_add
    )

    checks = [line for line in lines if "pvesh get /access/permissions" in line]
    assert checks
    for line in checks:
        assert "--userid 'worker@pve!orca'" in line

    assert re.search(r"token secret[^\n]*UUID", text, re.IGNORECASE)
    assert "caller" in text


def test_worker_docs_explain_the_visibility_proof():
    text = WORKER_DOCS.read_text()
    assert "GET /access/permissions" in text
    assert "GET /access/acl" in text
    assert re.search(
        r"GET /access/acl[^\n]*Sys\.Audit[^\n]*/access", text, re.IGNORECASE
    )
    assert re.search(
        r"Such\s+overrides\s+make\s+every\s+action\s+refuse", text, re.IGNORECASE
    )
    assert re.search(r"/access[^\n]*survive[^\n]*destroy", text, re.IGNORECASE)
    assert re.search(r"Sys\.Audit[^\n]*/access", text, re.IGNORECASE)


def test_docs_say_sys_audit_reads_the_whole_acl_list():
    text = " ".join(WORKER_DOCS.read_text().split())
    assert "lets the token read the whole ACL list" in text
    assert "only lets the token read its own ACL list" not in text

