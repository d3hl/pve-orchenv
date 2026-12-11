"""Snapshot the supported worker drop-ins; refuse any other drop-in location."""

import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import sys


SERVICE = "orca-worker.service"
FRAGMENT = Path("/etc/systemd/system") / SERVICE
DROPIN_DIR = FRAGMENT.with_suffix(".service.d")
BUS = "org.freedesktop.systemd1"
MANAGER = "/org/freedesktop/systemd1"

SYNTAX_EXPLANATION = (
    "has a line ending in a backslash, an unsupported control character, a section "
    "other than [Service], a setting before its first [Service] line or a multi-command "
    "ExecStart line, which configure cannot read reliably"
)


def dropin_syntax_problem(text: str) -> bool:
    return bool(
        re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text)
        or re.search(r"(?m)\\[ \t]*$", text)
        or re.search(r"(?m)^[ \t]*\[(?!Service\][ \t]*$)", text)
        or not re.match(
            r"(?:[ \t]*(?:[#;][^\n]*)?\n)*(?:[ \t]*\[Service\]|[ \t]*(?:[#;][^\n]*)?\Z)",
            text,
        )
        or re.search(r"(?m)^[ \t]*ExecStart[ \t]*=(?:[^\n]*[ \t])?;(?=[ \t]|$)", text)
    )


def bus(*args: str):
    result = subprocess.run(
        ["/usr/bin/busctl", "--json=short", *args],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(result.stdout)["data"]


def get_property(path: str, interface: str, name: str):
    return bus("get-property", BUS, path, f"{BUS}.{interface}", name)


def children(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []


def is_dropin(path: Path) -> bool:
    return not path.name.startswith(".") and path.name.endswith(".conf")


def effective_exec(texts: list[str]) -> tuple[bool, list[str]]:
    joined = "\n".join(texts)
    after = re.sub(r"(?ms)\A.*^[ \t]*ExecStart[ \t]*=[ \t]*(?:\n|\Z)", "", joined)
    reset = after != joined
    paths = re.findall(r"(?m)^[ \t]*ExecStart[ \t]*=[ \t]*(\S+)", after)
    return reset, paths


def snapshot(unit_paths: list[Path], supported: Path, owner: int = 0) -> dict:
    # Resolve aliases, including a link to the managed fragment before it exists.
    names = {SERVICE}
    for root in unit_paths:
        for entry in children(root):
            if (
                entry.suffix == ".service" and entry.name != SERVICE
                and entry.is_symlink() and entry.resolve().name == SERVICE
            ):
                names.add(entry.name)

    directories = {"service.d"}
    for name in names:
        directories.add(name + ".d")
        directories.update(
            name[:index + 1] + ".service.d"
            for index, character in enumerate(name) if character == "-"
        )

    for root in unit_paths:
        for name in sorted(directories):
            directory = root / name
            if directory != supported:
                for entry in children(directory):
                    if is_dropin(entry):
                        raise ValueError(f"unsupported worker drop-in: {entry}")

    if supported.is_symlink():
        raise ValueError(f"worker drop-in folder must not be a symlink: {supported}")
    result = []
    texts: list[str] = []
    for entry in children(supported):
        if not is_dropin(entry):
            continue
        info = entry.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"worker drop-in must be a regular file: {entry}")
        if info.st_uid != owner:
            raise ValueError(f"worker drop-in must be owned by root: {entry}")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError(f"worker drop-in must not be writable by group or others: {entry}")
        data = entry.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"worker drop-in must be valid UTF-8: {entry}") from exc
        if dropin_syntax_problem(text):
            raise ValueError(f"{entry} {SYNTAX_EXPLANATION}; orca-worker.service was not installed")
        for line in text.splitlines():
            setting = re.match(
                r"[ \t]*(User|Group|ExecStartPre|ExecStartPost|ExecReload)[ \t]*=[ \t]*(.*?)[ \t]*$",
                line,
            )
            if setting is None:
                continue
            name, value = setting.groups()
            if name in ("User", "Group") and value == "worker":
                continue
            raise ValueError(
                f"worker drop-in {entry} sets {name}, which configure does not allow"
            )
        texts.append(text)
        result.append({
            "item": {"path": str(entry)},
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    reset, paths = effective_exec(texts)
    return {"dropins": result, "exec_start_reset": reset, "exec_start": paths}


def verify_loaded(dropins: list[dict], expected_exec: list[str]) -> None:
    # LoadUnit also handles the first configure, when the unit isn't running yet.
    (path,) = bus("call", BUS, MANAGER, f"{BUS}.Manager", "LoadUnit", "s", SERVICE)
    if get_property(path, "Unit", "LoadState") != "loaded":
        raise ValueError(f"systemd could not load {SERVICE}")
    if get_property(path, "Unit", "FragmentPath") != str(FRAGMENT):
        raise ValueError(f"systemd loaded an unexpected fragment for {SERVICE}")
    paths = get_property(path, "Unit", "DropInPaths")
    if paths != [entry["item"]["path"] for entry in dropins]:
        raise ValueError(f"systemd loaded unexpected drop-ins for {SERVICE}: {paths}")
    paths = [command[0] for command in get_property(path, "Service", "ExecStart")]
    if paths != expected_exec:
        raise ValueError(f"systemd loaded unchecked ExecStart paths for {SERVICE}: {paths}")
    for name in ("User", "Group"):
        if get_property(path, "Service", name) != "worker":
            raise ValueError(f"systemd loaded {SERVICE} with an unexpected {name}")
    for name in ("ExecStartPre", "ExecStartPost", "ExecReload"):
        if get_property(path, "Service", name):
            raise ValueError(f"systemd loaded {SERVICE} with an unexpected {name}")


def main() -> None:
    unit_paths = get_property(MANAGER, "Manager", "UnitPath")
    result = snapshot([Path(path) for path in unit_paths], DROPIN_DIR)
    if len(sys.argv) > 1:
        verify_loaded(result["dropins"], json.loads(sys.argv[1]))
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Cannot validate {SERVICE} configuration: {exc}")
