"""The openbot_vm role's files and the shared module link, checked offline."""
from __future__ import annotations

import os
import re
from pathlib import Path

import jinja2
import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

REPO = Path(__file__).resolve().parents[3]
ROLE = REPO / "ansible" / "roles" / "openbot_vm"
MODULE = ROLE / "library" / "pve_worker_vm.py"
WORKER_MODULE = REPO / "ansible" / "roles" / "worker_vm" / "library" / "pve_worker_vm.py"
DEFAULTS = ROLE / "defaults" / "main.yml"
TASKS = ROLE / "tasks" / "main.yml"

# ansible-core only registers lookups after plugin loading; the ini lookup needs it.
init_plugin_loader([])

INI_KEYS = {
    "openbot_vm_api_url": "OPENBOT_PVE_API_URL",
    "openbot_vm_ca_file": "OPENBOT_PVE_CA_FILE",
    "openbot_vm_token_id": "OPENBOT_PVE_TOKEN_ID",
    "openbot_vm_node": "OPENBOT_NODE",
    "openbot_vm_vmid": "OPENBOT_VMID",
    "openbot_vm_name": "OPENBOT_NAME",
    "openbot_vm_storage": "OPENBOT_STORAGE",
    "openbot_vm_bridge": "OPENBOT_BRIDGE",
    "openbot_vm_image_volid": "OPENBOT_IMAGE_VOLID",
    "openbot_vm_image_size": "OPENBOT_IMAGE_SIZE",
    "openbot_vm_ci_user": "OPENBOT_CI_USER",
    "openbot_vm_ssh_key": "OPENBOT_SSH_KEY",
    "openbot_vm_ipv4_cidr": "OPENBOT_IPV4_CIDR",
    "openbot_vm_gateway": "OPENBOT_GATEWAY",
    "openbot_vm_nameserver": "OPENBOT_NAMESERVER",
    "openbot_vm_worker_vmid": "OPENBOT_WORKER_VMID",
    "openbot_vm_worker_name": "OPENBOT_WORKER_NAME",
}

EXPECTED_VALUES = {
    "OPENBOT_PVE_API_URL": "https://192.0.2.10:8006",
    "OPENBOT_PVE_CA_FILE": "/etc/pve-orchenv/openbot-ca.pem",
    "OPENBOT_PVE_TOKEN_ID": "openbot@pve!openbot",
    "OPENBOT_NODE": "pve-test",
    "OPENBOT_VMID": "121",
    "OPENBOT_NAME": "openbot-vm",
    "OPENBOT_STORAGE": "local-lvm",
    "OPENBOT_BRIDGE": "vmbr0",
    "OPENBOT_IMAGE_VOLID": "local:import/debian-13-openbot.qcow2",
    "OPENBOT_IMAGE_SIZE": "2147483648",
    "OPENBOT_CI_USER": "openbot",
    "OPENBOT_SSH_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalOpenBotTestKey openbot@example",
    "OPENBOT_IPV4_CIDR": "192.0.2.21/24",
    "OPENBOT_GATEWAY": "192.0.2.1",
    "OPENBOT_NAMESERVER": "192.0.2.53",
}

WORKER_KEYS = {
    "openbot_vm_worker_vmid": "OPENBOT_WORKER_VMID",
    "openbot_vm_worker_name": "OPENBOT_WORKER_NAME",
}


def load(path):
    return yaml.safe_load(Path(path).read_text())


def env_text(values):
    return "".join(f"{key}={value}\n" for key, value in values.items())


def templar_for(env_file):
    return Templar(loader=DataLoader(), variables={"openbot_vm_env_file": str(env_file)})


def test_module_is_a_link_to_the_worker_module():
    assert MODULE.is_symlink() is True
    assert os.readlink(MODULE) == "../../worker_vm/library/pve_worker_vm.py"
    assert MODULE.resolve() == WORKER_MODULE.resolve()


