"""Snapshot the supported worker drop-ins; refuse any other drop-in location."""

import base64
import json
from pathlib import Path
import stat
import subprocess
import sys


SERVICE = "orca-worker.service"
FRAGMENT = Path("/etc/systemd/system") / SERVICE
DROPIN_DIR = FRAGMENT.with_suffix(".service.d")
BUS = "org.freedesktop.systemd1"
MANAGER = "/org/freedesktop/systemd1"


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


def snapshot(unit_paths: list[Path], supported: Path) -> list[dict]:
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
    for entry in children(supported):
        if not is_dropin(entry):
            continue
        if not stat.S_ISREG(entry.lstat().st_mode):
            raise ValueError(f"worker drop-in must be a regular file: {entry}")
        result.append({
            "item": {"path": str(entry)},
            "content": base64.b64encode(entry.read_bytes()).decode("ascii"),
        })
    return result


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


def main() -> None:
    unit_paths = get_property(MANAGER, "Manager", "UnitPath")
    dropins = snapshot([Path(path) for path in unit_paths], DROPIN_DIR)
    if len(sys.argv) > 1:
        verify_loaded(dropins, json.loads(sys.argv[1]))
    print(json.dumps(dropins))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Cannot validate {SERVICE} configuration: {exc}")
