"""The worker_host role's real templates and task files exercised offline.

Nothing here runs ansible-playbook or reaches a host. Templates are rendered with
ansible-core's own Templar (the same approach as test_worker_guard.py), task files are
loaded as YAML, and every fixed setting is checked against the rendered text.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleError
from ansible.module_utils.basic import AnsibleModule
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

REPO = Path(__file__).resolve().parents[3]
ANSIBLE = REPO / "ansible"
ROLE = ANSIBLE / "roles" / "worker_host"
TEMPLATES = ROLE / "templates"
TASKS = ROLE / "tasks"
VARS_FILE = ROLE / "vars" / "main.yml"
DEFAULTS_FILE = ROLE / "defaults" / "main.yml"
HANDLERS_FILE = ROLE / "handlers" / "main.yml"
WORKER_PLAYBOOK = ANSIBLE / "worker.yml"
VERIFY_WORKER = ANSIBLE / "tests" / "verify_worker.yml"
DOCS = REPO / "docs" / "worker-vm.md"

SERVE_ARTIFACTS = "/var/lib/orca-worker/orca-serve/orcad-artifacts/"
SERVE_RUNTIME = (
    SERVE_ARTIFACTS + "linux-x64-glibc/0.1.0+ee1de0ca9616/runtimes/node-a7ec1b37/bin/node"
)
SERVE_ENTRY = SERVE_ARTIFACTS + "linux-x64-glibc/0.1.0+ee1de0ca9616/orcad-server.js"

CLOUD_INIT_SUDOERS = (
    "# Created by cloud-init v. 24.4 on Wed, 03 Dec 2026 09:00:00 +0000\n"
    "\n"
    "# User rules for admin\n"
    "admin ALL=(ALL) NOPASSWD:ALL\n"
)
ADMIN_PASSWD = {"admin": ["x", "1000", "1000", "", "/home/admin", "/bin/bash"]}

RUNTIME_TREE_MODE = "go-w,go+rX"

# ansible-core only registers lookups after plugin loading; the ini lookup needs it.
init_plugin_loader([])

META_KEYS = {
    "name", "when", "vars", "block", "rescue", "always", "register", "tags", "become",
    "become_user", "delegate_to", "run_once", "no_log", "changed_when", "failed_when",
    "ignore_errors", "loop", "with_items", "until", "retries", "delay", "environment",
    "notify", "listen", "args", "loop_control", "check_mode", "diff", "connection",
}

class _Missing:
    """Sentinel that removes a fictional default, so it is truly undefined."""


MISSING = _Missing()

FICTIONAL = {
    "ansible_facts": {"selinux": {"status": "enabled", "mode": "enforcing"}},
    "worker_host_coordinator_ipv4": "192.0.2.10",
    "worker_host_dns_ipv4": "192.0.2.53",
    "worker_host_ntp_ipv4": "192.0.2.123",
    "worker_host_site_prefixes": ["203.0.113.0/24", "198.51.100.0/25"],
    "worker_host_admin_key": (
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalAdminKey admin@example.test"
    ),
    "worker_host_courier_key": (
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalCourierKey courier@example.test"
    ),
    "worker_host_node_version": "24.1.0",
    "worker_host_node_url": "https://artifacts.example.test/node-v24.1.0-linux-x64.tar.xz",
    "worker_host_opencode_url": "https://artifacts.example.test/opencode-2.1.4-linux-x64.tar.gz",
    "worker_host_orca_url": "https://artifacts.example.test/orca-1.4.319-linux-x64.tar.gz",
    "worker_host_node_sha256": "1" * 64,
    "worker_host_opencode_sha256": "2" * 64,
    "worker_host_orca_sha256": "3" * 64,
}

FIXED_RANGES = [
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "0.0.0.0/8",
    "192.0.0.0/24",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
]

SSHD_MAIN = [
    "PermitRootLogin no",
    "PasswordAuthentication no",
    "KbdInteractiveAuthentication no",
    "PubkeyAuthentication yes",
    "AuthorizedKeysFile /etc/ssh/authorized_keys/%u",
    "AllowUsers admin courier",
    "AllowAgentForwarding no",
    "AllowTcpForwarding no",
    "X11Forwarding no",
    "PermitTunnel no",
    "GatewayPorts no",
]

SSHD_COURIER = [
    "AllowTcpForwarding local",
    "PermitOpen 127.0.0.1:6792",
    "AllowAgentForwarding no",
    "X11Forwarding no",
    "PermitTTY no",
]

BASE_PACKAGES = {
    "python3",
    "git-core",
    "nftables",
    "chrony",
    "tar",
    "xz",
    "curl",
    "util-linux",
}

ELECTRON_LIBRARIES = {
    "alsa-lib",
    "atk",
    "at-spi2-atk",
    "at-spi2-core",
    "cairo",
    "cups-libs",
    "gtk3",
    "libX11",
    "libxcb",
    "libXcomposite",
    "libXdamage",
    "libXext",
    "libXfixes",
    "libxkbcommon",
    "libXrandr",
    "mesa-libgbm",
    "nspr",
    "nss",
    "nss-util",
    "pango",
}

SELINUX_PACKAGES = {
    "policycoreutils-python-utils",
    "python3-libsemanage",
}

ABSENT_PACKAGES = {
    "docker-ce",
    "docker-ce-cli",
    "containerd.io",
    "moby-engine",
    "podman-docker",
    "dnf-automatic",
}

HARDENING = [
    "NoNewPrivileges=yes",
    "CapabilityBoundingSet=",
    "AmbientCapabilities=",
    "ProtectSystem=strict",
    "ProtectHome=yes",
    "ReadWritePaths=/var/lib/orca-worker",
    "PrivateTmp=yes",
    "PrivateDevices=yes",
    "ProtectKernelTunables=yes",
    "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes",
    "ProtectControlGroups=yes",
    "ProtectClock=yes",
    "ProtectHostname=yes",
    "RestrictSUIDSGID=yes",
    "RestrictRealtime=yes",
    "RestrictNamespaces=yes",
    "LockPersonality=yes",
    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK",
    "SystemCallArchitectures=native",
    "SystemCallFilter=@system-service",
    "SystemCallErrorNumber=EPERM",
    "UMask=0027",
    "MemoryHigh=5G",
    "MemoryMax=6G",
    "TasksMax=1024",
    "CPUQuota=350%",
]


# --- helpers ----------------------------------------------------------------


def load_yaml(path):
    return yaml.safe_load(Path(path).read_text())


def module_of(task):
    modules = set(task) - META_KEYS
    if len(modules) != 1:
        pytest.fail(f"task {task.get('name')!r} must use exactly one module, got {sorted(modules)}")
    module = modules.pop()
    return module, task[module]


def tasks_of(path):
    """Flatten blocks and their rescue/always tasks; yield (module, arguments, task)."""
    yield from _flatten(load_yaml(path) or [])


def _flatten(tasks):
    for task in tasks:
        if "block" in task:
            yield "block", task["block"], task
            yield from _flatten(task["block"])
            yield from _flatten(task.get("rescue") or [])
            yield from _flatten(task.get("always") or [])
        else:
            module, arguments = module_of(task)
            yield module, arguments, task


def role_tasks():
    for path in sorted(TASKS.glob("*.yml")):
        for module, arguments, task in tasks_of(path):
            yield path, module, arguments, task


def templar(variables):
    values = dict(load_yaml(VARS_FILE) or {})
    values.update(FICTIONAL)
    values.update(variables or {})
    values = {key: value for key, value in values.items() if value is not MISSING}
    return Templar(loader=DataLoader(), variables=values)


def render_text(text, variables=None):
    return templar(variables).template(trust_as_template(text))


def render(template_name, variables=None):
    return render_text((TEMPLATES / template_name).read_text(), variables)


def render_unit():
    return render(
        "orca-worker.service.j2",
        {
            "worker_host_serve_runtime": SERVE_RUNTIME,
            "worker_host_serve_entry": SERVE_ENTRY,
        },
    )


def render_value(value, variables=None):
    if isinstance(value, str):
        return render_text(value, variables)
    if isinstance(value, list):
        return [render_value(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: render_value(item, variables) for key, item in value.items()}
    return value


def symbolic_mode_result(symbolic_mode: str, file_type: int, mode: int) -> int:
    return AnsibleModule._symbolic_mode_to_octal(
        os.stat_result((file_type | mode, 0, 0, 0, 0, 0, 0, 0, 0, 0)),
        symbolic_mode,
    )


def holds(conditions, variables):
    conditions = conditions if isinstance(conditions, list) else [conditions]
    for condition in conditions:
        if isinstance(condition, bool):
            if not condition:
                return False
            continue
        try:
            if not templar(variables).evaluate_conditional(trust_as_template(condition)):
                return False
        except AnsibleError:
            return False
    return True


def asserts_of(path):
    return [
        task["ansible.builtin.assert"]
        for task in load_yaml(path) or []
        if "ansible.builtin.assert" in task
    ]


def validate_allows(variables):
    return all(holds(assertion["that"], variables) for assertion in asserts_of(ROLE / "tasks" / "validate.yml"))


def nft_chains(text):
    """Return (rules, policies, definitions) for every nftables chain."""
    chains, policies, definitions, table, current = {}, {}, {}, None, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        table_match = re.match(r"^table (\w+) (\w+) \{", line)
        if table_match:
            table = f"table {table_match.group(1)} {table_match.group(2)}"
            continue
        match = re.match(r"^chain (\w+) \{", line)
        if match:
            current = match.group(1)
            chains[current] = []
            definitions[current] = {"table": table}
            continue
        if current is not None:
            if line == "}":
                current = None
                continue
            definition = re.match(
                r"^type (\w+) hook (\w+) priority (\w+); policy (\w+);$", line
            )
            if definition:
                definitions[current].update(
                    type=definition.group(1),
                    hook=definition.group(2),
                    priority=definition.group(3),
                    policy=definition.group(4),
                )
                policies[current] = definition.group(4)
                continue
            chains[current].append(line)
    return chains, policies, definitions


def nft_problems(text):
    """Return the chains whose complete definition differs from the fixed one."""
    _, _, definitions = nft_chains(text)
    problems = []
    for chain in ("input", "forward", "output"):
        expected = {
            "table": "table inet worker_host",
            "type": "filter",
            "hook": chain,
            "priority": "filter",
            "policy": "drop",
        }
        if definitions.get(chain) != expected:
            problems.append(chain)
    return problems


def blocked_elements(text):
    block = re.search(r"set blocked_ipv4 \{(.*?)\n\s*\}", text, re.S)
    elements = re.search(r"elements = \{(.*?)\}", block.group(1), re.S)
    return [item.strip() for item in elements.group(1).split(",") if item.strip()]


def unit_sections(text):
    sections, current = {}, None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections[current] = []
        elif current and "=" in line:
            key, value = line.split("=", 1)
            sections[current].append((key, value))
    return sections


def unit_values(sections, section, key):
    return [value for name, value in sections.get(section, []) if name == key]


def task_named(name):
    for path, module, arguments, task in role_tasks():
        if task.get("name") == name:
            return path, module, arguments, task
    pytest.fail(f"no task named {name!r}")


def tasks_with_module(module_name):
    return [(path, arguments, task) for path, module, arguments, task in role_tasks() if module == module_name]


def service_task(name):
    """Return (module, arguments, task) for a named task in service.yml."""
    for module, arguments, task in tasks_of(TASKS / "service.yml"):
        if task.get("name") == name:
            return module, arguments, task
    pytest.fail(f"no service task named {name!r}")


def docs_section():
    text = DOCS.read_text()
    marker = "## Worker host configuration"
    assert marker in text
    return text[text.index(marker):]


# --- defaults and input validation -----------------------------------------


def test_defaults_read_operator_values_from_worker_env():
    defaults = load_yaml(DEFAULTS_FILE)
    assert defaults["worker_host_env_file"] == "{{ playbook_dir }}/../config/worker.env"
    mapping = {
        "worker_host_coordinator_ipv4": "WORKER_COORDINATOR_IPV4",
        "worker_host_dns_ipv4": "WORKER_NAMESERVER",
        "worker_host_ntp_ipv4": "WORKER_NTP_IPV4",
        "worker_host_site_prefixes": "WORKER_SITE_PREFIXES",
        "worker_host_admin_key": "WORKER_SSH_KEY",
        "worker_host_courier_key": "WORKER_COURIER_KEY",
        "worker_host_node_version": "WORKER_NODE_VERSION",
        "worker_host_node_url": "WORKER_NODE_URL",
        "worker_host_node_sha256": "WORKER_NODE_SHA256",
        "worker_host_opencode_url": "WORKER_OPENCODE_URL",
        "worker_host_opencode_sha256": "WORKER_OPENCODE_SHA256",
        "worker_host_orca_url": "WORKER_ORCA_URL",
        "worker_host_orca_sha256": "WORKER_ORCA_SHA256",
    }
    for variable, env_key in mapping.items():
        value = defaults[variable]
        assert "lookup('ansible.builtin.ini'" in value
        assert env_key in value
        assert "worker_host_env_file" in value
    assert "split(',')" in defaults["worker_host_site_prefixes"]
    assert "reject('equalto', '')" in defaults["worker_host_site_prefixes"]


def test_defaults_parse_site_prefixes(tmp_path):
    env_file = tmp_path / "worker.env"
    env_file.write_text("WORKER_SITE_PREFIXES= 203.0.113.0/24, 198.51.100.0/25 ,\n")
    defaults = load_yaml(DEFAULTS_FILE)
    variables = dict(load_yaml(VARS_FILE) or {})
    variables["worker_host_env_file"] = str(env_file)
    rendered = Templar(loader=DataLoader(), variables=variables).template(
        trust_as_template(defaults["worker_host_site_prefixes"])
    )
    assert rendered == ["203.0.113.0/24", "198.51.100.0/25"]


def test_validate_accepts_fictional_values():
    assert validate_allows(FICTIONAL) is True


def test_selinux_guard_runs_before_any_change():
    tasks = list(tasks_of(TASKS / "validate.yml"))
    first = tasks[0]
    assert first[0] == "ansible.builtin.assert"
    assert first[2]["name"] == "Require enforcing SELinux"
    conditions = first[1]["that"]
    assert "ansible_facts.selinux.status == 'enabled'" in conditions
    assert "ansible_facts.selinux.mode == 'enforcing'" in conditions


@pytest.mark.parametrize("status,mode,allowed", [
    ("enabled", "enforcing", True),
    ("enabled", "permissive", False),
    ("disabled", "enforcing", False),
    ("enabled", None, False),
    (None, None, False),
])
def test_selinux_must_be_enabled_and_enforcing(status, mode, allowed):
    variables = dict(FICTIONAL)
    if status is None and mode is None:
        variables["ansible_facts"] = MISSING
    else:
        selinux = {}
        if status is not None:
            selinux["status"] = status
        if mode is not None:
            selinux["mode"] = mode
        variables["ansible_facts"] = {"selinux": selinux}
    assert validate_allows(variables) is allowed


@pytest.mark.parametrize("variable", [
    "worker_host_coordinator_ipv4",
    "worker_host_dns_ipv4",
    "worker_host_ntp_ipv4",
])
@pytest.mark.parametrize("value", [
    None,
    "",
    " ",
    "0.0.0.0",
    "0.0.0.0/0",
    "192.0.2.0/24",
    "192.0.2.10 ",
    "192.0.2.10,198.51.100.1",
    "any",
    "256.1.1.1",
    "127.0.0.1",
])
def test_missing_or_bad_network_value_is_refused(variable, value):
    variables = dict(FICTIONAL)
    variables[variable] = MISSING if value is None else value
    assert validate_allows(variables) is False


@pytest.mark.parametrize("value", ["10.0.0.0", "10.0.0.0/33", "x", "198.51.100.0/24 "])
def test_bad_site_prefix_is_refused(value):
    variables = dict(FICTIONAL)
    variables["worker_host_site_prefixes"] = [value]
    assert validate_allows(variables) is False


@pytest.mark.parametrize("value", [
    'command="x" ssh-ed25519 AAAA',
    "ssh-ed25519 AAAA\nssh-ed25519 BBBB",
    "",
    "ssh-rsa AAAA",
])
def test_bad_key_is_refused(value):
    variables = dict(FICTIONAL)
    variables["worker_host_admin_key"] = value
    assert validate_allows(variables) is False


@pytest.mark.parametrize("variable,value", [
    ("worker_host_node_url", "http://artifacts.example.test/node-v24.1.0-linux-x64.tar.xz"),
    ("worker_host_node_url", "https://artifacts.example.test/node-linux-x64.tar.xz"),
    ("worker_host_node_sha256", "A" * 64),
    ("worker_host_node_sha256", "1" * 63),
    ("worker_host_node_version", "22.1.0"),
])
def test_bad_artifact_is_refused(variable, value):
    variables = dict(FICTIONAL)
    variables[variable] = value
    assert validate_allows(variables) is False


# --- firewall ---------------------------------------------------------------


def test_input_rules_in_order():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["input"] == [
        'iif "lo" accept',
        "meta nfproto ipv6 drop",
        "ct state established,related accept",
        "ip saddr 192.0.2.10 tcp dport 22 ct state new accept",
    ]


def test_output_rules_in_order():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["output"] == [
        'oif "lo" accept',
        "meta nfproto ipv6 drop",
        "ct state established,related accept",
        "ip daddr 192.0.2.53 udp dport 53 accept",
        "ip daddr 192.0.2.53 tcp dport 53 accept",
        "ip daddr 192.0.2.123 udp dport 123 accept",
        "ip daddr @blocked_ipv4 drop",
        "tcp dport { 80, 443 } accept",
    ]


def test_forward_drops_everything():
    chains, policies, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["forward"] == []
    assert policies["forward"] == "drop"


@pytest.mark.parametrize("chain", ["input", "forward", "output"])
def test_every_chain_policy_is_drop(chain):
    _, policies, _ = nft_chains(render("nftables.conf.j2"))
    assert policies[chain] == "drop"


def test_every_chain_definition_matches():
    assert nft_problems(render("nftables.conf.j2")) == []


@pytest.mark.parametrize("old,new", [
    (
        "type filter hook output priority filter; policy drop;",
        "type filter hook input priority filter; policy drop;",
    ),
    (
        "type filter hook output priority filter; policy drop;",
        "type filter hook output priority filter; policy accept;",
    ),
])
def test_altered_nft_chain_is_rejected(old, new):
    text = render("nftables.conf.j2")
    assert old in text
    altered = text.replace(old, new, 1)
    assert nft_problems(altered)


@pytest.mark.parametrize("range_", FIXED_RANGES)
def test_each_blocked_range_is_dropped(range_):
    text = render("nftables.conf.j2")
    chains, _, _ = nft_chains(text)
    assert range_ in blocked_elements(text)
    assert chains["output"].index("ip daddr @blocked_ipv4 drop") < chains["output"].index(
        "tcp dport { 80, 443 } accept"
    )


def test_site_prefixes_are_blocked():
    text = render("nftables.conf.j2")
    elements = blocked_elements(text)
    assert elements[-2:] == ["203.0.113.0/24", "198.51.100.0/25"]
    assert elements[: len(FIXED_RANGES)] == FIXED_RANGES


def test_no_site_prefixes_keeps_fixed_ranges():
    text = render("nftables.conf.j2", {"worker_host_site_prefixes": []})
    assert blocked_elements(text) == FIXED_RANGES


def test_ipv6_is_dropped_after_loopback():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["input"][:2] == ['iif "lo" accept', "meta nfproto ipv6 drop"]
    assert chains["output"][:2] == ['oif "lo" accept', "meta nfproto ipv6 drop"]


def test_ipv6_sysctl_disabled():
    text = render("sysctl-worker-host.conf.j2")
    assert "net.ipv6.conf.all.disable_ipv6 = 1" in text
    assert "net.ipv6.conf.default.disable_ipv6 = 1" in text


def test_ssh_only_from_coordinator():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    ssh_rules = [rule for rule in chains["input"] if "tcp dport 22" in rule]
    assert ssh_rules == ["ip saddr 192.0.2.10 tcp dport 22 ct state new accept"]
    allowed = [rule for rule in chains["input"] if rule.endswith("accept")]
    assert allowed[0] == 'iif "lo" accept'
    for rule in allowed[1:]:
        assert "ct state established,related" in rule or "ip saddr 192.0.2.10" in rule


def test_dns_and_ntp_only_to_named_servers():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    output = chains["output"]
    assert [rule for rule in output if "dport 53" in rule] == [
        "ip daddr 192.0.2.53 udp dport 53 accept",
        "ip daddr 192.0.2.53 tcp dport 53 accept",
    ]
    assert [rule for rule in output if "dport 123" in rule] == [
        "ip daddr 192.0.2.123 udp dport 123 accept",
    ]


def test_web_allowed_only_after_blocked_ranges():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    output = chains["output"]
    web = [index for index, rule in enumerate(output) if "dport { 80, 443 }" in rule]
    assert web == [len(output) - 1]
    assert output.index("ip daddr @blocked_ipv4 drop") < web[0]


@pytest.mark.parametrize("variable", [
    "worker_host_coordinator_ipv4",
    "worker_host_dns_ipv4",
    "worker_host_ntp_ipv4",
])
@pytest.mark.parametrize("value", [
    None,
    "",
    " ",
    "0.0.0.0",
    "0.0.0.0/0",
    "192.0.2.0/24",
    "192.0.2.10 ",
    "192.0.2.10,198.51.100.1",
    "any",
    "256.1.1.1",
    "127.0.0.1",
])
def test_missing_or_bad_value_never_renders(variable, value):
    variables = dict(FICTIONAL)
    variables[variable] = MISSING if value is None else value
    with pytest.raises(AnsibleError):
        render("nftables.conf.j2", variables)


@pytest.mark.parametrize("value", ["10.0.0.0", "10.0.0.0/33", "x"])
def test_bad_site_prefix_never_renders(value):
    with pytest.raises(AnsibleError):
        render("nftables.conf.j2", {"worker_host_site_prefixes": [value]})


def test_firewalld_off_and_ruleset_validated():
    firewall = list(tasks_of(TASKS / "firewall.yml"))
    nft = next(arguments for module, arguments, _ in firewall if module == "ansible.builtin.template"
               and arguments["dest"] == "/etc/sysconfig/nftables.conf")
    assert nft["validate"] == "/usr/sbin/nft -c -f %s"
    assert nft["owner"] == "root" and nft["group"] == "root" and nft["mode"] == "0600"
    firewalld = [(index, arguments, task) for index, (module, arguments, task) in enumerate(firewall)
                 if module == "ansible.builtin.systemd_service" and arguments["name"] == "firewalld"]
    assert len(firewalld) == 2
    _, mask_arguments, mask_task = next(
        (index, arguments, task) for index, arguments, task in firewalld if "masked" in arguments
    )
    assert mask_arguments == {"name": "firewalld", "masked": True}
    assert "when" not in mask_task
    stop_index, stop_arguments, stop_task = next(
        (index, arguments, task) for index, arguments, task in firewalld if "masked" not in arguments
    )
    assert stop_arguments == {"name": "firewalld", "state": "stopped"}
    facts = [index for index, (module, _, _) in enumerate(firewall)
             if module == "ansible.builtin.service_facts"]
    assert len(facts) == 1
    assert facts[0] < stop_index
    when = stop_task["when"]
    assert holds(when, {"ansible_facts": {"services": {}}}) is False
    assert holds(when, {"ansible_facts": {"services": {
        "firewalld.service": {
            "name": "firewalld.service", "state": "running", "status": "enabled",
            "source": "systemd",
        }
    }}}) is True
    sysctl = next(task for module, arguments, task in firewall if module == "ansible.builtin.template"
                  and arguments["dest"] == "/etc/sysctl.d/90-worker-host.conf")
    assert sysctl["notify"] == "Apply sysctl"
    assert firewall[-1][0] == "ansible.builtin.meta"
    assert firewall[-1][1] == "flush_handlers"


# --- accounts and SSH -------------------------------------------------------


def test_worker_account_has_no_login_or_privilege():
    _, module, arguments, task = task_named("Create the worker account")
    assert module == "ansible.builtin.user"
    assert arguments["group"] == "worker"
    assert arguments["groups"] == ""
    assert arguments["append"] is False
    assert arguments["system"] is True
    assert arguments["shell"] == "/sbin/nologin"
    assert arguments["home"] == "/var/lib/orca-worker"
    assert arguments["create_home"] is False
    assert arguments["password_lock"] is True


def test_courier_account_rights():
    _, module, arguments, task = task_named("Create the courier account")
    assert module == "ansible.builtin.user"
    assert arguments["groups"] == "worker"
    assert arguments["append"] is False
    assert arguments["shell"] == "/bin/bash"
    assert arguments["home"] == "/home/courier"
    assert arguments["create_home"] is True
    assert arguments["password_lock"] is True
    assert "system" not in arguments


def test_admin_is_checked_not_created():
    getent = [(arguments, task) for _, module, arguments, task in role_tasks()
              if module == "ansible.builtin.getent"]
    assert any(arguments.get("key") == "admin" and arguments.get("database") == "passwd"
               for arguments, _ in getent)
    assert not any(arguments.get("database") == "group" for arguments, _ in getent)
    assert "wheel" not in (TASKS / "accounts.yml").read_text().lower()
    slurps = [(path, arguments, task) for path, module, arguments, task in role_tasks()
              if module == "ansible.builtin.slurp"]
    assert len(slurps) == 1
    accounts = [(path, arguments, task) for path, arguments, task in slurps
                if path == TASKS / "accounts.yml"]
    assert len(accounts) == 1
    path, arguments, task = accounts[0]
    assert arguments == {"src": "/etc/sudoers.d/90-cloud-init-users"}
    assert task.get("register") == "worker_host_admin_sudo_rule"
    assert task.get("failed_when") is False
    tasks = list(tasks_of(TASKS / "accounts.yml"))
    slurp_index = next(index for index, (module, _, _) in enumerate(tasks)
                       if module == "ansible.builtin.slurp")
    assert_index = next(index for index, (module, _, _) in enumerate(tasks)
                        if module == "ansible.builtin.assert")
    assert slurp_index < assert_index
    assert not any(module == "ansible.builtin.user" and arguments.get("name") == "admin"
                   for _, module, arguments, _ in role_tasks())
    # The assert's fail_msg names the path, but it cannot write; only the slurp may act on it.
    sudoers = [(path, arguments, task) for path, module, arguments, task in role_tasks()
               if "/etc/sudoers" in str(arguments) and module != "ansible.builtin.assert"]
    assert sudoers == [slurps[0]]


def admin_sudo_assertion():
    for assertion in asserts_of(TASKS / "accounts.yml"):
        if "cloud-init's sudo rule for admin" in str(assertion.get("fail_msg", "")):
            return assertion
    pytest.fail("no admin sudo rule assertion in accounts.yml")


def test_admin_sudo_assertion_message():
    fail_msg = admin_sudo_assertion()["fail_msg"]
    assert "cloud-init's sudo rule for admin" in fail_msg
    assert "/etc/sudoers.d/90-cloud-init-users" in fail_msg
    assert "wheel" not in fail_msg


@pytest.mark.parametrize(
    ("content", "admin_present", "expected"),
    [
        pytest.param(CLOUD_INIT_SUDOERS, True, True, id="cloud-init-file"),
        pytest.param("admin ALL=(ALL) NOPASSWD:ALL\n", True, True, id="single-line"),
        pytest.param(CLOUD_INIT_SUDOERS, False, False, id="admin-missing"),
        pytest.param("", True, False, id="empty-file"),
        pytest.param(None, True, False, id="file-missing"),
        pytest.param("# User rules for ops\nops ALL=(ALL) NOPASSWD:ALL\n",
                     True, False, id="other-user"),
        pytest.param("# User rules for administrator\nadministrator ALL=(ALL) NOPASSWD:ALL\n",
                     True, False, id="administrator-user"),
        pytest.param("# User rules for admin\n# admin ALL=(ALL) NOPASSWD:ALL\n",
                     True, False, id="commented-out"),
        pytest.param("# User rules for admin\nadmin ALL=(ALL) ALL\n",
                     True, False, id="password-required"),
    ],
)
def test_admin_sudo_rule_is_exact(content, admin_present, expected):
    variables = {
        "ansible_facts": {"getent_passwd": ADMIN_PASSWD if admin_present else {}},
        "worker_host_admin_sudo_rule": (
            {
                "content": base64.b64encode(content.encode()).decode(),
                "encoding": "base64",
                "source": "/etc/sudoers.d/90-cloud-init-users",
            }
            if content is not None
            else {"failed": True, "msg": "file not found"}
        ),
    }
    assert holds(admin_sudo_assertion()["that"], variables) is expected


def test_no_sudo_or_docker_for_worker_or_courier():
    for _, module, arguments, _ in role_tasks():
        if not isinstance(arguments, dict):
            continue
        if module in ("ansible.builtin.user", "ansible.builtin.group"):
            name = arguments.get("name")
            groups = arguments.get("groups") or ""
            if isinstance(groups, list):
                groups = ",".join(groups)
            groups = {group.strip() for group in str(groups).split(",") if group.strip()}
            if module == "ansible.builtin.group":
                groups.add(name)
            assert not groups & {"wheel", "docker", "sudo"}
        if module == "ansible.builtin.user":
            assert not groups & {"docker", "sudo"}
        for key in ("path", "dest"):
            assert not str(arguments.get(key, "")).startswith("/etc/sudoers")
    assert "wheel" not in " ".join(
        str(arguments) for _, module, arguments, _ in role_tasks() if module == "ansible.builtin.user"
    )


def test_authorized_keys_are_root_owned():
    templates = {
        arguments["dest"]: arguments
        for _, module, arguments, _ in role_tasks()
        if module == "ansible.builtin.template" and "authorized_keys" in arguments.get("dest", "")
    }
    assert set(templates) == {
        "/etc/ssh/authorized_keys/admin",
        "/etc/ssh/authorized_keys/courier",
    }
    for arguments in templates.values():
        assert arguments["owner"] == "root"
        assert arguments["group"] == "root"
        assert arguments["mode"] == "0644"
    directory = next(arguments for _, module, arguments, _ in role_tasks()
                     if module == "ansible.builtin.file"
                     and arguments.get("path") == "/etc/ssh/authorized_keys")
    assert directory["owner"] == "root" and directory["group"] == "root"
    assert directory["mode"] == "0755" and directory["state"] == "directory"


def test_courier_key_options():
    text = render("authorized-keys-courier.j2")
    prefix = 'restrict,port-forwarding,permitopen="127.0.0.1:6792" '
    assert text.startswith(prefix)
    assert text[len(prefix):].strip() == FICTIONAL["worker_host_courier_key"]


def test_sshd_settings():
    text = render("sshd-worker-host.conf.j2")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    courier = lines.index("Match User courier")
    assert lines[:courier] == SSHD_MAIN
    assert lines[courier + 1:courier + 1 + len(SSHD_COURIER)] == SSHD_COURIER
    assert lines[courier + 1 + len(SSHD_COURIER):] == ["Match all"]
    assert lines[-1] == "Match all"


def test_sshd_checked_before_reload():
    tasks = list(tasks_of(TASKS / "ssh.yml"))
    sshd_index = next(index for index, (module, arguments, _) in enumerate(tasks)
                      if module == "ansible.builtin.template"
                      and arguments["dest"] == "/etc/ssh/sshd_config.d/10-worker-host.conf")
    check_index = next(index for index, (module, arguments, _) in enumerate(tasks)
                       if module == "ansible.builtin.command" and "/usr/sbin/sshd -t" in str(arguments))
    assert sshd_index < check_index
    sshd = tasks[sshd_index][1]
    assert sshd["owner"] == "root" and sshd["group"] == "root" and sshd["mode"] == "0600"
    assert tasks[sshd_index][2]["notify"] == "Reload sshd"
    assert tasks[check_index][2]["changed_when"] is False
    keys = [index for index, (module, arguments, _) in enumerate(tasks)
            if module == "ansible.builtin.template" and "authorized_keys" in arguments.get("dest", "")]
    assert keys and max(keys) < sshd_index


# --- packages, host files and runtimes --------------------------------------


def test_docker_and_unattended_upgrades_absent():
    dnf = [(arguments, task) for _, module, arguments, task in role_tasks()
           if module == "ansible.builtin.dnf"]
    absent = [arguments for arguments, _ in dnf if arguments.get("state") == "absent"]
    assert absent
    packages = {name for arguments in absent for name in arguments["name"]}
    assert {"docker-ce", "docker-ce-cli", "containerd.io", "moby-engine", "podman-docker",
            "dnf-automatic"} <= packages
    present = {name for arguments, _ in dnf if arguments.get("state") == "present"
               for name in arguments["name"]}
    assert {"python3", "git-core", "nftables", "chrony", "tar", "xz", "curl", "util-linux"} <= present


def test_worker_host_package_sets_are_exact():
    dnf = [(arguments, task) for _, module, arguments, task in role_tasks()
           if module == "ansible.builtin.dnf"]
    present = {name for arguments, _ in dnf if arguments.get("state") == "present"
               for name in arguments["name"]}
    absent = {name for arguments, _ in dnf if arguments.get("state") == "absent"
              for name in arguments["name"]}
    assert present == BASE_PACKAGES | ELECTRON_LIBRARIES | SELINUX_PACKAGES
    assert absent == ABSENT_PACKAGES
    for arguments, task in dnf:
        assert arguments.get("state") in ("present", "absent"), task.get("name")


def test_electron_libraries_have_their_own_task():
    path, module, arguments, task = task_named(
        "Install the shared libraries Electron's orca-ide links"
    )
    assert path == TASKS / "packages.yml"
    assert module == "ansible.builtin.dnf"
    assert arguments["state"] == "present"
    assert set(arguments["name"]) == ELECTRON_LIBRARIES
    assert len(arguments["name"]) == 20


def test_selinux_tools_have_their_own_task():
    path, module, arguments, task = task_named("Install the SELinux file context tools")
    assert path == TASKS / "packages.yml"
    assert module == "ansible.builtin.dnf"
    assert arguments == {
        "name": ["policycoreutils-python-utils", "python3-libsemanage"],
        "state": "present",
    }
    imports = [
        task["ansible.builtin.import_tasks"]
        for task in load_yaml(TASKS / "main.yml") or []
        if "ansible.builtin.import_tasks" in task
    ]
    assert imports.index("packages.yml") < imports.index("service.yml")


EXPECTED_PATHS = {
    "/etc/sysctl.d/90-worker-host.conf": ("root", "root", "0644"),
    "/etc/sysconfig/nftables.conf": ("root", "root", "0600"),
    "/etc/ssh/authorized_keys": ("root", "root", "0755"),
    "/etc/ssh/authorized_keys/admin": ("root", "root", "0644"),
    "/etc/ssh/authorized_keys/courier": ("root", "root", "0644"),
    "/etc/ssh/sshd_config.d/10-worker-host.conf": ("root", "root", "0600"),
    "/home/courier/.gitconfig": ("root", "root", "0644"),
    "/var/lib/orca-worker": ("worker", "worker", "0750"),
    "/var/lib/orca-worker/repos": ("worker", "worker", "0750"),
    "/var/lib/orca-worker/worktrees": ("worker", "worker", "0750"),
    "/var/lib/orca-worker/orca-serve": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/config": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/config/git": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/config/git/config": ("root", "root", "0644"),
    "/var/lib/orca-worker/config/opencode": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/config/opencode/opencode.json": ("root", "root", "0644"),
    "/var/lib/orca-worker/data": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/cache": ("worker", "worker", "0700"),
    "/var/lib/orca-worker/state": ("worker", "worker", "0700"),
    "/srv": ("root", "root", "0755"),
    "/srv/orca-context": ("courier", "worker", "0750"),
    "/etc/systemd/journald.conf.d": ("root", "root", "0755"),
    "/etc/systemd/journald.conf.d/10-worker-host.conf": ("root", "root", "0644"),
    "/etc/chrony.conf": ("root", "root", "0644"),
    "/opt/orca-worker": ("root", "root", "0755"),
    "/opt/orca-worker/bin": ("root", "root", "0755"),
    "/opt/orca-worker/downloads": ("root", "root", "0755"),
    "/opt/orca-worker/downloads/node-v24.1.0-linux-x64.tar.xz": ("root", "root", "0644"),
    "/opt/orca-worker/downloads/opencode-2.1.4-linux-x64.tar.gz": ("root", "root", "0644"),
    "/opt/orca-worker/downloads/orca-1.4.319-linux-x64.tar.gz": ("root", "root", "0644"),
    "/opt/orca-worker/node-v24.1.0": ("root", "root", "0755"),
    "/opt/orca-worker/opencode-2.1.4": ("root", "root", "0755"),
    "/opt/orca-worker/orca-1.4.319": ("root", "root", "0755"),
    "/opt/orca-worker/bin/node": ("root", "root", None),
    "/opt/orca-worker/bin/npm": ("root", "root", None),
    "/opt/orca-worker/bin/npx": ("root", "root", None),
    "/opt/orca-worker/bin/opencode": ("root", "root", None),
    "/opt/orca-worker/bin/opencode2": ("root", "root", None),
    "/etc/systemd/system/orca-worker.service": ("root", "root", "0644"),
}


def path_arguments():
    """Yield (rendered path, arguments) for every file or template task, expanding loops."""
    for _, module, arguments, task in role_tasks():
        if module not in ("ansible.builtin.template", "ansible.builtin.file", "ansible.builtin.get_url"):
            continue
        if not isinstance(arguments, dict):
            continue
        path = arguments.get("dest", arguments.get("path"))
        if not path or "owner" not in arguments or arguments.get("recurse"):
            continue
        if "{{ item }}" in path and task.get("loop"):
            for item in task["loop"]:
                variables = dict(FICTIONAL)
                variables["item"] = item
                yield render_value(path, variables), arguments
        else:
            yield render_value(path, FICTIONAL), arguments


def test_managed_paths_owners_and_modes():
    paths = {}
    for path, arguments in path_arguments():
        paths[path] = (
            arguments["owner"],
            arguments["group"],
            render_value(arguments.get("mode"), FICTIONAL),
        )
    assert paths == EXPECTED_PATHS


def test_downloads_are_pinned_and_checksummed():
    downloads = [(arguments, task) for _, module, arguments, task in role_tasks()
                 if module == "ansible.builtin.get_url"]
    assert len(downloads) == 3
    for arguments, _ in downloads:
        assert arguments["url"].startswith("{{ worker_host_") and arguments["url"].endswith("_url }}")
        assert arguments["checksum"].startswith("sha256:{{ worker_host_")
        assert arguments["checksum"].endswith("_sha256 }}")
        assert arguments["dest"].startswith("/opt/orca-worker/downloads/")
        assert arguments["owner"] == "root" and arguments["group"] == "root"
        assert arguments["mode"] == "0644"
        assert not arguments.get("validate_certs") is False


def test_unarchive_only_from_verified_downloads():
    downloads = {
        render_value(arguments["dest"], FICTIONAL)
        for _, module, arguments, _ in role_tasks()
        if module == "ansible.builtin.get_url"
    }
    archives = [(arguments, task) for _, module, arguments, task in role_tasks()
                if module == "ansible.builtin.unarchive"]
    assert len(archives) == 3
    for arguments, _ in archives:
        assert arguments["remote_src"] is True
        assert render_value(arguments["src"], FICTIONAL) in downloads
        assert arguments["dest"].startswith("/opt/orca-worker/")
        assert arguments["owner"] == "root" and arguments["group"] == "root"


def test_runtimes_are_root_owned():
    for path, arguments in path_arguments():
        if path.startswith("/opt/orca-worker"):
            assert arguments["owner"] == "root" and arguments["group"] == "root"


def test_link_tasks_never_set_a_mode():
    links = [
        (path, arguments, task)
        for path, module, arguments, task in role_tasks()
        if module == "ansible.builtin.file"
        and isinstance(arguments, dict)
        and arguments.get("state") == "link"
    ]
    assert len(links) == 5
    for path, arguments, task in links:
        assert "mode" not in arguments, (path, task.get("name"))
        assert arguments.get("follow") is False, (path, task.get("name"))


def test_opencode2_links_the_pinned_opencode_binary():
    opencode = [
        (path, arguments, task)
        for path, module, arguments, task in role_tasks()
        if module == "ansible.builtin.file"
        and isinstance(arguments, dict)
        and arguments.get("dest") == "/opt/orca-worker/bin/opencode"
    ]
    assert len(opencode) == 1
    links = [
        (path, arguments, task)
        for path, module, arguments, task in role_tasks()
        if module == "ansible.builtin.file"
        and isinstance(arguments, dict)
        and arguments.get("dest") == "/opt/orca-worker/bin/opencode2"
    ]
    assert len(links) == 1
    _, arguments, _ = links[0]
    assert arguments["state"] == "link"
    assert arguments["src"] == opencode[0][1]["src"]
    assert arguments["force"] is True
    assert arguments["follow"] is False
    assert arguments["owner"] == "root" and arguments["group"] == "root"
    assert "mode" not in arguments
    tasks = list(role_tasks())
    restrict = next(
        index for index, (_, _, _, task) in enumerate(tasks)
        if task.get("name") == "Restrict the OpenCode runtime tree to the owner"
    )
    link = next(
        index for index, (_, _, _, task) in enumerate(tasks)
        if task.get("name") == "Link opencode2 to the pinned OpenCode"
    )
    assert link > restrict


def test_opencode_config_pins_the_model():
    rendered = render("worker-opencode.json.j2")
    assert json.loads(rendered) == {
        "$schema": "https://opencode.ai/config.json",
        "model": "opencode-go/deepseek-v4.1-flash",
    }
    lowered = rendered.lower()
    for word in ("key", "token", "secret", "password"):
        assert word not in lowered, word


def test_opencode_model_pin_is_opencode_go():
    assert load_yaml(VARS_FILE)["worker_host_opencode_model"] == "opencode-go/deepseek-v4.1-flash"
    for path in (VARS_FILE, VERIFY_WORKER, DOCS):
        assert "openrouter" not in path.read_text().lower(), path


def test_worker_git_identity():
    text = render("worker-gitconfig.j2")
    lines = [
        line for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    headers = [line.strip() for line in lines if line.strip().startswith("[")]
    assert headers == ["[user]"]
    body = "\n".join(lines)
    name = re.search(r"(?m)^\s*name\s*=\s*(.+?)\s*$", body)
    email = re.search(r"(?m)^\s*email\s*=\s*(.+?)\s*$", body)
    assert name is not None and name.group(1) == "contract-master DeepSeek worker"
    assert email is not None and email.group(1) == "d3-worker@d3hl.invalid"
    # Check the configuration body, not the explanatory comment: no credential helper.
    lowered = body.lower()
    assert "credential" not in lowered
    assert "helper" not in lowered


def test_runtime_config_tasks_are_declarative():
    tasks = list(role_tasks())
    private_directories = next(
        index for index, (_, _, _, task) in enumerate(tasks)
        if task.get("name") == "Create the private worker directories"
    )
    expected = {
        "/var/lib/orca-worker/config/opencode/opencode.json": "worker-opencode.json.j2",
        "/var/lib/orca-worker/config/git/config": "worker-gitconfig.j2",
    }
    for dest, src in expected.items():
        matches = [
            (path, module, arguments, task)
            for path, module, arguments, task in tasks
            if module in (
                "ansible.builtin.template",
                "ansible.builtin.file",
                "ansible.builtin.get_url",
            )
            and isinstance(arguments, dict)
            and arguments.get("dest", arguments.get("path")) == dest
        ]
        assert len(matches) == 1, dest
        path, module, arguments, task = matches[0]
        assert module == "ansible.builtin.template", dest
        assert arguments["src"] == src, dest
        assert arguments["owner"] == "root" and arguments["group"] == "root"
        assert arguments["mode"] == "0644", dest
        assert "force" not in arguments, dest
        assert "notify" not in task, dest
        assert tasks.index((path, module, arguments, task)) > private_directories, dest
    for _, module, arguments, task in tasks:
        if module not in ("ansible.builtin.command", "ansible.builtin.shell"):
            continue
        text = f"{task.get('name')} {arguments}"
        for needle in ("opencode.json", "opencode2", "user.email"):
            assert needle not in text, (task.get("name"), needle)


def test_runtime_trees_are_readable_and_root_writable():
    tasks = list(role_tasks())
    paths = [
        "/opt/orca-worker/node-v{{ worker_host_node_version }}",
        "/opt/orca-worker/opencode-{{ worker_host_opencode_version }}",
        "/opt/orca-worker/orca-{{ worker_host_orca_version }}",
    ]
    for template_path in paths:
        path = render_text(template_path, FICTIONAL)
        unarchive_index = next(
            index for index, (_, module, arguments, _) in enumerate(tasks)
            if module == "ansible.builtin.unarchive"
            and render_value(arguments["dest"], FICTIONAL) == path
        )
        matches = [
            (index, arguments)
            for index, (_, module, arguments, _) in enumerate(tasks)
            if module == "ansible.builtin.file"
            and isinstance(arguments, dict)
            and arguments.get("recurse") is True
            and render_value(arguments.get("path"), FICTIONAL) == path
        ]
        assert len(matches) == 1, path
        index, arguments = matches[0]
        assert index > unarchive_index, path
        assert arguments["owner"] == "root" and arguments["group"] == "root"
        assert render_value(arguments["mode"], FICTIONAL) == RUNTIME_TREE_MODE


@pytest.mark.parametrize(
    ("file_type", "before", "after"),
    [
        pytest.param(stat.S_IFDIR, 0o700, 0o755, id="private-dir"),
        pytest.param(stat.S_IFREG, 0o600, 0o644, id="private-file"),
        pytest.param(stat.S_IFREG, 0o700, 0o755, id="private-executable"),
        pytest.param(stat.S_IFREG, 0o4755, 0o4755, id="setuid-file"),
        pytest.param(stat.S_IFDIR, 0o777, 0o755, id="world-writable-dir"),
    ],
)
def test_runtime_tree_mode_effect(file_type, before, after):
    tasks = list(role_tasks())
    paths = [
        "/opt/orca-worker/node-v{{ worker_host_node_version }}",
        "/opt/orca-worker/opencode-{{ worker_host_opencode_version }}",
        "/opt/orca-worker/orca-{{ worker_host_orca_version }}",
    ]
    for template_path in paths:
        path = render_text(template_path, FICTIONAL)
        matches = [
            arguments
            for _, module, arguments, _ in tasks
            if module == "ansible.builtin.file"
            and isinstance(arguments, dict)
            and arguments.get("recurse") is True
            and render_value(arguments.get("path"), FICTIONAL) == path
        ]
        assert len(matches) == 1, path
        arguments = matches[0]
        assert symbolic_mode_result(
            render_value(arguments["mode"], FICTIONAL), file_type, before
        ) == after, path


def _mode_values(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "mode":
                yield item
            else:
                yield from _mode_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _mode_values(item)


def test_no_managed_mode_is_group_or_other_writable():
    for path, _, arguments, task in role_tasks():
        for mode in _mode_values(arguments):
            if isinstance(mode, int):
                assert mode & 0o022 == 0, (path, task.get("name"), mode)
            elif re.fullmatch(r"0?[0-7]{3}", str(mode)):
                assert int(str(mode), 8) & 0o022 == 0, (path, task.get("name"), mode)
            else:
                assert mode == RUNTIME_TREE_MODE, (path, task.get("name"), mode)
                assert symbolic_mode_result(mode, stat.S_IFDIR, 0o777) & 0o022 == 0, (
                    path,
                    task.get("name"),
                    mode,
                )
                assert symbolic_mode_result(mode, stat.S_IFREG, 0o666) & 0o022 == 0, (
                    path,
                    task.get("name"),
                    mode,
                )


def test_journal_capped_at_1g():
    text = render("journald-worker-host.conf.j2")
    assert "[Journal]" in text
    assert "SystemMaxUse=1G" in text


def test_chrony_uses_only_named_server():
    text = render("chrony.conf.j2")
    assert "server 192.0.2.123 iburst" in text
    assert "driftfile /var/lib/chrony/drift" in text
    assert "makestep 1.0 3" in text
    assert "rtcsync" in text
    assert not re.search(r"(?m)^pool\s", text)
    assert len(re.findall(r"(?m)^server\s", text)) == 1


# --- service, handlers and order --------------------------------------------


def hardening_problems(text):
    """Return the hardening settings whose complete value list is not the fixed one."""
    sections = unit_sections(text)
    problems = []
    for setting in HARDENING:
        key, value = setting.split("=", 1)
        if unit_values(sections, "Service", key) != [value]:
            problems.append(setting)
    return problems


def test_service_hardening_settings():
    assert hardening_problems(render_unit()) == []


@pytest.mark.parametrize("old,new", [
    ("NoNewPrivileges=yes", "NoNewPrivileges=no\nNoNewPrivileges=yes"),
    ("CapabilityBoundingSet=\n", "CapabilityBoundingSet=CAP_SYS_ADMIN\n"),
    ("AmbientCapabilities=\n", "AmbientCapabilities=CAP_SYS_ADMIN\n"),
])
def test_altered_hardening_unit_is_rejected(old, new):
    text = render_unit()
    assert old in text
    altered = text.replace(old, new, 1)
    assert hardening_problems(altered)


def test_service_runs_as_worker():
    sections = unit_sections(render_unit())
    assert unit_values(sections, "Service", "User") == ["worker"]
    assert unit_values(sections, "Service", "Group") == ["worker"]
    assert unit_values(sections, "Service", "WorkingDirectory") == ["/var/lib/orca-worker"]


def test_service_writes_only_state_dir():
    sections = unit_sections(render_unit())
    assert unit_values(sections, "Service", "ProtectSystem") == ["strict"]
    assert unit_values(sections, "Service", "ProtectHome") == ["yes"]
    assert unit_values(sections, "Service", "ReadWritePaths") == ["/var/lib/orca-worker"]


def test_no_memory_deny_write_execute():
    assert "MemoryDenyWriteExecute" not in render_unit()


def test_no_privileged_exec_prefixes():
    sections = unit_sections(render_unit())
    for key, value in sections["Service"]:
        if key.startswith(("ExecStart", "ExecStop")):
            assert not value.startswith(("+", "!", "@"))


def test_service_requires_and_follows_nftables():
    sections = unit_sections(render_unit())
    assert unit_values(sections, "Unit", "Requires") == ["nftables.service"]
    after = unit_values(sections, "Unit", "After")[0].split()
    assert after.index("nftables.service") < after.index("network-online.target")
    assert unit_values(sections, "Unit", "Wants") == ["network-online.target"]
    assert unit_values(sections, "Install", "WantedBy") == ["multi-user.target"]


def test_firewall_loaded_before_service():
    imports = [arguments for module, arguments, _ in tasks_of(TASKS / "main.yml")
               if module == "ansible.builtin.import_tasks"]
    assert imports == [
        "validate.yml",
        "packages.yml",
        "accounts.yml",
        "ssh.yml",
        "files.yml",
        "runtimes.yml",
        "firewall.yml",
        "service.yml",
    ]
    firewall = list(tasks_of(TASKS / "firewall.yml"))
    assert firewall[-1][0] == "ansible.builtin.meta"
    assert firewall[-1][1] == "flush_handlers"
    module, enable, _ = service_task("Enable the worker service")
    assert module == "ansible.builtin.systemd_service"
    assert enable == {"name": "orca-worker", "enabled": True}
    module, start, _ = service_task("Start or restart the worker service")
    assert module == "ansible.builtin.systemd_service"
    assert start["name"] == "orca-worker"
    for changed, expected in [(False, "started"), (True, "restarted")]:
        assert render_value(
            start["state"], {"worker_host_serve_unit": {"changed": changed}}
        ) == expected


SERVE_RESOLVE_ARGV = [
    "/usr/sbin/runuser",
    "-u",
    "worker",
    "--",
    "/usr/bin/env",
    "ELECTRON_RUN_AS_NODE=1",
    "HOME=/var/lib/orca-worker",
    "XDG_CONFIG_HOME=/var/lib/orca-worker/config",
    "XDG_DATA_HOME=/var/lib/orca-worker/data",
    "XDG_CACHE_HOME=/var/lib/orca-worker/cache",
    "XDG_STATE_HOME=/var/lib/orca-worker/state",
    "GIT_CONFIG_GLOBAL=/var/lib/orca-worker/config/git/config",
    "PATH=/opt/orca-worker/bin:/usr/bin",
    "/opt/orca-worker/orca-{{ worker_host_orca_version }}/orca-ide",
    "/opt/orca-worker/orca-{{ worker_host_orca_version }}/resources/app.asar/out/main/orcad/orcad-local-serve-selection-entry.js",
    "--user-data",
    "/var/lib/orca-worker/orca-serve",
    "--app-root",
    "/opt/orca-worker/orca-{{ worker_host_orca_version }}/resources/app.asar",
]

SERVE_BIN_FCONTEXT = (
    "/var/lib/orca-worker/orca-serve/orcad-artifacts/[^/]+(/[^/]+)?/runtimes/[^/]+/bin(/.*)?"
)
OLD_SERVE_BIN_FCONTEXT = (
    "/var/lib/orca-worker/orca-serve/orcad-artifacts/[^/]+/runtimes/[^/]+/bin(/.*)?"
)

WORKER_RUNTIME = (
    "/var/lib/orca-worker/orca-serve/orcad-artifacts/linux-x64-glibc/runtimes/"
    "node-a7ec1b37/bin/node"
)
NESTED_RUNTIME = (
    SERVE_ARTIFACTS + "linux-x64-glibc/orca-server-1.4.292-linux-x64/runtimes/"
    "node-a7ec1b37/bin/node"
)
DROPIN_DIR = "/etc/systemd/system/orca-worker.service.d"


def dropin_result(name, content):
    return {
        "item": {"path": DROPIN_DIR + "/" + name},
        "sha256": hashlib.sha256(content.encode()).hexdigest(),
    }


def scan_dropins(dropin_scanner, systemd_paths, entries):
    roots, supported = systemd_paths
    for name, content in entries:
        path = supported / name
        path.write_text(content)
        path.chmod(0o644)
    return dropin_scanner.snapshot(roots, supported, owner=os.getuid())
FCONTEXT_LIST_ARGV = ["/usr/sbin/semanage", "fcontext", "--list", "--locallist"]
FCONTEXT_ADD_ARGV = [
    "/usr/sbin/semanage",
    "fcontext",
    "--add",
    "--type",
    "bin_t",
    SERVE_BIN_FCONTEXT,
]
FCONTEXT_DELETE_ARGV = [
    "/usr/sbin/semanage",
    "fcontext",
    "--delete",
    OLD_SERVE_BIN_FCONTEXT,
]

SERVE_RELABEL_ARGV = [
    "/usr/sbin/restorecon",
    "-R",
    "-v",
    "/var/lib/orca-worker/orca-serve/orcad-artifacts",
]

SERVE_SERVICE_RUN_ARGV = [
    "/usr/bin/systemd-run",
    "--wait",
    "--pipe",
    "--quiet",
    "--collect",
    "-p",
    "User=worker",
    "-p",
    "Group=worker",
    "-p",
    "NoNewPrivileges=yes",
    "-p",
    "RuntimeMaxSec=30s",
    "-p",
    "TimeoutStopSec=5s",
    "{{ item }}",
    "--version",
]

SERVE_SERVICE_FAIL_MSG = (
    "a runtime orca-worker.service can run did not start as worker in a systemd service; "
    "read journalctl for the failed systemd-run unit; orca-worker.service was not installed"
)

SERVICE_TASKS = [
    "Resolve the worker server runtime",
    "Select the worker server runtime line",
    "Check the selection entry printed one runtime line",
    "Read the worker server runtime paths",
    "Check the worker server runtime paths",
    "Read the worker service drop-ins",
    "Check the worker service drop-in scan passed",
    "Record the worker service drop-in snapshot",
    "List the effective worker ExecStart paths",
    "Check the worker service has an effective ExecStart",
    "List the runtimes the worker service can run",
    "Check the runtimes the worker service can run",
    "Read the local SELinux file context rules",
    "Label the worker server runtime bin_t",
    "Remove the old worker server runtime rule",
    "Relabel the worker server runtime",
    "Read the expected label of each worker server runtime",
    "Read the label of each worker server runtime",
    "Check each worker server runtime is labelled bin_t",
    "Run each worker server runtime as a service",
    "Check each worker server runtime runs as a service",
    "Re-read the worker service drop-ins before installing",
    "Check the worker service drop-in re-read passed",
    "Check worker service drop-ins are unchanged before installing",
    "Install the worker service unit",
    "Enable the worker service",
    "Reload systemd",
    "Verify the loaded worker service",
    "Read the worker drop-ins and verify the loaded service",
    "Check the loaded worker service passed",
    "Check worker service drop-ins are unchanged after reload",
    "Disable the refused worker service",
    "Stop the refused worker service",
    "Reload systemd after disabling the worker service",
    "Report the refused worker service",
    "Start or restart the worker service",
    "Run any pending worker service restart",
    "Wait for the worker server listener",
    "Read the worker service state",
    "Check the worker service stays running",
]

SERVICE_STATE_ARGV = [
    "/usr/bin/systemctl",
    "show",
    "orca-worker",
    "--property=ActiveState",
    "--property=SubState",
    "--property=MainPID",
    "--property=NRestarts",
]

SERVICE_FAIL_MSG = (
    "orca-worker did not stay running after start; read journalctl -u orca-worker"
)

SERVE_LINE_FAIL_MSG = (
    "the Orca selection entry did not print exactly one ORCA_SERVE_RUNTIME line; "
    "orca-worker.service was not installed"
)
SERVE_PATH_FAIL_MSG = (
    "the Orca server runtime or entry is not under "
    "/var/lib/orca-worker/orca-serve/orcad-artifacts/; "
    "orca-worker.service was not installed"
)


def test_service_execstart_runs_server():
    unit = render_unit()
    assert unit_values(unit_sections(unit), "Service", "ExecStart") == [
        f"{SERVE_RUNTIME} {SERVE_ENTRY} --bind 127.0.0.1 --port 6792 "
        "--pairing-address 127.0.0.1"
    ]
    assert "selection-entry" not in unit


def test_service_tasks_in_order():
    names = [task.get("name") for _, _, task in tasks_of(TASKS / "service.yml")]
    assert names == SERVICE_TASKS


SCANNER_TASKS = [
    (
        "Read the worker service drop-ins",
        "worker_host_serve_dropin_scan",
        "Check the worker service drop-in scan passed",
        "; orca-worker.service was not installed",
    ),
    (
        "Re-read the worker service drop-ins before installing",
        "worker_host_serve_dropin_recheck",
        "Check the worker service drop-in re-read passed",
        "; orca-worker.service was not installed",
    ),
    (
        "Read the worker drop-ins and verify the loaded service",
        "worker_host_serve_dropin_loaded",
        "Check the loaded worker service passed",
        "; orca-worker.service failed the loaded-unit check",
    ),
]

SCAN_ERROR = (
    "Cannot validate orca-worker.service configuration: worker drop-in "
    "/etc/systemd/system/orca-worker.service.d/x.conf sets User, "
    "which configure does not allow"
)
SSH_CLOSE = "Shared connection to 192.0.2.20 closed.\r\n"


def test_scanner_tasks_hide_output_and_are_checked():
    names = [task.get("name") for _, _, task in tasks_of(TASKS / "service.yml")]
    for scan_name, register, checked_name, _ in SCANNER_TASKS:
        module, arguments, task = service_task(scan_name)
        assert module == "ansible.builtin.script"
        assert task.get("register") == register
        assert task.get("no_log") is True
        assert task.get("failed_when") is False
        assert task.get("changed_when") is False
        assert names.index(checked_name) == names.index(scan_name) + 1
        module, arguments, task = service_task(checked_name)
        assert module == "ansible.builtin.assert"
        assert arguments["quiet"] is True
        assert f"{register}.rc == 0" in arguments["that"]
        assert holds(arguments["that"], {register: {"rc": 0}}) is True
        assert holds(arguments["that"], {register: {"rc": 1}}) is False


@pytest.mark.parametrize(("scan_name", "register", "checked_name", "suffix"), SCANNER_TASKS)
def test_scanner_refusal_messages_are_readable(scan_name, register, checked_name, suffix):
    _, arguments, _ = service_task(checked_name)
    fail_msg = arguments["fail_msg"]
    message = render_text(fail_msg, {register: {"stderr": "", "stdout": SCAN_ERROR}})
    assert SCAN_ERROR in message
    assert message.endswith(suffix)
    message = render_text(fail_msg, {register: {"stderr": SCAN_ERROR, "stdout": ""}})
    assert SCAN_ERROR in message
    assert message.endswith(suffix)
    message = render_text(
        fail_msg,
        {register: {"stderr": SSH_CLOSE, "stdout": SCAN_ERROR + "\r\n"}},
    )
    assert SCAN_ERROR in message
    assert not message.startswith("Shared connection")
    assert message.endswith(suffix)
    message = render_text(fail_msg, {register: {"stderr": "", "stdout": ""}})
    assert "the drop-in scanner printed nothing" in message
    assert message.endswith(suffix)
    if "loaded-unit" in suffix:
        assert "was not installed" not in message


LOADED_BLOCK = [
    "Read the worker drop-ins and verify the loaded service",
    "Check the loaded worker service passed",
    "Check worker service drop-ins are unchanged after reload",
]
LOADED_RESCUE = [
    "Disable the refused worker service",
    "Stop the refused worker service",
    "Reload systemd after disabling the worker service",
    "Report the refused worker service",
]
LOADED_CLEANUP = [
    (
        "Disable the refused worker service",
        ["/usr/bin/systemctl", "--no-reload", "disable", "orca-worker.service"],
        "worker_host_serve_refused_disable",
    ),
    (
        "Stop the refused worker service",
        [
            "/usr/bin/timeout", "--foreground", "--kill-after=5s", "30s",
            "/usr/bin/systemctl", "stop", "orca-worker.service",
        ],
        "worker_host_serve_refused_stop",
    ),
    (
        "Reload systemd after disabling the worker service",
        ["/usr/bin/systemctl", "daemon-reload"],
        "worker_host_serve_refused_reload",
    ),
]


def loaded_cleanup(**results):
    """Build the three cleanup registers, all successful unless overridden."""
    variables = {}
    for _, _, register in LOADED_CLEANUP:
        variables[register] = {"rc": 0, "stdout": "", "stderr": ""}
    variables.update(results)
    return variables


def loaded_report_message(variables):
    _, arguments, _ = service_task("Report the refused worker service")
    return render_text(arguments["msg"], variables)


@pytest.mark.parametrize("rc", [124, 137])
def test_loaded_service_refusal_reports_unconfirmed_shutdown(rc):
    message = loaded_report_message(
        {
            **loaded_cleanup(
                worker_host_serve_refused_stop={"rc": rc},
                worker_host_serve_refused_reload={"rc": 1, "stderr": "Reload denied"},
            ),
            "ansible_failed_result": {"msg": "original refusal"},
        }
    )
    assert message.startswith("original refusal; containment of orca-worker.service is incomplete:")
    assert "worker shutdown is unconfirmed" in message
    assert "systemctl daemon-reload failed (rc 1): Reload denied" in message
    assert "systemctl stop failed" not in message
    assert "was disabled and stopped" not in message
    assert "check and stop orca-worker.service by hand" in message


def test_loaded_service_refusal_disables_the_unit():
    module, block, task = service_task("Verify the loaded worker service")
    assert module == "block"
    assert [child["name"] for child in block] == LOADED_BLOCK
    assert [child["name"] for child in task["rescue"]] == LOADED_RESCUE
    names = [task.get("name") for _, _, task in tasks_of(TASKS / "service.yml")]
    assert (
        names.index("Reload systemd")
        < names.index("Verify the loaded worker service")
        < names.index("Start or restart the worker service")
    )
    positions = [names.index(name) for name in LOADED_BLOCK + LOADED_RESCUE]
    assert positions == sorted(positions)
    for child in block + task["rescue"]:
        for key in ("notify", "ignore_errors", "when"):
            assert key not in child, (child["name"], key)
        assert "ansible.builtin.systemd_service" not in child, child["name"]
        assert "ansible.builtin.service" not in child, child["name"]
    for name, argv, register in LOADED_CLEANUP:
        module, arguments, cleanup = service_task(name)
        assert module == "ansible.builtin.command"
        assert arguments == {"argv": argv}
        assert cleanup.get("register") == register
        assert cleanup.get("failed_when") is False
        assert cleanup.get("changed_when") == f"{register}.rc == 0"
    assert service_task("Report the refused worker service")[0] == "ansible.builtin.fail"

    messages = []
    message = loaded_report_message(
        {**loaded_cleanup(), "ansible_failed_result": {"msg": "X"}}
    )
    assert message.startswith("X; orca-worker.service was disabled and stopped and systemd was reloaded")
    messages.append(message)

    message = loaded_report_message(
        {
            **loaded_cleanup(
                worker_host_serve_refused_disable={
                    "rc": 1,
                    "stderr": "Failed to disable unit: Access denied\n",
                    "stdout": "",
                }
            ),
            "ansible_failed_result": {"msg": "X"},
        }
    )
    assert message.startswith("X; containment of orca-worker.service is incomplete:")
    assert "systemctl disable failed (rc 1): Failed to disable unit: Access denied" in message
    assert "was disabled and stopped" not in message
    messages.append(message)

    message = loaded_report_message(
        {
            **loaded_cleanup(
                worker_host_serve_refused_stop={"rc": 5, "stderr": "", "stdout": "Job failed\n"}
            ),
            "ansible_failed_result": {"msg": "X"},
        }
    )
    assert "systemctl stop failed (rc 5): Job failed" in message
    assert "was disabled and stopped" not in message
    messages.append(message)

    message = loaded_report_message(
        {
            **loaded_cleanup(worker_host_serve_refused_reload={"rc": 1}),
            "ansible_failed_result": {"msg": "X"},
        }
    )
    assert "systemctl daemon-reload failed (rc 1): no output" in message
    assert "was disabled and stopped" not in message
    messages.append(message)

    message = loaded_report_message(
        {
            **loaded_cleanup(
                worker_host_serve_refused_disable={"rc": 1, "stderr": "denied\n", "stdout": ""},
                worker_host_serve_refused_stop={"rc": 2, "stderr": "", "stdout": "stopped badly\n"},
                worker_host_serve_refused_reload={"rc": 3},
            ),
            "ansible_failed_result": {"msg": "X"},
        }
    )
    assert "systemctl disable failed (rc 1): denied" in message
    assert "systemctl stop failed (rc 2): stopped badly" in message
    assert "systemctl daemon-reload failed (rc 3): no output" in message
    assert "was disabled and stopped" not in message
    messages.append(message)

    missing = loaded_cleanup()
    del missing["worker_host_serve_refused_stop"]
    missing["ansible_failed_result"] = {"msg": "X"}
    message = loaded_report_message(missing)
    assert "systemctl stop failed (rc 1): no output" in message
    assert "was disabled and stopped" not in message
    messages.append(message)

    message = loaded_report_message(loaded_cleanup())
    assert message.startswith("the loaded worker service check failed")
    messages.append(message)

    for message in messages:
        assert "was not installed" not in message


def test_service_lists_effective_execstart_from_the_scan():
    _, arguments, _ = service_task("List the effective worker ExecStart paths")
    expression = arguments["worker_host_serve_exec"]
    assert "exec_start_reset" in expression
    assert "exec_start" in expression
    assert "worker_host_serve_runtime" in expression
    assert "content" not in expression
    assert "b64decode" not in expression


def test_service_tasks_do_not_handle_dropin_contents():
    text = (TASKS / "service.yml").read_text()
    assert "content" not in text
    assert "b64decode" not in text


def test_service_resolves_runtime_first():
    module, arguments, task = service_task("Resolve the worker server runtime")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": SERVE_RESOLVE_ARGV, "chdir": "/var/lib/orca-worker"}
    assert task.get("register") == "worker_host_serve_selection"
    assert task["changed_when"] is False
    assert "notify" not in task
    names = [task.get("name") for task in load_yaml(TASKS / "service.yml")]
    assert names[1:5] == [
        "Select the worker server runtime line",
        "Check the selection entry printed one runtime line",
        "Read the worker server runtime paths",
        "Check the worker server runtime paths",
    ]
    assert names.index("Install the worker service unit") > 4


@pytest.mark.parametrize(("path", "matches"), [
    (WORKER_RUNTIME, True),
    (WORKER_RUNTIME.removesuffix("/node"), True),
    (NESTED_RUNTIME, True),
    (NESTED_RUNTIME.removesuffix("/node"), True),
    (SERVE_ARTIFACTS + "linux-x64-glibc/orcad-server.js", False),
    (
        SERVE_ARTIFACTS
        + "linux-x64-glibc/runtimes/node-a7ec1b37/lib/node_modules/npm/bin/npm-cli.js",
        False,
    ),
    (
        SERVE_ARTIFACTS
        + "linux-x64-glibc/orca-server-1.4.292-linux-x64/runtimes/node-a7ec1b37/"
        "lib/node_modules/npm/bin/npm-cli.js",
        False,
    ),
    (SERVE_ARTIFACTS + "linux-x64-glibc/orca-server-1.4.292-linux-x64/orcad/orcad-server.js", False),
    (SERVE_ARTIFACTS + "linux-x64-glibc", False),
    (
        SERVE_ARTIFACTS
        + "linux-x64-glibc/runtimes/node-a7ec1b37/bin.bak/node",
        False,
    ),
    (
        SERVE_ARTIFACTS
        + "linux-x64-glibc/orca-server-1.4.292-linux-x64/runtimes/node-a7ec1b37/bin.bak/node",
        False,
    ),
    ("/var/lib/orca-worker/home/.bashrc", False),
])
def test_bin_fcontext_matches_only_runtime_bin(path, matches):
    assert bool(re.fullmatch(SERVE_BIN_FCONTEXT, path)) is matches
    _, arguments, _ = service_task("Label the worker server runtime bin_t")
    assert arguments["argv"][-1] == SERVE_BIN_FCONTEXT


def test_service_labels_runtime_bin_t():
    module, arguments, task = service_task("Read the local SELinux file context rules")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": FCONTEXT_LIST_ARGV}
    assert task.get("register") == "worker_host_local_fcontexts"
    assert task["changed_when"] is False
    for key in ("notify", "when", "failed_when"):
        assert key not in task
    module, arguments, task = service_task("Label the worker server runtime bin_t")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": FCONTEXT_ADD_ARGV}
    assert task["changed_when"] is True
    assert "notify" not in task
    assert "failed_when" not in task
    assert isinstance(task["when"], str)
    for path, module, arguments, checked in role_tasks():
        assert not module.startswith("community."), (path, checked.get("name"))
    for path in TASKS.glob("*.yml"):
        text = path.read_text()
        for forbidden in ("setenforce", "chcon", "semodule", "semanage permissive"):
            assert forbidden not in text, (path, forbidden)


FCONTEXT_LOCAL_HEADER = ["SELinux Local fcontext Entries", ""]
FCONTEXT_BIN_T_LINE = "    all files    system_u:object_r:bin_t:s0"
FCONTEXT_VAR_LIB_T_LINE = "    all files    system_u:object_r:var_lib_t:s0"


@pytest.mark.parametrize(("stdout_lines", "expected_add"), [
    ([], True),
    (FCONTEXT_LOCAL_HEADER, True),
    ([SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE.replace("all files", "regular file")], True),
    (
        FCONTEXT_LOCAL_HEADER
        + [SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE],
        False,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + ["/opt/other(/.*)?    all files    system_u:object_r:bin_t:s0"],
        True,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [SERVE_BIN_FCONTEXT + FCONTEXT_VAR_LIB_T_LINE],
        True,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [SERVE_BIN_FCONTEXT, "all files    system_u:object_r:bin_t:s0"],
        True,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [OLD_SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE],
        True,
    ),
])
def test_bin_fcontext_added_only_when_missing(stdout_lines, expected_add):
    _, _, task = service_task("Label the worker server runtime bin_t")
    assert holds(
        task["when"],
        {"worker_host_local_fcontexts": {"stdout_lines": stdout_lines}},
    ) is expected_add


@pytest.mark.parametrize(("stdout_lines", "expected_remove"), [
    ([], False),
    (FCONTEXT_LOCAL_HEADER, False),
    ([OLD_SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE.replace("all files", "regular file")], False),
    (
        FCONTEXT_LOCAL_HEADER
        + [OLD_SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE],
        True,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [OLD_SERVE_BIN_FCONTEXT + FCONTEXT_VAR_LIB_T_LINE],
        True,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE],
        False,
    ),
    (
        FCONTEXT_LOCAL_HEADER
        + [OLD_SERVE_BIN_FCONTEXT + "x" + FCONTEXT_BIN_T_LINE],
        False,
    ),
])
def test_old_fcontext_removed_only_when_listed(stdout_lines, expected_remove):
    module, arguments, task = service_task("Remove the old worker server runtime rule")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": FCONTEXT_DELETE_ARGV}
    assert holds(
        task["when"],
        {"worker_host_local_fcontexts": {"stdout_lines": stdout_lines}},
    ) is expected_remove
    assert task["changed_when"] is True
    assert "notify" not in task


def test_fcontext_second_run_changes_nothing():
    variables = {
        "worker_host_local_fcontexts": {
            "stdout_lines": FCONTEXT_LOCAL_HEADER + [SERVE_BIN_FCONTEXT + FCONTEXT_BIN_T_LINE],
        }
    }
    _, _, remove = service_task("Remove the old worker server runtime rule")
    _, _, add = service_task("Label the worker server runtime bin_t")
    assert holds(remove["when"], variables) is False
    assert holds(add["when"], variables) is False


def test_service_relabels_after_selection():
    module, arguments, task = service_task("Relabel the worker server runtime")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": SERVE_RELABEL_ARGV}
    assert task.get("register") == "worker_host_serve_relabel"
    assert "notify" not in task
    assert isinstance(task["changed_when"], str)


RELABEL_LINE = (
    "Relabeled " + SERVE_RUNTIME
    + " from system_u:object_r:var_lib_t:s0 to system_u:object_r:bin_t:s0"
)


@pytest.mark.parametrize(("stdout_lines", "stderr_lines", "expected"), [
    ([RELABEL_LINE], [], True),
    ([], [RELABEL_LINE], True),
    ([], [], False),
    (["noise"], [], False),
])
def test_service_relabel_reports_change(stdout_lines, stderr_lines, expected):
    _, _, task = service_task("Relabel the worker server runtime")
    assert holds(task["changed_when"], {
        "worker_host_serve_relabel": {
            "stdout_lines": stdout_lines,
            "stderr_lines": stderr_lines,
        }
    }) is expected


# --- service drop-ins and SELinux label/run checks ---------------------------


@pytest.fixture
def dropin_scanner():
    spec = importlib.util.spec_from_file_location(
        "worker_service_dropins", ROLE / "files" / "worker_service_dropins.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def systemd_paths(tmp_path):
    roots = [tmp_path / location for location in ("etc", "run", "usr")]
    supported = roots[0] / "orca-worker.service.d"
    supported.mkdir(parents=True)
    return roots, supported


@pytest.mark.parametrize(("root_index", "directory"), [
    (1, "orca-worker.service.d"),
    (2, "orca-worker.service.d"),
    (0, "orca-.service.d"),
    (2, "service.d"),
    (1, "aliased-worker.service.d"),
    (2, "aliased-.service.d"),
])
def test_dropin_scanner_refuses_unsupported_locations(
    dropin_scanner, systemd_paths, root_index, directory
):
    roots, supported = systemd_paths
    (roots[0] / "aliased-worker.service").symlink_to("orca-worker.service")
    other = roots[root_index] / directory
    other.mkdir(parents=True)
    dropin = other / "40-override.conf"
    dropin.write_text("[Service]\nExecStart=/usr/bin/true\n")
    dropin.chmod(0o644)
    with pytest.raises(ValueError, match="unsupported worker drop-in") as error:
        dropin_scanner.snapshot(roots, supported, owner=os.getuid())
    assert str(dropin) in str(error.value)


def test_dropin_scanner_ignores_hidden_backups(dropin_scanner, systemd_paths):
    roots, supported = systemd_paths
    active = supported / "40-upgrade.conf"
    active.write_text("[Service]\n")
    active.chmod(0o644)
    (supported / ".40-upgrade.conf").write_text("hidden backup\n")
    other = roots[1] / "service.d"
    other.mkdir(parents=True)
    (other / ".40-upgrade.conf").write_text("hidden backup\n")
    assert [item["item"]["path"] for item in dropin_scanner.snapshot(
        roots, supported, owner=os.getuid()
    )["dropins"]] == [str(active)]


@pytest.mark.parametrize("kind", ["folder", "symlink", "symlinked-directory"])
def test_dropin_scanner_refuses_nonregular_conf(dropin_scanner, systemd_paths, kind):
    roots, supported = systemd_paths
    path = supported / "40-override.conf"
    if kind == "folder":
        path.mkdir()
    elif kind == "symlink":
        path.symlink_to("/dev/null")
    else:
        supported.rmdir()
        supported.symlink_to(supported.parent / "other")
    with pytest.raises(ValueError, match="must not be a symlink|must be a regular file"):
        dropin_scanner.snapshot(roots, supported, owner=os.getuid())


def test_dropin_scanner_refuses_a_dropin_owned_by_another_user(dropin_scanner, systemd_paths):
    roots, supported = systemd_paths
    dropin = supported / "40-override.conf"
    dropin.write_text("[Service]\n")
    dropin.chmod(0o644)
    with pytest.raises(ValueError, match="must be owned by root") as error:
        dropin_scanner.snapshot(roots, supported, owner=os.getuid() + 1)
    assert str(dropin) in str(error.value)


@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_dropin_scanner_refuses_a_dropin_writable_by_group_or_others(
    dropin_scanner, systemd_paths, mode
):
    roots, supported = systemd_paths
    dropin = supported / "40-override.conf"
    dropin.write_text("[Service]\n")
    dropin.chmod(mode)
    with pytest.raises(
        ValueError, match="must not be writable by group or others"
    ) as error:
        dropin_scanner.snapshot(roots, supported, owner=os.getuid())
    assert str(dropin) in str(error.value)


def test_dropin_scanner_accepts_a_root_owned_private_dropin(dropin_scanner, systemd_paths):
    roots, supported = systemd_paths
    dropin = supported / "40-override.conf"
    dropin.write_text("[Service]\n")
    dropin.chmod(0o644)
    assert dropin_scanner.snapshot(roots, supported, owner=os.getuid())


def test_dropin_snapshot_detects_content_and_filename_changes(dropin_scanner, systemd_paths):
    roots, supported = systemd_paths
    first = supported / "10-first.conf"
    second = supported / "20-second.conf"
    second.write_text("# second\n")
    second.chmod(0o644)
    first.write_text("# first\n")
    first.chmod(0o644)
    before = dropin_scanner.snapshot(roots, supported, owner=os.getuid())
    assert [item["item"]["path"] for item in before["dropins"]] == [str(first), str(second)]
    for name, register in [
        ("Check worker service drop-ins are unchanged before installing", "worker_host_serve_dropin_recheck"),
        ("Check worker service drop-ins are unchanged after reload", "worker_host_serve_dropin_loaded"),
    ]:
        _, arguments, _ = service_task(name)
        for after, allowed in [
            (before, True),
            ({**before, "dropins": before["dropins"][:1]}, False),
            ({**before, "dropins": before["dropins"] + before["dropins"][:1]}, False),
        ]:
            assert holds(arguments["that"], {
                "worker_host_serve_dropins": before,
                register: {"stdout": json.dumps(after)},
            }) is allowed
        first.write_text("# changed\n")
        assert not holds(arguments["that"], {
            "worker_host_serve_dropins": before,
            register: {"stdout": json.dumps(
                dropin_scanner.snapshot(roots, supported, owner=os.getuid())
            )},
        })
        first.write_text("# first\n")


@pytest.mark.parametrize(("property_name", "override", "error"), [
    ("LoadState", "bad-setting", "could not load"),
    ("FragmentPath", "/run/systemd/system/orca-worker.service", "unexpected fragment"),
    ("DropInPaths", ["/run/systemd/system/service.d/10.conf"], "unexpected drop-ins"),
    ("ExecStart", [["/usr/bin/true"]], "unchecked ExecStart"),
    ("ExecStart", [[NESTED_RUNTIME], ["/usr/bin/true"]], "unchecked ExecStart"),
    ("User", "root", "User"),
    ("User", "", "User"),
    ("Group", "root", "Group"),
    ("ExecStartPre", [["/bin/true"]], "ExecStartPre"),
    ("ExecStartPost", [["/bin/true"]], "ExecStartPost"),
    ("ExecReload", [["/bin/true"]], "ExecReload"),
    (None, None, None),
])
def test_verify_loaded_worker(dropin_scanner, monkeypatch, property_name, override, error):
    dropin = dropin_result("40-orcaup.conf", "# contents")
    properties = {
        "LoadState": "loaded",
        "FragmentPath": str(dropin_scanner.FRAGMENT),
        "DropInPaths": [dropin["item"]["path"]],
        "ExecStart": [[NESTED_RUNTIME]],
        "User": "worker",
        "Group": "worker",
        "ExecStartPre": [],
        "ExecStartPost": [],
        "ExecReload": [],
    }
    if property_name:
        properties[property_name] = override
    monkeypatch.setattr(dropin_scanner, "bus", lambda *args: ["/unit/path"])
    monkeypatch.setattr(dropin_scanner, "get_property", lambda path, interface, name: properties[name])
    if error:
        with pytest.raises(ValueError, match=error) as raised:
            dropin_scanner.verify_loaded([dropin], [NESTED_RUNTIME])
        assert dropin_scanner.SERVICE in str(raised.value)
    else:
        dropin_scanner.verify_loaded([dropin], [NESTED_RUNTIME])


DROPIN_ALLOWED = [
    pytest.param(
        "[Service]\nExecStart=\nExecStart=" + NESTED_RUNTIME
        + " x.js --bind 127.0.0.1\n",
        True,
        id="reset-then-nested-runtime",
    ),
    pytest.param(
        "# comment\n\n[Service]\nExecStart=" + NESTED_RUNTIME + "\n",
        True,
        id="comments-and-blank-lines-before-service",
    ),
    pytest.param("# only a comment\n", True, id="only-a-comment"),
    pytest.param("", True, id="empty-file"),
    pytest.param(
        "[Service]\nExecStart=" + NESTED_RUNTIME
        + "\n[Service]\nExecStart=" + WORKER_RUNTIME + "\n",
        True,
        id="two-service-sections",
    ),
    pytest.param(
        "[Service]\nExecStart=" + NESTED_RUNTIME,
        True,
        id="no-trailing-newline",
    ),
    pytest.param(
        "  [Service]  \nExecStart=" + NESTED_RUNTIME + "\n",
        True,
        id="indented-header",
    ),
    pytest.param(
        "[Service]\nEnvironment=A=a\\b c\n",
        True,
        id="backslash-inside-a-value",
    ),
]

DROPIN_REFUSED = [
    pytest.param(
        "[Service]\nType=oneshot\nExecStart=\nExecStart=" + NESTED_RUNTIME + " ; /usr/bin/true\n",
        False,
        id="standalone-command-separator",
    ),
    pytest.param(
        "[Service]\nEnvironment=A=1\\\n",
        False,
        id="line-ends-with-backslash",
    ),
    pytest.param(
        "[Service]\nEnvironment=A=1\\   \n",
        False,
        id="backslash-then-trailing-spaces",
    ),
    pytest.param(
        "[Service]\nEnvironment=A=1\\",
        False,
        id="backslash-as-last-character",
    ),
    pytest.param(
        "[Service]\n# comment \\\n",
        False,
        id="comment-ends-with-backslash",
    ),
    pytest.param(
        "[Service]\r\nExecStart=" + NESTED_RUNTIME + "\r\n",
        False,
        id="crlf",
    ),
    pytest.param(
        "[Service]\nEnvironment=A=1\rB\n",
        False,
        id="lone-carriage-return",
    ),
    pytest.param(
        "[Service]\nExecStart=" + NESTED_RUNTIME
        + "\n[Install]\nWantedBy=multi-user.target\n",
        False,
        id="install-section",
    ),
    pytest.param(
        "[Unit]\nDescription=x\n[Service]\nExecStart=" + NESTED_RUNTIME + "\n",
        False,
        id="unit-before-service",
    ),
    pytest.param(
        "[service]\nExecStart=" + NESTED_RUNTIME + "\n",
        False,
        id="lower-case-header",
    ),
    pytest.param(
        "[Service] # x\nExecStart=" + NESTED_RUNTIME + "\n",
        False,
        id="header-with-comment",
    ),
    pytest.param(
        "ExecStart=" + NESTED_RUNTIME + "\n[Service]\n",
        False,
        id="setting-before-service",
    ),
    pytest.param(
        "ExecStart=" + NESTED_RUNTIME + "\n",
        False,
        id="section-less-setting",
    ),
    pytest.param(
        "  ExecStart=" + NESTED_RUNTIME + "\n[Service]\n",
        False,
        id="indented-setting-before-service",
    ),
]


@pytest.mark.parametrize(("content", "expected"), DROPIN_ALLOWED + DROPIN_REFUSED)
def test_dropin_scanner_checks_only_plain_service_settings(
    dropin_scanner, systemd_paths, content, expected
):
    roots, supported = systemd_paths
    dropin = supported / "40-orcaup.conf"
    dropin.write_bytes(content.encode())
    dropin.chmod(0o644)
    if expected:
        assert [item["item"]["path"] for item in dropin_scanner.snapshot(
            roots, supported, owner=os.getuid()
        )["dropins"]] == [str(dropin)]
    else:
        with pytest.raises(ValueError) as error:
            dropin_scanner.snapshot(roots, supported, owner=os.getuid())
        assert str(dropin) in str(error.value)
        assert "was not installed" not in str(error.value)


def test_dropin_scanner_refuses_invalid_utf8(dropin_scanner, systemd_paths):
    roots, supported = systemd_paths
    dropin = supported / "40-orcaup.conf"
    dropin.write_bytes(b"\xff\xfe")
    dropin.chmod(0o644)
    with pytest.raises(ValueError, match="must be valid UTF-8") as error:
        dropin_scanner.snapshot(roots, supported, owner=os.getuid())
    assert str(dropin) in str(error.value)


@pytest.mark.parametrize(("line", "setting"), [
    ("User=root", "User"),
    ("User=", "User"),
    ("Group=root", "Group"),
    ("ExecStartPre=/bin/true", "ExecStartPre"),
    ("ExecStartPost=/bin/true", "ExecStartPost"),
    ("ExecReload=/bin/true", "ExecReload"),
    ("ExecStartPre=", "ExecStartPre"),
])
def test_dropin_scanner_refuses_an_identity_or_start_setting(
    dropin_scanner, systemd_paths, line, setting
):
    roots, supported = systemd_paths
    dropin = supported / "40-override.conf"
    dropin.write_text("[Service]\n" + line + "\n")
    dropin.chmod(0o644)
    with pytest.raises(ValueError) as error:
        dropin_scanner.snapshot(roots, supported, owner=os.getuid())
    assert str(dropin) in str(error.value)
    assert setting in str(error.value)


@pytest.mark.parametrize("line", ["User=worker", "Group=worker"])
def test_dropin_scanner_accepts_the_worker_identity(dropin_scanner, systemd_paths, line):
    roots, supported = systemd_paths
    dropin = supported / "40-override.conf"
    dropin.write_text("[Service]\n" + line + "\n")
    dropin.chmod(0o644)
    assert dropin_scanner.snapshot(roots, supported, owner=os.getuid())["dropins"]


OTHER_RUNTIME = (
    SERVE_ARTIFACTS + "linux-x64-glibc/runtimes/node-ffffffff/bin/node"
)
CASE_RUNTIME = (
    SERVE_ARTIFACTS + "linux-x64-glibc/Orca-Server/runtimes/Node-A7EC/bin/node"
)


def runtimes_of(result):
    _, arguments, _ = service_task("List the effective worker ExecStart paths")
    worker_exec = render_text(
        arguments["worker_host_serve_exec"],
        {
            "worker_host_serve_runtime": WORKER_RUNTIME,
            "worker_host_serve_dropins": result,
        },
    )
    _, arguments, _ = service_task("Check the worker service has an effective ExecStart")
    if not holds(arguments["that"], {"worker_host_serve_exec": worker_exec}):
        return None
    _, arguments, _ = service_task("List the runtimes the worker service can run")
    return render_value(arguments["worker_host_serve_runtimes"], {
        "worker_host_serve_runtime": WORKER_RUNTIME,
        "worker_host_serve_exec": worker_exec,
    })


@pytest.mark.parametrize(("entries", "expected"), [
    pytest.param([], [WORKER_RUNTIME], id="no-drop-ins"),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=\nExecStart=" + NESTED_RUNTIME + "\n")],
        [WORKER_RUNTIME, NESTED_RUNTIME],
        id="reset-then-nested-runtime",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nEnvironment=A=1\n")],
        [WORKER_RUNTIME],
        id="no-execstart",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + WORKER_RUNTIME + "\n")],
        [WORKER_RUNTIME],
        id="names-the-resolved-runtime",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + NESTED_RUNTIME
          + "\nExecStart=\nExecStart=" + OTHER_RUNTIME + "\n")],
        [WORKER_RUNTIME, OTHER_RUNTIME],
        id="reset-within-a-file",
    ),
    pytest.param(
        [
            ("10-base.conf", "[Service]\nExecStart=" + OTHER_RUNTIME + "\n"),
            ("20-next.conf", "[Service]\nExecStart=\nExecStart=" + NESTED_RUNTIME + "\n"),
        ],
        [WORKER_RUNTIME, NESTED_RUNTIME],
        id="reset-in-a-later-file",
    ),
    pytest.param(
        [
            ("20-second.conf", "[Service]\nExecStart=" + NESTED_RUNTIME + "\n"),
            ("10-first.conf", "[Service]\nExecStart=" + OTHER_RUNTIME + "\n"),
        ],
        [WORKER_RUNTIME, OTHER_RUNTIME, NESTED_RUNTIME],
        id="filename-order-from-unsorted-input",
    ),
    pytest.param(
        [
            ("10-base.conf", "[Service]\nExecStart=\nExecStart=" + OTHER_RUNTIME + "\n"),
            ("20-next.conf", "[Service]\nExecStart=" + NESTED_RUNTIME + "\n"),
        ],
        [WORKER_RUNTIME, OTHER_RUNTIME, NESTED_RUNTIME],
        id="later-file-appends-after-a-reset",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + NESTED_RUNTIME + "\nExecStart=\n")],
        None,
        id="final-reset",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + NESTED_RUNTIME
          + "\nExecStart =  \nExecStart=" + OTHER_RUNTIME + "\n")],
        [WORKER_RUNTIME, OTHER_RUNTIME],
        id="spaced-reset",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + NESTED_RUNTIME)],
        [WORKER_RUNTIME, NESTED_RUNTIME],
        id="no-trailing-newline",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\n# ExecStart=" + NESTED_RUNTIME
          + "\nExecStart=" + OTHER_RUNTIME + "\n")],
        [WORKER_RUNTIME, OTHER_RUNTIME],
        id="commented-execstart-ignored",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=-" + NESTED_RUNTIME + "\n")],
        [WORKER_RUNTIME, "-" + NESTED_RUNTIME],
        id="minus-prefix-is-kept",
    ),
    pytest.param(
        [("40-orcaup.conf", "[Service]\nExecStart=" + CASE_RUNTIME + "\n")],
        [WORKER_RUNTIME, CASE_RUNTIME],
        id="case-is-preserved",
    ),
])
def test_service_lists_every_runtime(
    dropin_scanner, systemd_paths, entries, expected
):
    assert runtimes_of(scan_dropins(dropin_scanner, systemd_paths, entries)) == expected


@pytest.mark.parametrize(("runtimes", "expected"), [
    (([WORKER_RUNTIME, NESTED_RUNTIME]), True),
    ((["-" + NESTED_RUNTIME]), False),
    ((["/usr/bin/node"]), False),
    (([SERVE_ARTIFACTS + "linux-x64-glibc/../node/bin/node"]), False),
    (([SERVE_ARTIFACTS + "linux-x64-glibc/./runtimes/node-a7ec1b37/bin/node"]), False),
    ((["var/lib/orca-worker/orca-serve/orcad-artifacts/linux-x64-glibc/x"]), False),
    (([NESTED_RUNTIME + ""]), True),
    ((["'" + NESTED_RUNTIME + "'"]), False),
    ((["%h/orca/node"]), False),
    (([SERVE_ARTIFACTS]), False),
])
def test_dropin_runtime_rule(runtimes, expected):
    module, arguments, task = service_task("Check the runtimes the worker service can run")
    assert module == "ansible.builtin.assert"
    assert holds(arguments["that"], {"worker_host_serve_runtimes": runtimes}) is expected


def label_variables(expected, labels, runtimes=(WORKER_RUNTIME, NESTED_RUNTIME)):
    return {
        "worker_host_serve_runtimes": list(runtimes),
        "worker_host_serve_expected_labels": {"results": expected},
        "worker_host_serve_labels": {"results": labels},
    }


LABEL_BIN_T = "system_u:object_r:bin_t:s0"
LABEL_VAR_LIB_T = "system_u:object_r:var_lib_t:s0"


def label_results(outcomes):
    return [{"rc": rc, "stdout": stdout} for rc, stdout in outcomes]


def test_service_label_check():
    module, arguments, task = service_task(
        "Read the expected label of each worker server runtime"
    )
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": ["/usr/sbin/matchpathcon", "-n", "{{ item }}"]}
    assert task["loop"] == "{{ worker_host_serve_runtimes }}"
    assert task["changed_when"] is False
    assert task["failed_when"] is False
    module, arguments, task = service_task("Read the label of each worker server runtime")
    assert module == "ansible.builtin.command"
    assert arguments == {
        "argv": ["/usr/bin/stat", "--dereference", "--format=%C", "{{ item }}"]
    }
    assert task["loop"] == "{{ worker_host_serve_runtimes }}"
    assert task["changed_when"] is False
    assert task["failed_when"] is False
    module, arguments, task = service_task("Check each worker server runtime is labelled bin_t")
    assert module == "ansible.builtin.assert"
    both_bin_t = label_results([(0, LABEL_BIN_T), (0, LABEL_BIN_T)])
    cases = [
        (both_bin_t, both_bin_t, True),
        (label_results([(0, LABEL_VAR_LIB_T), (0, LABEL_BIN_T)]), both_bin_t, False),
        (both_bin_t, label_results([(0, LABEL_BIN_T), (0, LABEL_VAR_LIB_T)]), False),
        (both_bin_t, label_results([(1, ""), (0, LABEL_BIN_T)]), False),
        (label_results([(1, ""), (0, LABEL_BIN_T)]), both_bin_t, False),
        (both_bin_t[:1], both_bin_t, False),
    ]
    for expected, labels, allowed in cases:
        assert holds(
            arguments["that"], label_variables(expected, labels)
        ) is allowed, (expected, labels)


def test_service_runs_runtime_before_unit():
    module, arguments, task = service_task("Run each worker server runtime as a service")
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": SERVE_SERVICE_RUN_ARGV}
    assert task["loop"] == "{{ worker_host_serve_runtimes }}"
    assert task.get("register") == "worker_host_serve_service_runs"
    assert task["changed_when"] is False
    assert task["failed_when"] is False
    assert "notify" not in task
    module, arguments, task = service_task("Check each worker server runtime runs as a service")
    assert module == "ansible.builtin.assert"
    assert arguments["fail_msg"] == SERVE_SERVICE_FAIL_MSG
    names = [task.get("name") for _, _, task in tasks_of(TASKS / "service.yml")]
    assert names.index("Check each worker server runtime is labelled bin_t") < names.index(
        "Run each worker server runtime as a service"
    ) < names.index("Check each worker server runtime runs as a service") < names.index(
        "Install the worker service unit"
    )


@pytest.mark.parametrize(("results", "expected"), [
    (label_results([(0, "v24.22.3"), (0, "v24.22.3")]), True),
    (label_results([(203, ""), (203, "")]), False),
    (label_results([(0, ""), (0, "")]), False),
    (label_results([(0, "v24.22.3"), (0, "not a Node version")]), False),
    (label_results([(0, "v24.22.3"), (0, "v24.invalid")]), False),
    (label_results([(0, "v24.22.3"), (0, "v24.22.3 extra")]), False),
    (label_results([(0, "v24.22.3"), (0, "v24.22.3\nextra")]), False),
    (label_results([(0, "v24.22.3"), (0, "v24.22.3-rc.1")]), False),
    (label_results([(1, "v24.22.3"), (0, "v24.22.3")]), False),
    (label_results([(0, "v24.22.3")]), False),
])
def test_service_runtime_run_check(results, expected):
    _, arguments, _ = service_task("Check each worker server runtime runs as a service")
    assert holds(arguments["that"], {
        "worker_host_serve_runtimes": [WORKER_RUNTIME, NESTED_RUNTIME],
        "worker_host_serve_service_runs": {"results": results},
    }) is expected


def test_service_checks_run_in_order():
    names = [task.get("name") for _, _, task in tasks_of(TASKS / "service.yml")]
    order = [
        "Read the worker service drop-ins",
        "Check the worker service drop-in scan passed",
        "List the runtimes the worker service can run",
        "Check the runtimes the worker service can run",
        "Read the local SELinux file context rules",
        "Relabel the worker server runtime",
        "Read the expected label of each worker server runtime",
        "Read the label of each worker server runtime",
        "Check each worker server runtime is labelled bin_t",
        "Run each worker server runtime as a service",
        "Check each worker server runtime runs as a service",
        "Install the worker service unit",
    ]
    positions = [names.index(name) for name in order]
    assert positions == sorted(positions)
    assert len(set(positions)) == len(order)
    tasks = list(tasks_of(TASKS / "service.yml"))
    for module, arguments, task in tasks[
        names.index("Check the runtimes the worker service can run"):
        names.index("Check each worker server runtime is labelled bin_t")
    ]:
        if module not in ("ansible.builtin.command", "ansible.builtin.shell"):
            continue
        argv = arguments["argv"]
        assert argv[0] not in ("{{ item }}", "{{ worker_host_serve_runtime }}"), task.get("name")


def test_service_waits_after_pending_restart():
    module, arguments, task = service_task("Run any pending worker service restart")
    assert module == "ansible.builtin.meta"
    assert arguments == "flush_handlers"
    module, arguments, task = service_task("Wait for the worker server listener")
    assert module == "ansible.builtin.wait_for"
    assert arguments == {
        "host": "127.0.0.1",
        "port": "{{ worker_host_port }}",
        "timeout": 60,
    }
    module, arguments, task = service_task("Read the worker service state")
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == SERVICE_STATE_ARGV
    assert task.get("register") == "worker_host_service_state"
    assert task["changed_when"] is False
    assert not any(
        module == "ansible.builtin.pause"
        for module, _, _ in tasks_of(TASKS / "service.yml")
    )


def test_service_check_changes_nothing():
    tasks = list(tasks_of(TASKS / "service.yml"))
    names = [task.get("name") for _, _, task in tasks]
    for module, arguments, task in tasks[names.index("Wait for the worker server listener"):]:
        assert "notify" not in task, task.get("name")
    reads = [(module, arguments, task) for module, arguments, task in tasks
             if module in ("ansible.builtin.command", "ansible.builtin.shell")]
    assert len(reads) == 12
    cleanup_names = {name for name, _, _ in LOADED_CLEANUP}
    assert {task.get("name") for _, _, task in reads} == {
        "Resolve the worker server runtime",
        "Read the local SELinux file context rules",
        "Remove the old worker server runtime rule",
        "Label the worker server runtime bin_t",
        "Relabel the worker server runtime",
        "Read the expected label of each worker server runtime",
        "Read the label of each worker server runtime",
        "Run each worker server runtime as a service",
        "Read the worker service state",
    } | cleanup_names
    for _, _, task in reads:
        if task.get("name") in cleanup_names:
            assert task["changed_when"].endswith(".rc == 0")
            continue
        if task.get("name") not in (
            "Remove the old worker server runtime rule",
            "Label the worker server runtime bin_t",
            "Relabel the worker server runtime",
        ):
            assert task["changed_when"] is False

def serve_line(runtime, entry):
    return "ORCA_SERVE_RUNTIME " + json.dumps(
        {"kind": "orcad", "runtime": runtime, "entry": entry, "version": "0.1.0"}
    )


def serve_paths(stdout):
    variables = {"worker_host_serve_selection": {"stdout_lines": stdout.splitlines()}}
    _, select_arguments, _ = service_task("Select the worker server runtime line")
    variables["worker_host_serve_lines"] = render_value(
        select_arguments["worker_host_serve_lines"], variables
    )
    _, line_arguments, _ = service_task("Check the selection entry printed one runtime line")
    if not holds(line_arguments["that"], variables):
        return None
    _, read_arguments, _ = service_task("Read the worker server runtime paths")
    for key, value in read_arguments.items():
        try:
            variables[key] = render_value(value, variables)
        except AnsibleError:
            return None
    _, path_arguments, _ = service_task("Check the worker server runtime paths")
    if not holds(path_arguments["that"], variables):
        return None
    return variables["worker_host_serve_runtime"], variables["worker_host_serve_entry"]


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        pytest.param(
            "noise\n" + serve_line(SERVE_RUNTIME, SERVE_ENTRY),
            (SERVE_RUNTIME, SERVE_ENTRY),
            id="valid-line",
        ),
        pytest.param("noise\n", None, id="missing-line"),
        pytest.param(
            serve_line(SERVE_RUNTIME, SERVE_ENTRY)
            + "\n"
            + serve_line(SERVE_RUNTIME, SERVE_ENTRY),
            None,
            id="duplicate-line",
        ),
        pytest.param(
            serve_line("/opt/orca-worker/node", SERVE_ENTRY), None, id="outside-runtime"
        ),
        pytest.param(
            serve_line(SERVE_ARTIFACTS + "../../x/node", SERVE_ENTRY),
            None,
            id="traversal-runtime",
        ),
        pytest.param(
            serve_line("var/lib/orca-worker/orca-serve/orcad-artifacts/x", SERVE_ENTRY),
            None,
            id="relative-runtime",
        ),
        pytest.param(
            serve_line(SERVE_RUNTIME, "/tmp/orcad-server.js"), None, id="outside-entry"
        ),
        pytest.param(
            serve_line(SERVE_ARTIFACTS + "with space/node", SERVE_ENTRY),
            None,
            id="space-in-runtime",
        ),
        pytest.param(
            'ORCA_SERVE_RUNTIME {"kind": "electron", "reason": "x"}',
            None,
            id="electron-fallback",
        ),
    ],
)
def test_service_runtime_path_checks(stdout, expected):
    assert serve_paths(stdout) == expected


def test_service_runtime_check_messages():
    _, line_arguments, _ = service_task("Check the selection entry printed one runtime line")
    _, path_arguments, _ = service_task("Check the worker server runtime paths")
    assert line_arguments["fail_msg"] == SERVE_LINE_FAIL_MSG
    assert path_arguments["fail_msg"] == SERVE_PATH_FAIL_MSG
    assert "journalctl" not in line_arguments["fail_msg"]
    assert "journalctl" not in path_arguments["fail_msg"]


def service_stay_up_assertion():
    for module, arguments, task in tasks_of(TASKS / "service.yml"):
        if task.get("name") == "Check the worker service stays running":
            assert module == "ansible.builtin.assert"
            return arguments
    pytest.fail("no worker service stay-up assertion in service.yml")


def test_service_check_message():
    fail_msg = service_stay_up_assertion()["fail_msg"]
    assert fail_msg == SERVICE_FAIL_MSG
    assert "journalctl -u orca-worker" in fail_msg


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        pytest.param(
            "MainPID=4242\nNRestarts=0\nActiveState=active\nSubState=running",
            True,
            id="healthy",
        ),
        pytest.param(
            "MainPID=0\nNRestarts=0\nActiveState=active\nSubState=running",
            False,
            id="no-main-pid",
        ),
        pytest.param(
            "MainPID=0\nNRestarts=5\nActiveState=failed\nSubState=failed",
            False,
            id="failed-with-restarts",
        ),
        pytest.param(
            "MainPID=0\nNRestarts=0\nActiveState=inactive\nSubState=dead",
            False,
            id="inactive",
        ),
        pytest.param(
            "MainPID=0\nNRestarts=2\nActiveState=activating\nSubState=auto-restart",
            False,
            id="activating-auto-restart",
        ),
        pytest.param(
            "MainPID=4242\nNRestarts=1\nActiveState=active\nSubState=running",
            False,
            id="one-restart",
        ),
        pytest.param(
            "MainPID=4242\nNRestarts=10\nActiveState=active\nSubState=running",
            False,
            id="ten-restarts",
        ),
        pytest.param(
            "MainPID=0042\nNRestarts=0\nActiveState=active\nSubState=running",
            False,
            id="zero-padded-main-pid",
        ),
        pytest.param("", False, id="empty-output"),
    ],
)
def test_service_stays_running(stdout, expected):
    variables = {
        "worker_host_service_state": {
            "stdout": stdout,
            "stdout_lines": stdout.splitlines(),
        }
    }
    assertion = service_stay_up_assertion()
    assert holds(assertion["that"], variables) is expected


def test_every_notify_has_a_handler():
    handlers = {
        task["name"]
        for task in load_yaml(HANDLERS_FILE) or []
        if "name" in task
    }
    used = set()
    for _, _, _, task in role_tasks():
        notify = task.get("notify", [])
        if isinstance(notify, str):
            notify = [notify]
        used.update(notify)
    assert used <= handlers
    assert handlers <= used


def test_second_render_is_identical():
    for template in sorted(TEMPLATES.glob("*")):
        if template.name == "orca-worker.service.j2":
            first, second = render_unit(), render_unit()
        else:
            first = render(template.name)
            second = render(template.name)
        assert first == second
        assert "ansible_managed" not in first
        assert not re.search(r"\b\d{4}-\d{2}-\d{2}\b", first)


# --- ansible/worker.yml -----------------------------------------------------


def worker_plays():
    plays = load_yaml(WORKER_PLAYBOOK)
    assert isinstance(plays, list) and len(plays) == 2
    return plays


def worker_action_assertion():
    for task in worker_plays()[0].get("pre_tasks", []):
        if "ansible.builtin.assert" in task:
            return task["ansible.builtin.assert"]
    pytest.fail("no worker_action assertion")


def test_worker_playbook_accepts_configure():
    assertion = worker_action_assertion()
    for action in ("provision", "start", "destroy", "configure"):
        assert holds(assertion["that"], {"worker_action": action}) is True
    assert holds(assertion["that"], {"worker_action": "bogus"}) is False
    assert holds(assertion["that"], {}) is False


def test_lifecycle_role_skipped_for_configure():
    roles = worker_plays()[0]["roles"]
    assert [role["role"] if isinstance(role, dict) else role for role in roles] == ["worker_vm"]
    when = next(role["when"] for role in roles if isinstance(role, dict))
    assert holds(when, {"worker_action": "configure"}) is False
    assert holds(when, {"worker_action": "provision"}) is True


def test_worker_host_added_at_run_time_outside_pve():
    plays = worker_plays()
    add_hosts = [task["ansible.builtin.add_host"] for task in plays[0].get("tasks", [])
                 if "ansible.builtin.add_host" in task]
    assert len(add_hosts) == 1
    add_host = add_hosts[0]
    assert add_host["name"] == "orca-worker-host"
    assert add_host["groups"] == ["worker_host"]
    assert add_host["ansible_user"] == "admin"
    assert add_host["ansible_host"] == "{{ worker_host_address }}"
    assert "pve" not in str(add_host.get("groups", []))
    assert "pve" not in str(plays[0].get("hosts"))


def test_configure_play_targets_only_worker_host():
    play = worker_plays()[1]
    assert play["name"] == "Configure the worker host"
    assert play["hosts"] == "worker_host"
    assert play["become"] is True
    assert play["gather_facts"] is True
    assert play["roles"] == [{"role": "worker_host"}]
    assert "pve" not in str(play["hosts"])
    for task in play.get("tasks", []) + play.get("pre_tasks", []):
        assert "pve" not in str(task.get("groups", ""))


def test_configure_play_forces_handlers():
    plays = worker_plays()
    play = plays[1]
    assert play["name"] == "Configure the worker host"
    assert play["force_handlers"] is True
    assert "force_handlers" not in plays[0]


# --- ansible/tests/verify_worker.yml ----------------------------------------


VERIFY_CHECKS = [
    "Check the worker can read the Orca runtime",
    "Check the worker service is running",
    "Check the runtimes resolve every shared library",
    "Read the worker service identity",
    "Check the service has no capabilities or new privileges",
    "Check the worker cannot write system paths",
    "Check the worker cannot write the context directory",
    "Check the worker can write its state directory",
    "Check the worker temporary files are private",
    "Check private temporary files are removed with the service",
    "Check the worker cannot reach the LAN",
    "Check the worker can reach public HTTPS",
    "Check the worker has no sudo or Docker",
    "Check the service resource limits",
    "Check refused system calls return an error instead of killing the process",
    "Check the service listens on loopback only",
    "Check IPv6 is disabled",
    "Check SELinux is enforcing",
    "Check runtime files are not group- or other-writable",
    "Check the worker runs the pinned OpenCode",
    "Check the worker reads the pinned OpenCode model",
    "Check the worker git identity",
    "Reboot the worker host",
    "Check the firewall and service after reboot",
]


def verify_tasks():
    tasks = []
    for play in load_yaml(VERIFY_WORKER):
        for key in ("pre_tasks", "tasks", "post_tasks"):
            if key in play:
                tasks.extend(_flatten(play[key]))
    return list(tasks)


def verify_task_named(name):
    for module, arguments, task in verify_tasks():
        if task.get("name") == name:
            return module, arguments, task
    pytest.fail(f"no verify task named {name!r}")


VERIFY_SERVICE_STDOUT_CASES = [
    (
        "MainPID=4242\nNRestarts=0\nActiveState=active\nSubState=running",
        False,
    ),
    (
        "MainPID=0\nNRestarts=0\nActiveState=active\nSubState=running",
        True,
    ),
    (
        "MainPID=0\nNRestarts=5\nActiveState=failed\nSubState=failed",
        True,
    ),
    (
        "MainPID=0\nNRestarts=0\nActiveState=inactive\nSubState=dead",
        True,
    ),
    (
        "MainPID=0\nNRestarts=2\nActiveState=activating\nSubState=auto-restart",
        True,
    ),
    (
        "MainPID=4242\nNRestarts=1\nActiveState=active\nSubState=running",
        False,
    ),
    (
        "MainPID=4242\nNRestarts=10\nActiveState=active\nSubState=running",
        False,
    ),
    (
        "MainPID=0042\nNRestarts=0\nActiveState=active\nSubState=running",
        True,
    ),
    ("", True),
]


def test_verify_checks_worker_can_read_orca_runtime():
    name = "Check the worker can read the Orca runtime"
    module, arguments, task = verify_task_named(name)
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/sbin/runuser",
        "-u",
        "worker",
        "--",
        "/usr/bin/test",
        "{{ item[0] }}",
        "{{ item[1] }}",
    ]
    assert task["loop"] == [
        ["-r", "/opt/orca-worker/orca-{{ worker_host_orca_version }}/resources/app.asar"],
        ["-x", "/opt/orca-worker/orca-{{ worker_host_orca_version }}/orca-ide"],
    ]
    assert render_value(task["loop"]) == [
        ["-r", "/opt/orca-worker/orca-1.4.319/resources/app.asar"],
        ["-x", "/opt/orca-worker/orca-1.4.319/orca-ide"],
    ]
    assert task["register"] == "verify_runtime_read"
    assert task["changed_when"] is False
    assert holds(task["failed_when"], {"verify_runtime_read": {"rc": 0}}) is False
    assert holds(task["failed_when"], {"verify_runtime_read": {"rc": 1}}) is True
    assert load_yaml(VERIFY_WORKER)[1]["tasks"][0]["name"] == name


def test_verify_checks_service_running_before_proc():
    tasks = verify_tasks()
    names = [task.get("name") for _, _, task in tasks]
    module, arguments, task = verify_task_named("Check the worker service is running")
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/systemctl",
        "show",
        "orca-worker",
        "--property=ActiveState",
        "--property=SubState",
        "--property=MainPID",
    ]
    assert task.get("register") == "verify_service_running"
    assert task["changed_when"] is False
    running = names.index("Check the worker service is running")
    for index, (_, checked_arguments, _) in enumerate(tasks):
        text = str(checked_arguments)
        if "/proc/" in text or "--target" in text:
            assert running < index, names[index]
    for stdout, expected in VERIFY_SERVICE_STDOUT_CASES:
        variables = {
            "verify_service_running": {
                "stdout": stdout,
                "stdout_lines": stdout.splitlines(),
            }
        }
        assert holds(task["failed_when"], variables) is expected, stdout


def test_verify_runtimes_resolve_libraries():
    tasks = verify_tasks()
    names = [task.get("name") for _, _, task in tasks]
    module, arguments, task = verify_task_named(
        "Check the runtimes resolve every shared library"
    )
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == ["/usr/bin/ldd", "{{ item }}"]
    assert task["loop"] == [
        "/opt/orca-worker/orca-{{ worker_host_orca_version }}/orca-ide",
        "/opt/orca-worker/bin/node",
        "/opt/orca-worker/bin/opencode",
    ]
    assert render_value(task["loop"]) == [
        "/opt/orca-worker/orca-1.4.319/orca-ide",
        "/opt/orca-worker/bin/node",
        "/opt/orca-worker/bin/opencode",
    ]
    assert task.get("register") == "verify_ldd"
    assert task["changed_when"] is False
    libraries = names.index("Check the runtimes resolve every shared library")
    assert libraries < names.index("Check the service has no capabilities or new privileges")
    cases = [
        ({"rc": 0, "stdout": "\tlibnspr4.so => not found"}, True),
        ({"rc": 1, "stdout": "\tnot a dynamic executable"}, True),
        ({"rc": 0, "stdout": "\tlibc.so.6 => /lib64/libc.so.6 (0x00007f)"}, False),
    ]
    for value, expected in cases:
        assert holds(task["failed_when"], {"verify_ldd": value}) is expected, value


def test_verify_loads_role_vars():
    play = load_yaml(VERIFY_WORKER)[1]
    assert play["vars_files"] == ["../roles/worker_host/vars/main.yml"]
    path = VERIFY_WORKER.parent / play["vars_files"][0]
    assert path.resolve() == VARS_FILE.resolve()


def lan_probe_script():
    _, arguments, _ = verify_task_named("Check the worker cannot reach the LAN")
    argv = arguments["argv"]
    return argv[argv.index("-c") + 1]


def lan_probe_failed_when():
    _, _, task = verify_task_named("Check the worker cannot reach the LAN")
    return task["failed_when"]


def run_lan_probe(address, port, socket_factory=None, script=None) -> int:
    """Run the real LAN probe script and return its exit code.

    With no factory the script runs as an isolated subprocess. With a factory it is
    exec'd in a fresh namespace so the test can control socket.socket; SystemExit
    codes are returned directly and any other exception maps to 1.
    """
    if script is None:
        script = lan_probe_script()
    if socket_factory is None:
        completed = subprocess.run(
            [sys.executable, "-I", "-c", script, address, str(port)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        return completed.returncode
    namespace = {"__name__": "__main__"}
    original_argv, original_socket = sys.argv, socket.socket
    sys.argv = ["-c", address, str(port)]
    socket.socket = socket_factory
    try:
        exec(compile(script, "<lan-probe>", "exec"), namespace)
    except SystemExit as error:
        return 0 if error.code is None else int(error.code)
    except BaseException:
        return 1
    finally:
        sys.argv, socket.socket = original_argv, original_socket
    return 0


def _socket_factory_raising(error_factory):
    class _Socket:
        def settimeout(self, value):
            pass

        def connect(self, address):
            raise error_factory()

    return lambda *args, **kwargs: _Socket()

def _socket_factory_recording(connect_error=None):
    calls = {"timeouts": [], "connects": []}

    class _Socket:
        def settimeout(self, value):
            calls["timeouts"].append(value)

        def connect(self, address):
            calls["connects"].append(address)
            if connect_error is not None:
                raise connect_error()
    return (lambda *args, **kwargs: _Socket()), calls
                    
def test_verify_system_write_probe_skips_private_tmp():
    _, _, task = verify_task_named("Check the worker cannot write system paths")
    assert task["loop"] == ["/etc", "/usr/local", "/opt/orca-worker", "/usr"]
    assert "/var/tmp" not in task["loop"]


def test_verify_private_tmp_probe_is_created_in_the_namespace_only():
    tasks = verify_tasks()
    facts = [arguments for module, arguments, task in tasks
             if module == "ansible.builtin.set_fact"
             and "verify_worker_temp_probe" in arguments]
    assert len(facts) == 1
    probe = facts[0]["verify_worker_temp_probe"]
    assert probe.startswith("/tmp/.verify-worker-private-")
    assert "random" in probe
    module, arguments, task = verify_task_named(
        "Create the private temporary file probe inside the service"
    )
    assert module == "ansible.builtin.command"
    argv = arguments["argv"]
    assert "nsenter" in argv[0]
    for token in ("--target", "--mount", "--setuid", "--setgid", "/usr/bin/touch"):
        assert token in argv, token
    assert "/usr/bin/rm" not in " ".join(argv)
    assert "{{ verify_worker_temp_probe }}" in argv
    assert task["changed_when"] is False


PROBE_LIFECYCLE = [
    "Choose a unique private temporary file probe",
    "Create the private temporary file probe inside the service",
    "Find the private temporary file probe on the host",
    "Check the worker temporary files are private",
    "Restart the worker service to clear private temporary files",
    "Read the worker service identity after the restart",
    "Find the probe after the restart",
    "Check the probe is absent inside the new service namespace",
    "Check private temporary files are removed with the service",
    "Reboot the worker host",
]


def test_verify_private_tmp_lifecycle_is_ordered_before_reboot():
    names = [task.get("name") for _, _, task in verify_tasks()]
    positions = [names.index(name) for name in PROBE_LIFECYCLE]
    assert positions == sorted(positions)
    assert len(set(positions)) == len(PROBE_LIFECYCLE)


def test_verify_probe_find_patterns_name_the_probe():
    for name in (
        "Find the private temporary file probe on the host",
        "Find the probe after the restart",
    ):
        module, arguments, task = verify_task_named(name)
        assert module == "ansible.builtin.command"
        assert arguments["argv"] == [
            "/usr/bin/find",
            "/tmp",
            "-path",
            "/tmp/systemd-private-*-orca-worker.service-*/tmp/"
            "{{ verify_worker_temp_probe | basename }}",
            "-print",
        ]
        assert task["changed_when"] is False


def _private_tmp_assertion(name):
    _, _, task = verify_task_named(name)
    assert "ansible.builtin.assert" in task, name
    return task["ansible.builtin.assert"]["that"]


@pytest.mark.parametrize("before_lines,plain_exists,after_lines,after_rc,accepted", [
    (["/tmp/systemd-private-x/tmp/.verify-worker-private-1"], False, [], 0, True),
    (["/tmp/systemd-private-x/tmp/.verify-worker-private-1",
      "/tmp/systemd-private-y/tmp/.verify-worker-private-1"], False, [], 0, False),
    ([], False, [], 0, False),
    (["/tmp/systemd-private-x/tmp/.verify-worker-private-1"], True, [], 0, False),
    (["/tmp/systemd-private-x/tmp/.verify-worker-private-1"], False, ["a"], 0, False),
    (["/tmp/systemd-private-x/tmp/.verify-worker-private-1"], False, [], 1, False),
])
def test_verify_private_tmp_assertions(before_lines, plain_exists, after_lines,
                                       after_rc, accepted):
    variables = {
        "verify_probe_before": {"stdout_lines": before_lines},
        "verify_probe_plain": {"stat": {"exists": plain_exists}},
        "verify_probe_after": {"stdout_lines": after_lines},
        "verify_probe_namespace_after": {"rc": after_rc},
    }
    before = _private_tmp_assertion("Check the worker temporary files are private")
    after = _private_tmp_assertion(
        "Check private temporary files are removed with the service"
    )
    assert all(holds(condition, variables) for condition in before + after) is accepted


def test_verify_lan_probe_denies_only_timeout_or_refusal():
    _, _, task = verify_task_named("Check the worker cannot reach the LAN")
    expression = task["failed_when"]
    cases = {0: True, 1: True, 10: False, 11: False, 124: True, 126: True, 127: True}
    for rc, failed in cases.items():
        assert holds(expression, {"verify_lan": {"rc": rc}}) is failed, rc


def test_verify_lan_probe_script_is_a_fixed_literal():
    module, arguments, task = verify_task_named("Check the worker cannot reach the LAN")
    assert module == "ansible.builtin.command"
    argv = arguments["argv"]
    script_index = argv.index("-c")
    script = argv[script_index + 1]
    assert "{{" not in script and "{%" not in script
    assert "socket.socket(socket.AF_INET, socket.SOCK_STREAM)" in script
    assert "settimeout(5)" in script
    assert "sys.argv[1]" in script
    assert "int(sys.argv[2])" in script
    assert "socket.timeout" in script
    assert "ConnectionRefusedError" in script
    assert argv[script_index - 4: script_index] == [
        "/usr/bin/timeout", "15", "/usr/bin/python3", "-I",
    ]
    assert argv[script_index + 2:] == ["{{ item[0] }}", "{{ item[1] }}"]
    loop = task["loop"]
    for address in ("verify_worker_gateway", "10.0.0.1", "172.16.0.1",
                    "192.168.0.1", "100.64.0.1", "169.254.169.254"):
        assert address in loop
    assert "product([80, 443])" in loop


def test_lan_probe_script_connected_returns_0():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address, port = listener.getsockname()
        rc = run_lan_probe(address, port)
    finally:
        listener.close()
    assert rc == 0
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is True


def test_lan_probe_script_refused_returns_11():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    address, port = listener.getsockname()
    listener.close()
    rc = run_lan_probe(address, port)
    assert rc == 11
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is False

def test_lan_probe_script_mocked_connect_returns_0():
    factory, calls = _socket_factory_recording()
    rc = run_lan_probe("192.0.2.1", 443, socket_factory=factory)
    assert rc == 0
    assert calls["connects"] == [("192.0.2.1", 443)]
    assert calls["timeouts"] == [5]
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is True

def test_lan_probe_script_mocked_refusal_returns_11():
    factory, calls = _socket_factory_recording(ConnectionRefusedError)
    rc = run_lan_probe("192.0.2.1", 80, socket_factory=factory)
    assert rc == 11
    assert calls["connects"] == [("192.0.2.1", 80)]
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is False
    
def test_lan_probe_script_timeout_returns_10():
    factory = _socket_factory_raising(lambda: socket.timeout("timed out"))
    rc = run_lan_probe("192.0.2.1", 80, socket_factory=factory)
    assert rc == 10
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is False


def test_lan_probe_script_unexpected_error_returns_1():
    factory = _socket_factory_raising(lambda: OSError("network unreachable"))
    rc = run_lan_probe("192.0.2.1", 80, socket_factory=factory)
    assert rc == 1
    assert holds(lan_probe_failed_when(), {"verify_lan": {"rc": rc}}) is True


def test_lan_probe_tests_catch_a_bypass():
    script = lan_probe_script()
    connect = "sock.connect((sys.argv[1], int(sys.argv[2])))"
    assert connect in script
    target = next(line for line in script.splitlines() if connect in line)
    indent = target[: target.index(connect)]
    bypass = script.replace(target, indent + "sys.exit(10)\n" + target, 1)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        address, port = listener.getsockname()
        rc = run_lan_probe(address, port, script=bypass)
    finally:
        listener.close()
    assert rc == 10
    factory, calls = _socket_factory_recording()
    assert run_lan_probe("192.0.2.1", 443, socket_factory=factory, script=bypass) == 10
    assert calls["connects"] == []     


def test_verify_https_requires_exactly_success():
    module, arguments, task = verify_task_named("Check the worker can reach public HTTPS")
    assert module == "ansible.builtin.command"
    assert "https://example.com/" in arguments["argv"]
    assert task["failed_when"] == "verify_https.rc != 0"
    assert holds(task["failed_when"], {"verify_https": {"rc": 0}}) is False
    assert holds(task["failed_when"], {"verify_https": {"rc": 1}}) is True


def test_verify_checks_selinux_before_and_after_reboot():
    tasks = verify_tasks()
    names = [task.get("name") for _, _, task in tasks]
    assert names.index("Check SELinux is enforcing") < names.index("Reboot the worker host")
    module, arguments, task = verify_task_named("Check SELinux is enforcing")
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == ["/usr/sbin/getenforce"]
    assert "Enforcing" in task["failed_when"]
    post = next(arguments for module, arguments, task in tasks
                if task.get("name") == "Check the firewall and service after reboot")
    assert "/usr/sbin/getenforce" in post
    assert "Enforcing" in post


@pytest.mark.parametrize(
    ("line", "fails"),
    [
        ("SystemCallErrorNumber=1", False),
        ("SystemCallErrorNumber=2147483646", True),
        ("SystemCallErrorNumber=13", True),
        ("", True),
    ],
)
def test_verify_refused_system_calls_return_eperm(line, fails):
    module, arguments, task = verify_task_named(
        "Check refused system calls return an error instead of killing the process")
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/systemctl", "show", "orca-worker", "--property=SystemCallErrorNumber"]
    result = {"verify_syscall_error": {"stdout": line, "stdout_lines": line.splitlines()}}
    assert holds(task["failed_when"], result) is fails


def test_verify_loopback_check_uses_sbin_ss():
    module, arguments, task = verify_task_named("Check the service listens on loopback only")
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == ["/usr/sbin/ss", "-H", "-ltnp"]
    assert task["register"] == "verify_listeners"


def _ss_line(address, pid, fd):
    return (
        f'LISTEN 0      511    {address} 0.0.0.0:* '
        f'users:(("MainThread",pid={pid},fd={fd}))'
    )


LOOPBACK_SSHD = [
    'LISTEN 0      128      0.0.0.0:22    0.0.0.0:* users:(("sshd",pid=1155,fd=7))',
    'LISTEN 0      128         [::]:22       [::]:* users:(("sshd",pid=1155,fd=8))',
]

OWNER_OUTPUT = [
    _ss_line("127.0.0.1:43207", 60137, 31),
    _ss_line("127.0.0.1:6792 ", 60137, 34),
] + LOOPBACK_SSHD

VERIFY_LOOPBACK_CASES = [
    pytest.param(OWNER_OUTPUT, False, id="owner_output"),
    pytest.param(
        [_ss_line("127.0.0.1:6792", 60137, 34)] + LOOPBACK_SSHD,
        False,
        id="only_6792",
    ),
    pytest.param(
        [_ss_line("0.0.0.0:6792", 60137, 34)] + LOOPBACK_SSHD,
        True,
        id="any_6792",
    ),
    pytest.param(
        [
            _ss_line("127.0.0.1:6792", 60137, 34),
            _ss_line("0.0.0.0:43207", 60137, 31),
        ] + LOOPBACK_SSHD,
        True,
        id="extra_any_ipv4",
    ),
    pytest.param(
        [
            _ss_line("127.0.0.1:6792", 60137, 34),
            'LISTEN 0      511    [::]:43207 [::]:* '
            'users:(("MainThread",pid=60137,fd=35))',
        ] + LOOPBACK_SSHD,
        True,
        id="extra_any_ipv6",
    ),
    pytest.param(
        [_ss_line("127.0.0.1:43207", 60137, 31)] + LOOPBACK_SSHD,
        True,
        id="no_6792",
    ),
    pytest.param(LOOPBACK_SSHD, True, id="no_worker_line"),
    pytest.param(
        OWNER_OUTPUT + [_ss_line("0.0.0.0:8080", 6013, 5)],
        False,
        id="other_pid_prefix",
    ),
    pytest.param(
        [
            _ss_line("127.0.0.1:6792", 60137, 34),
            _ss_line("127.0.0.1:6792", 60137, 40),
        ] + LOOPBACK_SSHD,
        True,
        id="two_6792",
    ),
    pytest.param(
        [_ss_line("127.0.0.1:67920", 60137, 34)] + LOOPBACK_SSHD,
        True,
        id="port_prefix",
    ),
]


@pytest.mark.parametrize(("lines", "fails"), VERIFY_LOOPBACK_CASES)
def test_verify_loopback_listener_rule(lines, fails):
    _, _, task = verify_task_named("Check the service listens on loopback only")
    variables = {
        "verify_identity": {"stdout_lines": ["60137", "990", "990"]},
        "verify_listeners": {"stdout_lines": lines},
    }
    assert holds(task["failed_when"], variables) is fails


def test_verify_loopback_rule_matches_pid_with_comma():
    _, _, task = verify_task_named("Check the service listens on loopback only")
    assert "~ ','" in task["failed_when"]


def test_verify_has_no_usr_bin_ss_or_getenforce():
    text = VERIFY_WORKER.read_text()
    assert "/usr/bin/ss" not in text
    assert "/usr/bin/getenforce" not in text


def test_verify_runtime_files_are_not_group_or_other_writable():
    module, arguments, task = verify_task_named(
        "Check runtime files are not group- or other-writable"
    )
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/find",
        "/opt/orca-worker",
        "-xdev",
        "!",
        "-type",
        "l",
        "-perm",
        "/022",
        "-print",
    ]
    assert task["changed_when"] is False
    expression = task["failed_when"]
    assert holds(expression, {"verify_runtime_modes": {"stdout": ""}}) is False
    assert holds(
        expression, {"verify_runtime_modes": {"stdout": "/opt/orca-worker/x\n"}}
    ) is True


def test_verify_runtime_config_checks():
    sections = unit_sections(render_unit())
    environment = unit_values(sections, "Service", "Environment")
    keys = (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "GIT_CONFIG_GLOBAL",
        "PATH",
    )
    assignments = []
    for key in keys:
        matches = [value for value in environment if value.startswith(key + "=")]
        assert len(matches) == 1, key
        assignments.append(matches[0])
    prefix = [
        "/usr/bin/nsenter",
        "--target",
        "{{ verify_identity.stdout_lines[0] | trim }}",
        "--mount",
        "--setuid",
        "{{ verify_identity.stdout_lines[1] | trim }}",
        "--setgid",
        "{{ verify_identity.stdout_lines[2] | trim }}",
    ]

    def argv_and_task(name, register):
        module, arguments, task = verify_task_named(name)
        assert module == "ansible.builtin.command"
        assert task["changed_when"] is False
        assert task.get("register") == register
        return arguments["argv"], task

    opencode, _ = argv_and_task(
        "Check the worker runs the pinned OpenCode", "verify_opencode2"
    )
    assert opencode[:8] == prefix
    assert opencode[8:10] == ["/usr/bin/env", "-i"]
    assert opencode[10:17] == assignments
    assert opencode[17:] == ["opencode2", "--version"]

    git, _ = argv_and_task("Check the worker git identity", "verify_git_identity")
    assert git[:8] == prefix
    assert git[8:10] == ["/usr/bin/env", "-i"]
    assert git[10:17] == assignments
    assert git[17:] == ["/usr/bin/git", "config", "--global", "user.email"]

    model, _ = argv_and_task(
        "Check the worker reads the pinned OpenCode model", "verify_opencode_model"
    )
    assert model[:8] == prefix
    assert model[8:11] == ["/usr/bin/python3", "-I", "-c"]
    assert len(model) == 13
    script = model[11]
    assert "{{" not in script and "{%" not in script
    assert "json.load(open(sys.argv[1]))['model']" in script
    assert "print(" in script
    assert model[12] == "/var/lib/orca-worker/config/opencode/opencode.json"

    cases = {
        "Check the worker runs the pinned OpenCode": [
            ("verify_opencode2", {"rc": 0, "stdout": "2.1.4"}, False),
            ("verify_opencode2", {"rc": 0, "stdout": "2.1.3"}, True),
            ("verify_opencode2", {"rc": 127, "stdout": ""}, True),
        ],
        "Check the worker reads the pinned OpenCode model": [
            ("verify_opencode_model",
             {"rc": 0, "stdout": "opencode-go/deepseek-v4.1-flash\n"},
             False),
            ("verify_opencode_model", {"rc": 0, "stdout": "opencode/big-pickle"}, True),
            ("verify_opencode_model", {"rc": 0, "stdout": "openrouter/other"}, True),
            ("verify_opencode_model",
             {"rc": 0, "stdout": "opencode-go/deepseek-v4.1-flash-1017"},
             True),
            ("verify_opencode_model", {"rc": 1, "stdout": ""}, True),
        ],
        "Check the worker git identity": [
            ("verify_git_identity", {"rc": 0, "stdout": "d3-worker@d3hl.invalid\n"}, False),
            ("verify_git_identity", {"rc": 0, "stdout": "someone@example.test"}, True),
            ("verify_git_identity", {"rc": 1, "stdout": ""}, True),
        ],
    }
    for name, checks in cases.items():
        _, _, task = verify_task_named(name)
        for register, value, expected in checks:
            assert holds(task["failed_when"], {register: value}) is expected, (name, value)


def test_verify_has_every_check_in_order():
    names = [task.get("name") for _, _, task in verify_tasks()]
    positions = [names.index(name) for name in VERIFY_CHECKS]
    assert positions == sorted(positions)
    assert len(set(positions)) == len(VERIFY_CHECKS)


def test_verify_reboots_then_rechecks():
    tasks = verify_tasks()
    names = [task.get("name") for _, _, task in tasks]
    reboot = names.index("Reboot the worker host")
    recheck = names.index("Check the firewall and service after reboot")
    assert reboot < recheck
    assert any(module == "ansible.builtin.reboot" for module, _, task in tasks if task.get("name") == "Reboot the worker host")
    assert recheck == len(names) - 1


def test_verify_waits_for_service_port_after_reboot():
    tasks = verify_tasks()
    names = [task.get("name") for _, _, task in tasks]
    wait = names.index("Wait for the worker service port after reboot")
    assert names[wait - 1] == "Reboot the worker host"
    assert names[wait + 1] == "Check the firewall and service after reboot"
    module, arguments, _ = tasks[wait]
    assert module == "ansible.builtin.wait_for"
    assert arguments == {"host": "127.0.0.1", "port": "{{ worker_host_port }}", "timeout": 120}


def test_verify_checks_run_inside_the_service():
    write_checks = {
        "Check the worker cannot write system paths",
        "Check the worker cannot write the context directory",
        "Check the worker can write its state directory",
        "Check the worker runs the pinned OpenCode",
        "Check the worker reads the pinned OpenCode model",
        "Check the worker git identity",
    }
    lan_checks = {"Check the worker cannot reach the LAN"}
    for module, arguments, task in verify_tasks():
        if task.get("name") not in write_checks | lan_checks:
            continue
        assert module in ("ansible.builtin.command", "ansible.builtin.shell")
        argv = arguments.get("argv") if isinstance(arguments, dict) else None
        assert argv, task["name"]
        assert "nsenter" in argv[0]
        assert "--target" in argv and "--setuid" in argv


def test_verify_changes_nothing():
    for module, _, task in verify_tasks():
        if module in ("ansible.builtin.command", "ansible.builtin.shell"):
            assert task.get("changed_when") is False, task.get("name")


def test_verify_targets_only_worker_host():
    plays = load_yaml(VERIFY_WORKER)
    assert plays[1]["hosts"] == "worker_host"
    text = VERIFY_WORKER.read_text()
    assert "vault" not in text
    assert "config/ssh" not in text
    assert "hosts: pve" not in text
    assert "groups: [pve]" not in text


# --- documentation ----------------------------------------------------------


def test_docs_cover_runtime_tree_modes():
    section = docs_section()
    for text in (
        "0700",
        "go-w,go+rX",
        "readable and traversable",
        "writable only by root",
        "runuser",
        "app.asar",
        "fails first when `worker` cannot read the Orca runtime",
    ):
        assert text in section, text


def test_docs_cover_electron_libraries_and_stay_up_checks():
    section = docs_section()
    for text in (
        "GenericCloud",
        "shared libraries",
        "orca-ide",
        "ELECTRON_RUN_AS_NODE",
        "journalctl -u orca-worker",
        "ldd",
    ):
        assert text in section, text


def test_docs_cover_refused_system_calls():
    assert "SystemCallErrorNumber=EPERM" in docs_section()


def test_docs_cover_server_runtime():
    section = docs_section()
    for text in ("ORCA_SERVE_RUNTIME", "orcad-server.js", "127.0.0.1:6792", "waits for"):
        assert text in section, text
    assert "waits a few seconds" not in section


def test_docs_cover_server_runtime_label():
    section = docs_section()
    for text in (
        "bin_t",
        "var_lib_t",
        "203/EXEC",
        "restorecon -R",
        "systemd-run",
        "policycoreutils-python-utils",
        "orcad-artifacts/<platform>/runtimes/<node>/bin",
        "orca-server-<version>-<platform>/runtimes/<node>/bin",
        "orca-worker.service.d",
        "[Service]",
        "carriage return",
        "backslash",
        "regular file",
        "matchpathcon",
        "NoNewPrivileges=yes",
        "in this order",
    ):
        assert text in section, text


def test_docs_cover_configure_and_live_check():
    section = docs_section()
    assert "worker_action=configure" in section
    assert "ansible/worker.yml" in section
    assert "ansible/tests/verify_worker.yml" in section
    assert "WORKER_COORDINATOR_IPV4=192.0.2.10" in section
    assert "WORKER_NTP_IPV4=192.0.2.123" in section
    assert "WORKER_SITE_PREFIXES=203.0.113.0/24" in section
    assert "WORKER_NAMESERVER" in section


ADMIN_KEY_EXAMPLE = "~/.ssh/worker_admin_example"


def test_docs_cover_admin_ssh_key():
    section = docs_section()
    for text in (
        "--private-key",
        "/etc/ssh/authorized_keys/admin",
        "AuthorizedKeysFile /etc/ssh/authorized_keys/%u",
        "WORKER_SSH_KEY",
        "ssh-agent",
        "ssh-add " + ADMIN_KEY_EXAMPLE,
        "cloud-init",
    ):
        assert text in section, text
    commands = [
        block
        for block in re.findall(r"```sh\n(.*?)```", section, re.S)
        if "worker_action=configure" in block or "ansible/tests/verify_worker.yml" in block
    ]
    assert len(commands) == 2
    for block in commands:
        assert "--private-key " + ADMIN_KEY_EXAMPLE in block


def test_docs_cover_worker_runtime_config():
    section = docs_section()
    for text in (
        "/opt/orca-worker/bin/opencode2",
        "/var/lib/orca-worker/config/opencode/opencode.json",
        "opencode-go/deepseek-v4.1-flash",
        "/var/lib/orca-worker/config/git/config",
        "d3-worker@d3hl.invalid",
        "OpenCode Go service account key",
        "`opencode2 auth login`",
        "as `worker`",
    ):
        assert text in section, text
    assert not re.search(r"OpenCode Go service account key[^.]*(in|from) the role", section)
    assert "openrouter" not in section.lower()
    assert "after the first `worker_action=configure` run" in section
    assert not re.search(r"before\s+`worker_action=configure`", section)
    prefix = (
        "sudo -u worker /usr/bin/env -C /var/lib/orca-worker -i HOME=/var/lib/orca-worker "
        "XDG_CONFIG_HOME=/var/lib/orca-worker/config XDG_DATA_HOME=/var/lib/orca-worker/data "
        "XDG_CACHE_HOME=/var/lib/orca-worker/cache XDG_STATE_HOME=/var/lib/orca-worker/state "
        "PATH=/opt/orca-worker/bin:/usr/bin opencode2 "
    )
    commands = [
        " ".join(block.replace("\\\n", " ").split())
        for block in re.findall(r"```sh\n(.*?)```", section, re.S)
        if "opencode2 " in block
    ]
    assert commands == [prefix + "auth login", prefix + "models | grep -cx 'opencode-go/deepseek-v4.1-flash'"]
    assert "greater than zero" not in section
    assert "'^opencode-go/'" not in section
    host_files = section[section.index("### Host files"):section.index("### Service")]
    assert "Resume tasks only when this check prints `1`" in host_files
    switch = section[section.index("### Live check and updates"):section.index("### Not proven here")]
    steps = (
        "already-active worker",
        "Hold task dispatch through the switch",
        "store the new key with the",
        "only then rerun `worker_action=configure`",
        "Resume tasks only after the `opencode2 models` check",
        "prints `1`",
    )
    for text in steps:
        assert text in switch, text
    positions = [switch.index(text) for text in steps]
    assert positions == sorted(positions)


def test_docs_do_not_claim_selinux_confinement():
    section = docs_section()
    assert "SELinux does not confine the worker" in section
    assert not re.search(r"SELinux (confines|sandboxes|restricts) the worker", section)


def test_docs_cover_courier_fetch_by_full_sha():
    section = docs_section()
    assert "git fetch courier@" in section
    assert "git cat-file -e" in section
    assert "full 40-character commit SHA" in section
    assert "never a branch name" in section


def test_docs_cover_host_key_pinning_and_replacement():
    section = docs_section()
    assert section.count("ssh-keyscan -t ed25519 192.0.2.20") == 1
    assert "ssh-keyscan -t ed25519 192.0.2.20 > worker-hostkey.scan" in section
    assert "ssh-keygen -lf worker-hostkey.scan" in section
    assert "worker-hostkey.scan >> ~/.ssh/known_hosts" in section
    assert "Host orca-worker-host" in section
    assert "HostName 192.0.2.20" in section
    assert "HostKeyAlias orca-worker-host" in section
    assert "StrictHostKeyChecking yes" in section
    assert "git fetch courier@orca-worker-host:" in section
    assert "git fetch courier@192.0.2.20:" not in section
    assert "admin@orca-worker-host" in section
    assert "ssh-keygen -R orca-worker-host" in section
    assert "fingerprint" in section.lower()


def test_docs_cover_admin_sudo_rule():
    section = docs_section()
    assert "/etc/sudoers.d/90-cloud-init-users" in section
    assert "admin ALL=(ALL) NOPASSWD:ALL" in section
    assert "passwordless sudo" in section
    assert "`adm`" in section
    assert "`systemd-journal`" in section
    assert "wheel member" not in section


def test_docs_use_fictional_addresses():
    section = docs_section()
    allowed = [
        ipaddress.ip_network("192.0.2.0/24"),
        ipaddress.ip_network("198.51.100.0/24"),
        ipaddress.ip_network("203.0.113.0/24"),
    ]
    allowed += [ipaddress.ip_network(range_) for range_ in FIXED_RANGES]
    for literal in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", section):
        address = ipaddress.ip_address(literal)
        assert address == ipaddress.ip_address("127.0.0.1") or any(
            address in network for network in allowed
        ), literal