def test_defaults_read_openbot_env():
    defaults = load(DEFAULTS)
    assert defaults["openbot_vm_env_file"] == "{{ playbook_dir }}/../config/openbot.env"
    for variable, env_key in INI_KEYS.items():
        value = defaults[variable]
        assert "lookup('ansible.builtin.ini'" in value
        assert env_key in value
        assert "openbot_vm_env_file" in value
    assert (
        defaults["openbot_vm_token_secret"]
        == "{{ lookup('ansible.builtin.env', 'OPENBOT_PVE_TOKEN_SECRET') }}"
    )
    assert "openbot_confirm | default('')" in defaults["openbot_vm_confirm"]


def test_defaults_render_from_the_env_file(tmp_path):
    env_file = tmp_path / "openbot.env"
    env_file.write_text(env_text(EXPECTED_VALUES))
    defaults = load(DEFAULTS)
    templar = templar_for(env_file)
    for variable, env_key in INI_KEYS.items():
        if variable in WORKER_KEYS:
            continue
        rendered = templar.template(trust_as_template(defaults[variable]))
        assert rendered == EXPECTED_VALUES[env_key]
    for variable in WORKER_KEYS:
        assert templar.template(trust_as_template(defaults[variable])) == ""
    worker_values = {
        "OPENBOT_WORKER_VMID": "120",
        "OPENBOT_WORKER_NAME": "orca-worker-vm",
    }
    env_file.write_text(env_text({**EXPECTED_VALUES, **worker_values}))
    templar = templar_for(env_file)
    for variable, env_key in WORKER_KEYS.items():
        rendered = templar.template(trust_as_template(defaults[variable]))
        assert rendered == worker_values[env_key]


def test_role_never_reads_worker_settings():
    for path in (DEFAULTS, TASKS):
        text = path.read_text()
        assert "worker.env" not in text
        assert "WORKER_PVE_TOKEN_SECRET" not in text
        assert "worker_vm_" not in text
    defaults = load(DEFAULTS)
    for variable, value in defaults.items():
        if "lookup('ansible.builtin.ini'" in value:
            match = re.search(r"lookup\('ansible\.builtin\.ini', '([A-Z0-9_]+)", value)
            assert match, variable
            assert match.group(1).startswith("OPENBOT_")
    assert (
        defaults["openbot_vm_token_secret"]
        == "{{ lookup('ansible.builtin.env', 'OPENBOT_PVE_TOKEN_SECRET') }}"
    )


def test_ca_file_is_required_before_the_module():
    tasks = load(TASKS)
    assert isinstance(tasks, list) and len(tasks) == 2
    assert tasks[0]["name"] == "Require the Proxmox CA file setting"
    assertion = tasks[0]["ansible.builtin.assert"]
    that = assertion["that"]
    if isinstance(that, str):
        that = [that]
    assert that == ["openbot_vm_ca_file | trim | length > 0"]
    fail_msg = assertion["fail_msg"]
    assert "OPENBOT_PVE_CA_FILE" in fail_msg
    assert "{{" not in fail_msg and "{%" not in fail_msg
    check = jinja2.Environment().compile_expression(that[0])
    for value in ("", "   ", "\t\n"):
        assert check(openbot_vm_ca_file=value) is False
    assert check(openbot_vm_ca_file="/etc/pve-orchenv/openbot-ca.pem") is True


def test_module_task_arguments():
    tasks = load(TASKS)
    assert tasks[1]["name"] == "Run the requested OpenBot VM lifecycle action"
    arguments = tasks[1]["pve_worker_vm"]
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
        "vm_type",
    }
    assert set(arguments) == expected
    assert arguments["vm_type"] == "openbot"
    assert arguments["action"] == "{{ openbot_action }}"
    assert arguments["peer_vmid"] == "{{ openbot_vm_worker_vmid }}"
    assert arguments["peer_name"] == "{{ openbot_vm_worker_name }}"
    assert arguments["vmid"] == "{{ openbot_vm_vmid | int }}"
    assert arguments["image_size"] == "{{ openbot_vm_image_size | int }}"
    assert arguments["confirm"] == "{{ openbot_vm_confirm }}"
    for forbidden in ("cores", "memory", "memory_mib", "disk", "disk_gib", "tag"):
        assert forbidden not in arguments


def test_no_tls_weakening():
    for path in (DEFAULTS, TASKS):
        assert "validate_certs" not in path.read_text()
