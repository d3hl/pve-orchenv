"""The openbot_host role, openbot playbook and verify playbook exercised offline.

Templates are rendered with ansible-core's own Templar, task and playbook files are
loaded as YAML, and every behaviour is checked against fictional values only.
"""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import re
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

REPO = Path(__file__).resolve().parents[3]
ANSIBLE = REPO / "ansible"
ROLE = ANSIBLE / "roles" / "openbot_host"
TEMPLATES = ROLE / "templates"
TASKS = ROLE / "tasks"
VARS_FILE = ROLE / "vars" / "main.yml"
DEFAULTS_FILE = ROLE / "defaults" / "main.yml"
HANDLERS_FILE = ROLE / "handlers" / "main.yml"
OPENBOT_PLAYBOOK = ANSIBLE / "openbot.yml"
VERIFY_OPENBOT = ANSIBLE / "tests" / "verify_openbot.yml"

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
    "ansible_facts": {
        "distribution": "Ubuntu",
        "distribution_version": "24.04",
        "getent_passwd": {
            "admin": ["x", "1000", "1000", "", "/home/admin", "/bin/bash"],
        },
    },
    "openbot_host_version": "0.95.0",
    "openbot_host_appimage_sha256": "0123456789abcdef" * 4,
    "openbot_host_auth_api_url": "https://accounts.example.test",
    "openbot_host_signal_url": "wss://signal.example.test/ws",
    "openbot_host_dns_ipv4": "192.0.2.53",
    "openbot_host_ntp_ipv4": "192.0.2.123",
    "openbot_host_admin_ipv4": "192.0.2.10",
    "openbot_host_admin_user": "admin",
    "openbot_host_never_allow": ["192.0.2.30", "192.0.2.31"],
    "openbot_host_lan_allow": [],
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

DEPLOY_KEY_PATH = "/etc/openbot-handoff-vault/deploy_key"
GITHUB_HOST = "[ssh.github.com]:443"
GITHUB_HOST_PUBLIC_KEY = (
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)
GITHUB_HOST_FINGERPRINT = (
    "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"
)
GITHUB_HOST_FINGERPRINT_LINE = (
    f"{GITHUB_HOST} ED25519 {GITHUB_HOST_FINGERPRINT}"
)

BAD_AUTH_URLS = [
    MISSING,
    "",
    "http://accounts.example.test",
    "https://accounts.example.test/",
    "https://accounts.example.test/api",
    "https://accounts.example.test?x=1",
    "https://user@accounts.example.test",
    "wss://accounts.example.test",
    "https://accounts example.test",
    "https://-accounts.example.test",
]

BAD_SIGNAL_URLS = [
    MISSING,
    "",
    "ws://signal.example.test/ws",
    "https://signal.example.test/ws",
    "wss://signal.example.test/ws?x=1",
    "wss://signal.example.test/w s",
    "wss://signal.example.test/%h",
    'wss://signal.example.test/"',
    "wss://signal.example.test/ws\nX=1",
    "wss://signal.example.test/ws\n",
]

BAD_ADDRESS_VALUES = [
    MISSING,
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
]

BAD_NEVER_ALLOW_VALUES = [
    MISSING,
    [],
    "192.0.2.30",
    ["192.0.2.0/24"],
    ["x"],
    ["192.0.2.30 "],
    ["0.0.0.0"],
    ["127.0.0.1"],
    ["192.0.2.30", "192.0.2.30"],
]

BAD_ALLOWLIST_ENTRIES = [
    "198.51.100.20",
    "198.51.100.0/24",
    "198.51.100.0/24:443",
    "198.51.100.20-198.51.100.30:443",
    "198.51.100.20:80-90",
    "198.51.100.20:0",
    "198.51.100.20:65536",
    "198.51.100.20:",
    ":443",
    "allowed.example.test:443",
    "198.51.100.256:443",
    " 198.51.100.20:443",
    "198.51.100.20:443 ",
    "198.51.100.20:0443",
    "0.0.0.0:443",
    "127.0.0.1:443",
    "192.0.2.30:22",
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


def tasks_of(path):
    """Flatten blocks and their rescue/always tasks; yield (module, arguments, task)."""
    yield from _flatten(load_yaml(path) or [])


def role_tasks():
    for path in sorted(TASKS.glob("*.yml")):
        for module, arguments, task in tasks_of(path):
            yield path, module, arguments, task


def _trusted(value):
    if isinstance(value, str):
        return trust_as_template(value)
    if isinstance(value, list):
        return [_trusted(item) for item in value]
    if isinstance(value, dict):
        return {key: _trusted(item) for key, item in value.items()}
    return value


def templar(variables):
    values = {
        key: _trusted(value)
        for key, value in (load_yaml(VARS_FILE) or {}).items()
    }
    values.update(FICTIONAL)
    values.update(variables or {})
    values = {key: value for key, value in values.items() if value is not MISSING}
    return Templar(loader=DataLoader(), variables=values)


def render_text(text, variables=None):
    return templar(variables).template(trust_as_template(text))


def render(template_name, variables=None):
    return render_text((TEMPLATES / template_name).read_text(), variables)


def render_value(value, variables=None):
    if isinstance(value, str):
        return render_text(value, variables)
    if isinstance(value, list):
        return [render_value(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: render_value(item, variables) for key, item in value.items()}
    return value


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
    return all(
        holds(assertion["that"], variables)
        for assertion in asserts_of(TASKS / "validate.yml")
    )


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


def set_elements(text, name):
    block = re.search(rf"set {re.escape(name)} \{{(.*?)\n\s*\}}", text, re.S)
    assert block is not None, f"no set {name}"
    elements = re.search(r"elements = \{(.*?)\}", block.group(1), re.S)
    assert elements is not None, f"no elements in set {name}"
    return [item.strip() for item in elements.group(1).split(",") if item.strip()]


def non_comment_lines(text):
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def ssh_key_fingerprint(public_key_base64):
    digest = hashlib.sha256(base64.b64decode(public_key_base64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def update_request_check_fails(failed_when, register_name, item, lines, rc=0) -> bool:
    return holds(
        failed_when,
        {
            "item": item,
            register_name: {"rc": rc, "stdout_lines": lines},
        },
    )


def update_request_unit_violations(tasks) -> list[str]:
    violations = []
    for module, arguments, task in tasks:
        mentions = "openbot-update-request" in str(arguments) or (
            "openbot-update-request" in str(task.get("loop"))
        )
        if not mentions:
            continue
        name = task.get("name")
        if isinstance(arguments, dict):
            if "masked" in arguments:
                violations.append(f"{name!r} sets masked")
            if arguments.get("state") == "absent":
                violations.append(f"{name!r} sets state absent")
            if module == "ansible.builtin.command":
                for item in arguments.get("argv") or []:
                    if isinstance(item, str) and (item == "rm" or "mask" in item):
                        violations.append(f"{name!r} runs command argument {item!r}")
    return violations


UPDATE_REQUEST_CHECK_PASS_CASES = [
    (
        "openbot-update-request.path",
        [
            "ActiveState=inactive",
            "DropInPaths=/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf",
        ],
        0,
    ),
    (
        "openbot-update-request.service",
        [
            "ActiveState=inactive",
            "DropInPaths=/etc/systemd/system/openbot-update-request.service.d/50-openbot-host.conf",
        ],
        0,
    ),
    (
        "openbot-update-request.path",
        [
            "ActiveState=inactive",
            "DropInPaths=/usr/lib/systemd/system/openbot-update-request.path.d/10-vendor.conf "
            "/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf",
        ],
        0,
    ),
]

UPDATE_REQUEST_CHECK_FAIL_CASES = [
    (
        "openbot-update-request.path",
        [
            "ActiveState=active",
            "DropInPaths=/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf",
        ],
        0,
    ),
    (
        "openbot-update-request.path",
        [
            "ActiveState=activating",
            "DropInPaths=/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf",
        ],
        0,
    ),
    (
        "openbot-update-request.path",
        [
            "DropInPaths=/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf"
        ],
        0,
    ),
    ("openbot-update-request.path", ["ActiveState=inactive", "DropInPaths="], 0),
    ("openbot-update-request.path", ["ActiveState=inactive"], 0),
    (
        "openbot-update-request.path",
        [
            "ActiveState=inactive",
            "DropInPaths=/etc/systemd/system/openbot-update-request.service.d/50-openbot-host.conf",
        ],
        0,
    ),
    (
        "openbot-update-request.path",
        [
            "ActiveState=inactive",
            "DropInPaths=/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf",
        ],
        1,
    ),
]


def task_in(path, name):
    for module, arguments, task in tasks_of(path):
        if task.get("name") == name:
            return module, arguments, task
    pytest.fail(f"no task named {name!r} in {path}")


def play_tasks(playbook, play_name):
    for play in load_yaml(playbook):
        if play.get("name") == play_name:
            return play
    pytest.fail(f"no play named {play_name!r} in {playbook}")


# --- step 1: defaults, vars and release paths -------------------------------


def test_defaults_read_openbot_env():
    defaults = load_yaml(DEFAULTS_FILE)
    assert defaults["openbot_host_env_file"] == "{{ playbook_dir }}/../config/openbot.env"
    mapping = {
        "openbot_host_version": "OPENBOT_VERSION",
        "openbot_host_appimage_sha256": "OPENBOT_APPIMAGE_SHA256",
        "openbot_host_auth_api_url": "OPENBOT_AUTH_API_URL",
        "openbot_host_signal_url": "OPENBOT_SIGNAL_URL",
        "openbot_host_dns_ipv4": "OPENBOT_NAMESERVER",
        "openbot_host_ntp_ipv4": "OPENBOT_NTP_IPV4",
        "openbot_host_admin_ipv4": "OPENBOT_ADMIN_IPV4",
        "openbot_host_admin_user": "OPENBOT_CI_USER",
        "openbot_host_never_allow": "OPENBOT_NEVER_ALLOW",
        "openbot_host_lan_allow": "OPENBOT_LAN_ALLOW",
    }
    for variable, env_key in mapping.items():
        value = defaults[variable]
        assert "lookup('ansible.builtin.ini'" in value
        assert f"'{env_key} type=properties file=' ~ openbot_host_env_file" in value
    for variable in ("openbot_host_never_allow", "openbot_host_lan_allow"):
        value = defaults[variable]
        assert "split(',')" in value
        assert "map('trim')" in value
        assert "reject('equalto', '')" in value


def test_defaults_parse_lists(tmp_path):
    env_file = tmp_path / "openbot.env"
    env_file.write_text(
        "OPENBOT_NEVER_ALLOW= 192.0.2.30, 192.0.2.31\n"
        "OPENBOT_LAN_ALLOW=198.51.100.20:8443\n"
    )
    defaults = load_yaml(DEFAULTS_FILE)
    variables = {"openbot_host_env_file": str(env_file)}
    assert render_text(defaults["openbot_host_never_allow"], variables) == [
        "192.0.2.30",
        "192.0.2.31",
    ]
    assert render_text(defaults["openbot_host_lan_allow"], variables) == [
        "198.51.100.20:8443"
    ]

    env_file2 = tmp_path / "openbot-empty.env"
    env_file2.write_text("OPENBOT_NEVER_ALLOW=192.0.2.30\n")
    assert render_text(
        defaults["openbot_host_lan_allow"], {"openbot_host_env_file": str(env_file2)}
    ) == []


def test_release_paths_render():
    assert render_text("{{ openbot_host_appimage_url }}") == (
        "https://github.com/openbot-hub/openbot/releases/download/v0.95.0/"
        "OpenBot-0.95.0-x86_64.AppImage"
    )
    assert render_text("{{ openbot_host_setup_script }}") == (
        "/var/cache/openbot-host/"
        + "0123456789abcdef" * 4
        + "/squashfs-root/resources/hosting/openbot-server-setup"
    )


def test_allow_pattern_ports():
    pattern = load_yaml(VARS_FILE)["openbot_host_allow_pattern"]
    assert re.fullmatch(pattern, "198.51.100.20:1")
    assert re.fullmatch(pattern, "198.51.100.20:65535")
    for bad in ("198.51.100.20:0", ":65536", "198.51.100.20:0443"):
        assert not re.fullmatch(pattern, bad), bad


# --- step 2: validation -----------------------------------------------------


def test_validate_accepts_fictional_values():
    assert validate_allows(FICTIONAL) is True


def test_validate_accepts_more_forms():
    for signal in (
        "wss://signal.example.test",
        "wss://signal.example.test:8443/ws/v1",
    ):
        variables = dict(FICTIONAL)
        variables.update(
            {
                "openbot_host_auth_api_url": "https://accounts.example.test:8443",
                "openbot_host_signal_url": signal,
                "openbot_host_lan_allow": [
                    "198.51.100.20:8443",
                    "198.51.100.21:22",
                ],
            }
        )
        assert validate_allows(variables) is True, signal


@pytest.mark.parametrize(
    "distribution,version",
    [("Debian", "13"), ("Ubuntu", "22.04")],
)
def test_distribution_must_be_ubuntu_2404(distribution, version):
    variables = dict(FICTIONAL)
    variables["ansible_facts"] = {
        "distribution": distribution,
        "distribution_version": version,
    }
    assert validate_allows(variables) is False


def test_bad_release_pin_is_refused():
    for value in (MISSING, "", "latest", "v0.95.0", "0.95", "0.95.0-beta"):
        variables = dict(FICTIONAL)
        variables["openbot_host_version"] = value
        assert validate_allows(variables) is False, value
    for value in (MISSING, "", "A" * 64, "a" * 63, "a" * 65):
        variables = dict(FICTIONAL)
        variables["openbot_host_appimage_sha256"] = value
        assert validate_allows(variables) is False, value


def test_bad_auth_url_is_refused():
    for value in BAD_AUTH_URLS:
        variables = dict(FICTIONAL)
        variables["openbot_host_auth_api_url"] = value
        assert validate_allows(variables) is False, value


def test_bad_signal_url_is_refused():
    for value in BAD_SIGNAL_URLS:
        variables = dict(FICTIONAL)
        variables["openbot_host_signal_url"] = value
        assert validate_allows(variables) is False, value


@pytest.mark.parametrize(
    "variable",
    ["openbot_host_dns_ipv4", "openbot_host_ntp_ipv4", "openbot_host_admin_ipv4"],
)
@pytest.mark.parametrize("value", BAD_ADDRESS_VALUES)
def test_bad_address_is_refused(variable, value):
    variables = dict(FICTIONAL)
    variables[variable] = value
    assert validate_allows(variables) is False, value


def test_bad_admin_user_is_refused():
    for value in (MISSING, "", "root", "openbotd", "Admin", "ad min", "admin\n"):
        variables = dict(FICTIONAL)
        variables["openbot_host_admin_user"] = value
        assert validate_allows(variables) is False, value


def test_bad_never_allow_is_refused():
    for value in BAD_NEVER_ALLOW_VALUES:
        variables = dict(FICTIONAL)
        variables["openbot_host_never_allow"] = value
        assert validate_allows(variables) is False, value


def test_bad_allowlist_entry_is_refused():
    for entry in BAD_ALLOWLIST_ENTRIES:
        variables = dict(FICTIONAL)
        variables["openbot_host_lan_allow"] = [entry]
        assert validate_allows(variables) is False, entry
    variables = dict(FICTIONAL)
    variables["openbot_host_lan_allow"] = "198.51.100.20:8443"
    assert validate_allows(variables) is False
    variables = dict(FICTIONAL)
    variables["openbot_host_lan_allow"] = [
        "198.51.100.20:8443",
        "198.51.100.20:8443",
    ]
    assert validate_allows(variables) is False


# --- step 3: packages, account, ssh and time --------------------------------


def test_packages_are_exact():
    tasks = list(tasks_of(TASKS / "packages.yml"))
    assert len(tasks) == 1
    module, arguments, _ = tasks[0]
    assert module == "ansible.builtin.apt"
    assert arguments["name"] == ["nftables", "chrony", "curl"]
    assert arguments["state"] == "present"
    assert arguments["update_cache"] is True
    assert arguments["cache_valid_time"] == 3600
    paths = sorted(path for path in ROLE.rglob("*") if path.is_file())
    paths += [OPENBOT_PLAYBOOK, VERIFY_OPENBOT]
    for path in paths:
        text = path.read_text().lower()
        for word in ("docker", "podman", "containerd"):
            assert word not in text, f"{word} in {path}"


def test_service_account():
    users = [
        (arguments, task)
        for module, arguments, task in tasks_of(TASKS / "accounts.yml")
        if module == "ansible.builtin.user"
    ]
    assert len(users) == 1
    arguments, _ = users[0]
    assert arguments["name"] == "{{ openbot_host_service_user }}"
    assert arguments["system"] is True
    assert arguments["shell"] == "/bin/bash"
    assert arguments["home"] == "/var/lib/openbotd"
    assert arguments["create_home"] is True
    assert arguments["groups"] == ""
    assert arguments["append"] is False
    assert arguments["password_lock"] is True


def test_no_sudo_rule_for_service_user():
    for path, module, arguments, task in role_tasks():
        if isinstance(arguments, dict):
            for key in ("dest", "path"):
                if key in arguments and isinstance(arguments[key], str):
                    assert not arguments[key].startswith("/etc/sudoers"), (path, task)
    for path in sorted(ROLE.rglob("*")):
        if path.is_file():
            assert "NOPASSWD" not in path.read_text(), path


def test_sshd_settings():
    lines = non_comment_lines(render("sshd-openbot-host.conf.j2"))
    assert lines == [
        "PermitRootLogin no",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PubkeyAuthentication yes",
        "AllowUsers admin",
        "AllowAgentForwarding no",
        "AllowTcpForwarding no",
        "X11Forwarding no",
        "PermitTunnel no",
        "GatewayPorts no",
    ]


def test_sshd_checked_before_reload():
    tasks = list(tasks_of(TASKS / "ssh.yml"))
    assert len(tasks) == 2
    module, arguments, task = tasks[0]
    assert module == "ansible.builtin.template"
    assert arguments["src"] == "sshd-openbot-host.conf.j2"
    assert arguments["dest"] == "/etc/ssh/sshd_config.d/10-openbot-host.conf"
    assert arguments["owner"] == "root"
    assert arguments["group"] == "root"
    assert arguments["mode"] == "0600"
    assert task.get("notify") == "Reload ssh"
    module, arguments, task = tasks[1]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == ["/usr/sbin/sshd", "-t"]
    assert task["changed_when"] is False


def test_chrony_uses_only_named_server():
    lines = non_comment_lines(render("chrony-openbot-host.conf.j2"))
    assert lines == [
        "server 192.0.2.123 iburst",
        "driftfile /var/lib/chrony/chrony.drift",
        "makestep 1.0 3",
        "rtcsync",
    ]
    assert not any(line.startswith("pool") for line in lines)


def test_time_tasks():
    tasks = list(tasks_of(TASKS / "time.yml"))
    assert len(tasks) == 2
    module, arguments, task = tasks[0]
    assert module == "ansible.builtin.template"
    assert arguments["src"] == "chrony-openbot-host.conf.j2"
    assert arguments["dest"] == "/etc/chrony/chrony.conf"
    assert arguments["owner"] == "root"
    assert arguments["group"] == "root"
    assert arguments["mode"] == "0644"
    assert task.get("notify") == "Restart chrony"
    module, arguments, task = tasks[1]
    assert module == "ansible.builtin.systemd_service"
    assert arguments["name"] == "chrony"
    assert arguments["enabled"] is True
    assert arguments["state"] == "started"


# --- step 4: firewall -------------------------------------------------------


def test_input_rules_in_order():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["input"] == [
        'iif "lo" accept',
        "meta nfproto ipv6 drop",
        "ct state established,related accept",
        "ip saddr 192.0.2.10 tcp dport 22 ct state new accept",
    ]


def test_output_rules_in_order_with_empty_allowlist():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["output"] == [
        'oif "lo" accept',
        "meta nfproto ipv6 drop",
        "ct state established,related accept",
        "ip daddr 192.0.2.53 udp dport 53 accept",
        "ip daddr 192.0.2.53 tcp dport 53 accept",
        "ip daddr 192.0.2.123 udp dport 123 accept",
        "ip daddr @never_allow_ipv4 drop",
        "ip daddr @blocked_ipv4 drop",
        "tcp dport { 80, 443, 3478, 5349 } accept",
        "udp dport { 3478, 16384-65535 } accept",
    ]


def test_output_rules_with_one_allowed_pair():
    chains, _, _ = nft_chains(
        render("nftables.conf.j2", {"openbot_host_lan_allow": ["198.51.100.20:8443"]})
    )
    assert chains["output"] == [
        'oif "lo" accept',
        "meta nfproto ipv6 drop",
        "ct state established,related accept",
        "ip daddr 192.0.2.53 udp dport 53 accept",
        "ip daddr 192.0.2.53 tcp dport 53 accept",
        "ip daddr 192.0.2.123 udp dport 123 accept",
        "ip daddr 198.51.100.20 tcp dport 8443 accept",
        "ip daddr @never_allow_ipv4 drop",
        "ip daddr @blocked_ipv4 drop",
        "tcp dport { 80, 443, 3478, 5349 } accept",
        "udp dport { 3478, 16384-65535 } accept",
    ]


def test_empty_allowlist_has_no_lan_accept():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert not any(
        rule.startswith("ip daddr 198.") or rule.startswith("ip daddr 10.")
        for rule in chains["output"]
    )


def test_blocked_set_is_worker_host_list():
    assert set_elements(render("nftables.conf.j2"), "blocked_ipv4") == FIXED_RANGES


@pytest.mark.parametrize("range_", FIXED_RANGES)
def test_each_blocked_range_is_dropped(range_):
    text = render("nftables.conf.j2")
    assert range_ in set_elements(text, "blocked_ipv4")
    chains, _, _ = nft_chains(text)
    output = chains["output"]
    blocked = output.index("ip daddr @blocked_ipv4 drop")
    assert blocked < output.index("tcp dport { 80, 443, 3478, 5349 } accept")
    assert blocked < output.index("udp dport { 3478, 16384-65535 } accept")


def test_never_allow_set():
    assert set_elements(render("nftables.conf.j2"), "never_allow_ipv4") == [
        "192.0.2.30",
        "192.0.2.31",
    ]


def test_public_ports_only_after_drops():
    output = nft_chains(render("nftables.conf.j2"))[0]["output"]
    public = [
        "tcp dport { 80, 443, 3478, 5349 } accept",
        "udp dport { 3478, 16384-65535 } accept",
    ]
    assert output[-2:] == public
    assert "ip daddr @never_allow_ipv4 drop" in output[:-2]
    assert "ip daddr @blocked_ipv4 drop" in output[:-2]
    with_allow = nft_chains(
        render("nftables.conf.j2", {"openbot_host_lan_allow": ["198.51.100.20:8443"]})
    )[0]["output"]
    assert with_allow[-2:] == public
    assert "ip daddr 198.51.100.20 tcp dport 8443 accept" in with_allow[:-2]


def test_forward_drops_everything():
    chains, policies, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["forward"] == []
    assert policies["forward"] == "drop"


def test_every_chain_definition_matches():
    _, _, definitions = nft_chains(render("nftables.conf.j2"))
    for chain in ("input", "forward", "output"):
        assert definitions[chain] == {
            "table": "table inet openbot_host",
            "type": "filter",
            "hook": chain,
            "priority": "filter",
            "policy": "drop",
        }


def test_ipv6_is_dropped_after_loopback():
    chains, _, _ = nft_chains(render("nftables.conf.j2"))
    assert chains["input"][:2] == ['iif "lo" accept', "meta nfproto ipv6 drop"]
    assert chains["output"][:2] == ['oif "lo" accept', "meta nfproto ipv6 drop"]


def test_ipv6_sysctl_disabled():
    text = render("sysctl-openbot-host.conf.j2")
    assert "net.ipv6.conf.all.disable_ipv6 = 1" in text
    assert "net.ipv6.conf.default.disable_ipv6 = 1" in text


def test_bad_value_never_renders():
    for variable in (
        "openbot_host_dns_ipv4",
        "openbot_host_ntp_ipv4",
        "openbot_host_admin_ipv4",
    ):
        for value in BAD_ADDRESS_VALUES:
            with pytest.raises(AnsibleError):
                render("nftables.conf.j2", {variable: value})
    for value in BAD_NEVER_ALLOW_VALUES:
        with pytest.raises(AnsibleError):
            render("nftables.conf.j2", {"openbot_host_never_allow": value})
    for entry in BAD_ALLOWLIST_ENTRIES:
        with pytest.raises(AnsibleError):
            render("nftables.conf.j2", {"openbot_host_lan_allow": [entry]})
    with pytest.raises(AnsibleError):
        render("nftables.conf.j2", {"openbot_host_lan_allow": "198.51.100.20:8443"})
    with pytest.raises(AnsibleError):
        render(
            "nftables.conf.j2",
            {"openbot_host_lan_allow": ["198.51.100.20:8443", "198.51.100.20:8443"]},
        )


def test_firewall_tasks():
    tasks = list(tasks_of(TASKS / "firewall.yml"))
    assert len(tasks) == 7

    module, arguments, task = tasks[0]
    assert module == "ansible.builtin.template"
    assert arguments["src"] == "sysctl-openbot-host.conf.j2"
    assert arguments["dest"] == "/etc/sysctl.d/90-openbot-host.conf"
    assert arguments["owner"] == "root"
    assert arguments["group"] == "root"
    assert arguments["mode"] == "0644"
    assert task.get("notify") == "Apply sysctl"

    module, arguments, task = tasks[1]
    assert module == "ansible.builtin.template"
    assert arguments["src"] == "nftables.conf.j2"
    assert arguments["dest"] == "/etc/nftables.conf"
    assert arguments["owner"] == "root"
    assert arguments["group"] == "root"
    assert arguments["mode"] == "0600"
    assert arguments["validate"] == "/usr/sbin/nft -c -f %s"
    assert task.get("notify") == "Reload nftables"

    module, _, _ = tasks[2]
    assert module == "ansible.builtin.service_facts"

    module, arguments, task = tasks[3]
    assert module == "ansible.builtin.systemd_service"
    assert arguments["name"] == "ufw"
    assert arguments["state"] == "stopped"
    assert task.get("when") == "'ufw.service' in ansible_facts.services"

    module, arguments, task = tasks[4]
    assert module == "ansible.builtin.systemd_service"
    assert arguments["name"] == "ufw"
    assert arguments["masked"] is True
    assert "when" not in task

    module, arguments, _ = tasks[5]
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {"name": "nftables", "enabled": True, "state": "started"}

    module, arguments, _ = tasks[6]
    assert module == "ansible.builtin.meta"
    assert arguments == "flush_handlers"


# --- step 5: pinned install, Signal override and configure proof -----------


def test_signal_override():
    assert non_comment_lines(render("openbot-override.conf.j2")) == [
        "[Unit]",
        "Requires=nftables.service",
        "After=nftables.service",
        "[Service]",
        'Environment="OPENBOT_REMOTE_SIGNAL_URL=wss://signal.example.test/ws"',
    ]
    for bad in BAD_SIGNAL_URLS:
        with pytest.raises(AnsibleError):
            render("openbot-override.conf.j2", {"openbot_host_signal_url": bad})


def test_update_request_block_drop_in():
    template = TEMPLATES / "openbot-update-request-block.conf.j2"
    raw = template.read_text()
    assert "{{" not in raw
    assert "{%" not in raw
    assert non_comment_lines(raw) == ["[Unit]", "ConditionPathExists=!/"]
    assert non_comment_lines(render(template.name)) == ["[Unit]", "ConditionPathExists=!/"]


def test_install_tasks_in_order():
    tasks = list(tasks_of(TASKS / "install.yml"))
    assert [task.get("name") for _, _, task in tasks] == [
        "Create the OpenBot service override directory",
        "Write the OpenBot service override",
        "Create the OpenBot update request drop-in directories",
        "Write the OpenBot update request drop-ins",
        "Reload systemd for the OpenBot update request drop-ins",
        "Create the OpenBot release directories",
        "Download the pinned OpenBot AppImage",
        "Unpack the OpenBot AppImage",
        "Run the OpenBot setup script from the release",
        "Disable and stop the OpenBot update timer",
        "Stop the OpenBot update request path",
        "Restart OpenBot with the service override",
        "Read the OpenBot main process",
        "Read the OpenBot process environment",
        "Check the running OpenBot has the Signal address",
        "Read the OpenBot update timer state",
        "Check the OpenBot update timer is disabled and stopped",
        "Check the OpenBot update request units are inactive and blocked",
        "Read the OpenBot service user groups",
        "Check the OpenBot service user has no other group",
    ]

    module, arguments, task = tasks[0]
    assert module == "ansible.builtin.file"
    assert arguments == {
        "path": "/etc/systemd/system/openbot.service.d",
        "state": "directory",
        "owner": "root",
        "group": "root",
        "mode": "0755",
    }

    module, arguments, task = tasks[1]
    assert module == "ansible.builtin.template"
    assert arguments == {
        "src": "openbot-override.conf.j2",
        "dest": "/etc/systemd/system/openbot.service.d/50-openbot-host.conf",
        "owner": "root",
        "group": "root",
        "mode": "0644",
    }

    module, arguments, task = tasks[2]
    assert module == "ansible.builtin.file"
    assert arguments == {
        "path": "{{ item }}",
        "state": "directory",
        "owner": "root",
        "group": "root",
        "mode": "0755",
    }
    assert task["loop"] == [
        "/etc/systemd/system/openbot-update-request.path.d",
        "/etc/systemd/system/openbot-update-request.service.d",
    ]

    module, arguments, task = tasks[3]
    assert module == "ansible.builtin.template"
    assert arguments == {
        "src": "openbot-update-request-block.conf.j2",
        "dest": "{{ item }}/50-openbot-host.conf",
        "owner": "root",
        "group": "root",
        "mode": "0644",
    }
    assert task["loop"] == [
        "/etc/systemd/system/openbot-update-request.path.d",
        "/etc/systemd/system/openbot-update-request.service.d",
    ]

    module, arguments, task = tasks[4]
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {"daemon_reload": True}
    assert "name" not in arguments
    assert "state" not in arguments
    assert "when" not in task

    names = [task.get("name") for _, _, task in tasks]
    setup_index = names.index("Run the OpenBot setup script from the release")
    assert names.index("Create the OpenBot update request drop-in directories") < setup_index
    assert names.index("Write the OpenBot update request drop-ins") < setup_index
    assert names.index("Reload systemd for the OpenBot update request drop-ins") < setup_index

    module, arguments, task = tasks[5]
    assert module == "ansible.builtin.file"
    assert arguments == {
        "path": "{{ item }}",
        "state": "directory",
        "owner": "root",
        "group": "root",
        "mode": "0700",
    }
    assert task["loop"] == [
        "{{ openbot_host_release_root }}",
        "{{ openbot_host_release_dir }}",
    ]

    module, arguments, task = tasks[6]
    assert module == "ansible.builtin.get_url"
    assert arguments == {
        "url": "{{ openbot_host_appimage_url }}",
        "dest": "{{ openbot_host_appimage }}",
        "checksum": "sha256:{{ openbot_host_appimage_sha256 }}",
        "owner": "root",
        "group": "root",
        "mode": "0700",
    }

    module, arguments, task = tasks[7]
    assert module == "ansible.builtin.command"
    assert arguments == {
        "argv": ["{{ openbot_host_appimage }}", "--appimage-extract"],
        "chdir": "{{ openbot_host_release_dir }}",
        "creates": "{{ openbot_host_setup_script }}",
    }

    module, arguments, task = tasks[8]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/bash",
        "{{ openbot_host_setup_script }}",
        "{{ openbot_host_service_user }}",
        "{{ openbot_host_unpacked }}",
        "{{ openbot_host_auth_api_url }}",
    ]
    assert task["changed_when"] is True
    assert "when" not in task

    module, arguments, task = tasks[9]
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {
        "name": "openbot-update.timer",
        "enabled": False,
        "state": "stopped",
    }
    assert "masked" not in arguments
    assert "when" not in task

    module, arguments, task = tasks[10]
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {
        "name": "openbot-update-request.path",
        "state": "stopped",
    }
    assert "enabled" not in arguments
    assert "masked" not in arguments
    assert "when" not in task
    assert names.index("Run the OpenBot setup script from the release") < names.index(
        "Stop the OpenBot update request path"
    ) < names.index("Restart OpenBot with the service override")

    module, arguments, task = tasks[11]
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {
        "name": "openbot.service",
        "state": "restarted",
        "daemon_reload": True,
    }

    module, arguments, task = tasks[12]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/systemctl",
        "show",
        "openbot.service",
        "--property=MainPID",
        "--value",
    ]
    assert task["register"] == "openbot_host_main_pid"
    assert task["changed_when"] is False
    assert task["until"] == "openbot_host_main_pid.stdout is match('^[1-9][0-9]*$')"
    assert task["retries"] == 12
    assert task["delay"] == 5

    module, arguments, task = tasks[13]
    assert module == "ansible.builtin.command"
    argv = arguments["argv"]
    assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
    assert argv[3].strip().splitlines() == [
        "import sys",
        'data = open("/proc/" + sys.argv[1] + "/environ", "rb").read()',
        'print("\\n".join(item.decode() for item in data.split(b"\\0") if item))',
    ]
    assert argv[4] == "{{ openbot_host_main_pid.stdout }}"
    assert task["register"] == "openbot_host_process_env"
    assert task["changed_when"] is False

    module, arguments, task = tasks[14]
    assert module == "ansible.builtin.assert"
    assert arguments["that"] == [
        "('OPENBOT_REMOTE_SIGNAL_URL=' ~ openbot_host_signal_url) in openbot_host_process_env.stdout_lines"
    ]

    module, arguments, task = tasks[15]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/systemctl",
        "show",
        "openbot-update.timer",
        "--property=UnitFileState",
        "--property=ActiveState",
    ]
    assert task["register"] == "openbot_host_timer_state"
    assert task["changed_when"] is False

    module, arguments, task = tasks[16]
    assert module == "ansible.builtin.assert"
    assert arguments["that"] == [
        "'UnitFileState=disabled' in openbot_host_timer_state.stdout_lines",
        "'ActiveState=inactive' in openbot_host_timer_state.stdout_lines",
    ]

    module, arguments, task = tasks[17]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/systemctl",
        "show",
        "{{ item }}",
        "--property=ActiveState",
        "--property=DropInPaths",
    ]
    assert task["loop"] == [
        "openbot-update-request.path",
        "openbot-update-request.service",
    ]
    assert task["register"] == "openbot_host_update_request_state"
    assert task["changed_when"] is False
    assert " ".join(task["failed_when"].split()) == (
        "openbot_host_update_request_state.rc != 0 or "
        "'ActiveState=inactive' not in openbot_host_update_request_state.stdout_lines or "
        "('/etc/systemd/system/' ~ item ~ '.d/50-openbot-host.conf') not in "
        "(openbot_host_update_request_state.stdout_lines | select('match', '^DropInPaths=') | "
        "map('regex_replace', '^DropInPaths=', '') | join(' ') | split(' '))"
    )

    module, arguments, task = tasks[18]
    assert module == "ansible.builtin.command"
    assert arguments["argv"] == [
        "/usr/bin/id",
        "-nG",
        "{{ openbot_host_service_user }}",
    ]
    assert task["register"] == "openbot_host_service_groups"
    assert task["changed_when"] is False

    module, arguments, task = tasks[19]
    assert module == "ansible.builtin.assert"
    assert arguments["that"] == [
        "openbot_host_service_groups.stdout | trim == openbot_host_service_user"
    ]


def test_signal_check_needs_the_configured_address():
    _, arguments, _ = task_in(
        TASKS / "install.yml", "Check the running OpenBot has the Signal address"
    )
    conditions = arguments["that"]

    def passes(lines):
        variables = dict(FICTIONAL)
        variables["openbot_host_process_env"] = {"stdout_lines": lines}
        return holds(conditions, variables)

    assert passes(
        ["PATH=/usr/bin", "OPENBOT_REMOTE_SIGNAL_URL=wss://signal.example.test/ws"]
    )
    assert not passes([])
    assert not passes(["OPENBOT_REMOTE_SIGNAL_URL=wss://other.example.test/ws"])


def test_timer_check():
    _, arguments, _ = task_in(
        TASKS / "install.yml",
        "Check the OpenBot update timer is disabled and stopped",
    )
    conditions = arguments["that"]

    def passes(lines):
        variables = dict(FICTIONAL)
        variables["openbot_host_timer_state"] = {"stdout_lines": lines}
        return holds(conditions, variables)

    assert passes(["UnitFileState=disabled", "ActiveState=inactive"])
    assert not passes(["UnitFileState=enabled", "ActiveState=inactive"])
    assert not passes(["UnitFileState=masked", "ActiveState=inactive"])
    assert not passes(["UnitFileState=disabled", "ActiveState=active"])


def test_update_request_check():
    _, _, task = task_in(
        TASKS / "install.yml",
        "Check the OpenBot update request units are inactive and blocked",
    )
    for item, lines, rc in UPDATE_REQUEST_CHECK_PASS_CASES:
        assert (
            update_request_check_fails(
                task["failed_when"],
                "openbot_host_update_request_state",
                item,
                lines,
                rc=rc,
            )
            is False
        )
    for item, lines, rc in UPDATE_REQUEST_CHECK_FAIL_CASES:
        assert (
            update_request_check_fails(
                task["failed_when"],
                "openbot_host_update_request_state",
                item,
                lines,
                rc=rc,
            )
            is True
        )


def test_update_request_units_never_masked_or_removed():
    role_triples = [
        (module, arguments, task) for _, module, arguments, task in role_tasks()
    ]
    assert update_request_unit_violations(role_triples) == []

    install_tasks = copy.deepcopy(list(tasks_of(TASKS / "install.yml")))
    for _, arguments, task in install_tasks:
        if task.get("name") == "Stop the OpenBot update request path":
            arguments["masked"] = True
    assert update_request_unit_violations(install_tasks)

    install_tasks = copy.deepcopy(list(tasks_of(TASKS / "install.yml")))
    for _, arguments, task in install_tasks:
        if task.get("name") == "Create the OpenBot update request drop-in directories":
            arguments["state"] = "absent"
    assert update_request_unit_violations(install_tasks)


def test_github_ssh_tasks_read_admin_and_write_admin_files():
    tasks = list(tasks_of(TASKS / "github_ssh.yml"))
    assert [task.get("name") for _, _, task in tasks] == [
        "Read the OpenBot admin account",
        "Check the OpenBot admin account",
        "Create the admin SSH directory",
        "Configure the GitHub deploy-key SSH alias",
        "Pin the GitHub SSH host key",
        "Read the pinned GitHub host key fingerprint",
        "Check the pinned GitHub host key fingerprint",
    ]

    module, arguments, _ = tasks[0]
    assert module == "ansible.builtin.getent"
    assert arguments == {
        "database": "passwd",
        "key": "{{ openbot_host_admin_user }}",
    }

    module, arguments, _ = tasks[1]
    assert module == "ansible.builtin.assert"
    conditions = arguments["that"]

    def admin_passes(facts):
        variables = dict(FICTIONAL)
        variables["ansible_facts"] = facts
        return holds(conditions, variables)

    assert admin_passes(FICTIONAL["ansible_facts"]) is True
    assert admin_passes({"distribution": "Ubuntu", "distribution_version": "24.04"}) is False
    assert admin_passes({"getent_passwd": {}}) is False
    assert admin_passes({"getent_passwd": {"admin": ["x", "0", "0", "", "", "/bin/sh"]}}) is False

    module, arguments, _ = tasks[2]
    assert module == "ansible.builtin.file"
    assert arguments == {
        "path": "{{ openbot_host_admin_home }}/.ssh",
        "state": "directory",
        "owner": "{{ openbot_host_admin_user }}",
        "group": "{{ openbot_host_admin_user }}",
        "mode": "0700",
    }
    assert render_text(arguments["path"]) == "/home/admin/.ssh"

    module, arguments, _ = tasks[3]
    assert module == "ansible.builtin.blockinfile"
    assert arguments["path"] == "{{ openbot_host_admin_home }}/.ssh/config"
    assert render_text(arguments["path"]) == "/home/admin/.ssh/config"
    assert arguments["create"] is True
    assert arguments["owner"] == "{{ openbot_host_admin_user }}"
    assert arguments["group"] == "{{ openbot_host_admin_user }}"
    assert arguments["mode"] == "0600"
    assert arguments["insertbefore"] == "BOF"
    assert "{mark}" in arguments["marker"]

    module, arguments, _ = tasks[4]
    assert module == "ansible.builtin.blockinfile"
    assert arguments["path"] == "{{ openbot_host_admin_home }}/.ssh/known_hosts"
    assert render_text(arguments["path"]) == "/home/admin/.ssh/known_hosts"
    assert arguments["create"] is True
    assert arguments["owner"] == "{{ openbot_host_admin_user }}"
    assert arguments["group"] == "{{ openbot_host_admin_user }}"
    assert arguments["mode"] == "0644"
    assert "{mark}" in arguments["marker"]
    assert render_text(arguments["block"]).strip() == (
        f"{GITHUB_HOST} ssh-ed25519 {GITHUB_HOST_PUBLIC_KEY}"
    )

    module, arguments, task = tasks[5]
    assert module == "ansible.builtin.command"
    assert render_value(arguments["argv"]) == [
        "/usr/bin/ssh-keygen",
        "-lf",
        "/home/admin/.ssh/known_hosts",
        "-F",
        GITHUB_HOST,
    ]
    assert task["register"] == "openbot_host_github_host_key_check"
    assert task["changed_when"] is False
    assert task.get("failed_when") is False

    module, arguments, _ = tasks[6]
    assert module == "ansible.builtin.assert"
    assert GITHUB_HOST_FINGERPRINT in arguments["fail_msg"]
    assert GITHUB_HOST in arguments["fail_msg"]


def test_github_ssh_rendered_config_has_port_443_alias():
    tasks = list(tasks_of(TASKS / "github_ssh.yml"))
    config_task = tasks[3]
    block = render_text(config_task[1]["block"])
    assert non_comment_lines(block) == [
        "Host github.com",
        "HostName ssh.github.com",
        "Port 443",
        "User git",
        f"IdentityFile {DEPLOY_KEY_PATH}",
        "IdentitiesOnly yes",
    ]
    assert f"IdentityFile {DEPLOY_KEY_PATH}" in block
    assert "Port 443" in block
    assert "HostName ssh.github.com" in block
    assert "User git" in block
    assert "IdentitiesOnly yes" in block


def test_github_ssh_host_key_is_pinned_with_its_fingerprint():
    vars_ = load_yaml(VARS_FILE)
    assert vars_["openbot_host_github_deploy_key_path"] == DEPLOY_KEY_PATH
    assert vars_["openbot_host_github_host"] == GITHUB_HOST
    assert vars_["openbot_host_github_host_public_key"] == GITHUB_HOST_PUBLIC_KEY
    assert vars_["openbot_host_github_host_fingerprint"] == GITHUB_HOST_FINGERPRINT
    assert render_text("{{ openbot_host_github_known_hosts_entry }}") == (
        f"{GITHUB_HOST} ssh-ed25519 {GITHUB_HOST_PUBLIC_KEY}"
    )
    assert render_text("{{ openbot_host_github_host_fingerprint_line }}") == (
        GITHUB_HOST_FINGERPRINT_LINE
    )
    assert ssh_key_fingerprint(GITHUB_HOST_PUBLIC_KEY) == GITHUB_HOST_FINGERPRINT


def test_github_ssh_fingerprint_assertion_passes_only_the_pinned_key():
    tasks = list(tasks_of(TASKS / "github_ssh.yml"))
    _, arguments, _ = tasks[6]
    conditions = arguments["that"]

    def passes(lines, rc=0):
        variables = dict(FICTIONAL)
        variables["openbot_host_github_host_key_check"] = {
            "rc": rc,
            "stdout_lines": lines,
        }
        return holds(conditions, variables)

    found = [f"# Host {GITHUB_HOST} found: line 2 ", GITHUB_HOST_FINGERPRINT_LINE]
    assert passes(found) is True
    assert passes([GITHUB_HOST_FINGERPRINT_LINE]) is True
    assert passes(found, rc=1) is False
    assert passes([found[0]]) is False
    assert passes([]) is False
    assert passes(
        found[:1] + [f"{GITHUB_HOST} ED25519 SHA256:wrongfingerprint"]
    ) is False
    assert passes(
        found + [f"{GITHUB_HOST} ED25519 SHA256:wrongfingerprint"]
    ) is False


def test_github_ssh_never_reads_or_copies_the_private_key():
    for path in sorted(ROLE.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text()
        assert "PRIVATE KEY" not in text, path
        assert "ssh-keyscan" not in text, path
        assert "StrictHostKeyChecking=no" not in text, path
        assert "StrictHostKeyChecking=accept-new" not in text, path
        assert "ANSIBLE_HOST_KEY_CHECKING=False" not in text, path
    for path, module, arguments, task in role_tasks():
        if module in (
            "ansible.builtin.slurp",
            "ansible.builtin.fetch",
            "ansible.builtin.copy",
            "ansible.builtin.template",
        ):
            rendered = str(arguments)
            assert DEPLOY_KEY_PATH not in rendered, (path, task)
            assert "deploy_key" not in rendered, (path, task)
    tasks = list(tasks_of(TASKS / "github_ssh.yml"))
    for module, arguments, task in tasks:
        assert module not in ("ansible.builtin.slurp", "ansible.builtin.fetch"), task
        assert "copy" not in module, task
    assert "lookup(" not in (TASKS / "github_ssh.yml").read_text()


def test_install_never_uses_latest_or_public_installer():
    paths = sorted(path for path in ROLE.rglob("*") if path.is_file())
    paths += [OPENBOT_PLAYBOOK, VERIFY_OPENBOT]
    for path in paths:
        text = path.read_text()
        assert "install-server.sh" not in text, path
        assert "releases/latest" not in text, path
        assert "latest" not in text.lower(), path


def test_rendered_download_url():
    for module, arguments, task in tasks_of(TASKS / "install.yml"):
        if module == "ansible.builtin.get_url":
            assert render_value(arguments["url"]) == (
                "https://github.com/openbot-hub/openbot/releases/download/v0.95.0/"
                "OpenBot-0.95.0-x86_64.AppImage"
            )
            return
    pytest.fail("no get_url task in install.yml")


# --- step 6: role entry point and handlers ---------------------------------


def test_role_task_order():
    tasks = load_yaml(TASKS / "main.yml")
    assert isinstance(tasks, list) and len(tasks) == 8
    expected = [
        "validate.yml",
        "packages.yml",
        "accounts.yml",
        "ssh.yml",
        "github_ssh.yml",
        "time.yml",
        "firewall.yml",
        "install.yml",
    ]
    for task, filename in zip(tasks, expected):
        assert set(task) == {"name", "ansible.builtin.import_tasks"}
        assert task["name"]
        assert task["ansible.builtin.import_tasks"] == filename


def test_handlers():
    handlers = load_yaml(HANDLERS_FILE)
    names = [handler["name"] for handler in handlers]
    assert names == ["Reload ssh", "Reload nftables", "Apply sysctl", "Restart chrony"]

    module, arguments = module_of(handlers[0])
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {"name": "ssh", "state": "reloaded"}

    module, arguments = module_of(handlers[1])
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {"name": "nftables", "state": "restarted"}

    module, arguments = module_of(handlers[2])
    assert module == "ansible.builtin.command"
    assert arguments == {"argv": ["/usr/sbin/sysctl", "--system"]}
    assert handlers[2]["changed_when"] is True

    module, arguments = module_of(handlers[3])
    assert module == "ansible.builtin.systemd_service"
    assert arguments == {"name": "chrony", "state": "restarted"}

    notified = set()
    for _, _, _, task in role_tasks():
        notify = task.get("notify")
        if isinstance(notify, str):
            notified.add(notify)
        elif isinstance(notify, list):
            notified.update(notify)
    assert notified <= set(names)
    assert notified == set(names)


# --- step 7: operator playbook ---------------------------------------------


def test_openbot_playbook_shape():
    playbook = load_yaml(OPENBOT_PLAYBOOK)
    assert isinstance(playbook, list) and len(playbook) == 3
    play = playbook[0]
    assert play["name"]
    assert play["hosts"] == "localhost"
    assert play["connection"] == "local"
    assert play["gather_facts"] is False
    assert play["roles"] == [
        {
            "role": "openbot_vm",
            "when": "openbot_action not in ['configure', 'configure-runner']",
        }
    ]
    assert play["vars"]["openbot_play_env_file"] == "{{ playbook_dir }}/../config/openbot.env"
    assert "OPENBOT_IPV4_CIDR" in play["vars"]["openbot_play_address"]
    assert "openbot_play_env_file" in play["vars"]["openbot_play_address"]
    assert "split('/')" in play["vars"]["openbot_play_address"]
    assert "OPENBOT_CI_USER" in play["vars"]["openbot_play_admin_user"]
    assert "openbot_play_env_file" in play["vars"]["openbot_play_admin_user"]

    pre_tasks = play["pre_tasks"]
    assert len(pre_tasks) == 1
    assert pre_tasks[0]["name"]
    assertion = pre_tasks[0]["ansible.builtin.assert"]
    conditions = assertion["that"]
    assert isinstance(conditions, list)
    assert "openbot_action is defined" in conditions
    match = re.search(r"\[([^\]]*)\]", conditions[1])
    assert match is not None
    allowed = ast.literal_eval(f"[{match.group(1)}]")
    assert set(allowed) == {"provision", "start", "destroy", "configure", "configure-runner"}
    assert (
        assertion["fail_msg"]
        == "openbot_action must be provision, start, destroy, configure or configure-runner"
    )

    tasks = play["tasks"]
    assert len(tasks) == 3
    assert tasks[0]["name"] == "Check the OpenBot host address and admin user"
    assert "ansible.builtin.assert" in tasks[0]
    assert tasks[0]["when"] == "openbot_action in ['configure', 'configure-runner']"
    assert tasks[1]["name"] == "Add the OpenBot host for configuration"
    assert tasks[1]["ansible.builtin.add_host"] == {
        "name": "openbot-host",
        "groups": ["openbot_host"],
        "ansible_host": "{{ openbot_play_address }}",
        "ansible_user": "{{ openbot_play_admin_user }}",
    }
    assert tasks[1]["when"] == "openbot_action == 'configure'"
    assert tasks[2]["name"] == "Add the OpenBot host for runner configuration"
    assert tasks[2]["ansible.builtin.add_host"] == {
        "name": "openbot-host",
        "groups": ["openbot_runner"],
        "ansible_host": "{{ openbot_play_address }}",
        "ansible_user": "{{ openbot_play_admin_user }}",
    }
    assert tasks[2]["when"] == "openbot_action == 'configure-runner'"

    second = playbook[1]
    assert second["name"] == "Configure the OpenBot host"
    assert second["hosts"] == "openbot_host"
    assert second["become"] is True
    assert second["gather_facts"] is True
    assert second["force_handlers"] is True
    assert second["roles"] == [{"role": "openbot_host"}]

    third = playbook[2]
    assert third["name"] == "Configure the OpenBot runner"
    assert third["hosts"] == "openbot_runner"
    assert third["become"] is True
    assert third["gather_facts"] is False
    assert third["roles"] == [{"role": "openbot_runner"}]


def test_openbot_action_check():
    play = load_yaml(OPENBOT_PLAYBOOK)[0]
    conditions = play["pre_tasks"][0]["ansible.builtin.assert"]["that"]
    for action in ("provision", "start", "destroy", "configure", "configure-runner"):
        assert holds(conditions, {"openbot_action": action}) is True
    for action in ("reinstall", "", "Configure", "Configure-Runner", "configure_runner", MISSING):
        assert holds(conditions, {"openbot_action": action}) is False


def test_openbot_address_check():
    play = load_yaml(OPENBOT_PLAYBOOK)[0]
    conditions = play["tasks"][0]["ansible.builtin.assert"]["that"]

    def passes(address, admin_user):
        return holds(
            conditions,
            {"openbot_play_address": address, "openbot_play_admin_user": admin_user},
        )

    assert passes("192.0.2.21", "admin") is True
    for address in ("", "192.0.2.21/24", "256.1.1.1", "openbot.example.test"):
        assert passes(address, "admin") is False, address
    for admin_user in ("", "root", "ad min"):
        assert passes("192.0.2.21", admin_user) is False, admin_user


# --- step 8: operator live check -------------------------------------------


def test_verify_playbook_shape():
    playbook = load_yaml(VERIFY_OPENBOT)
    assert isinstance(playbook, list) and len(playbook) == 2
    first = playbook[0]
    assert first["name"] == "Resolve the OpenBot host"
    assert first["hosts"] == "localhost"
    assert first["connection"] == "local"
    assert first["gather_facts"] is False
    assert first["vars"]["verify_openbot_env_file"] == "{{ playbook_dir }}/../../config/openbot.env"

    tasks = first["tasks"]
    set_fact_task = tasks[0]
    assert "ansible.builtin.set_fact" in set_fact_task
    facts = set_fact_task["ansible.builtin.set_fact"]
    expected_keys = {
        "verify_openbot_address",
        "verify_openbot_gateway",
        "verify_openbot_admin_user",
        "verify_openbot_version",
        "verify_openbot_signal_url",
        "verify_openbot_never_allow",
    }
    assert set(facts) == expected_keys
    for variable, env_key in {
        "verify_openbot_gateway": "OPENBOT_GATEWAY",
        "verify_openbot_admin_user": "OPENBOT_CI_USER",
        "verify_openbot_version": "OPENBOT_VERSION",
        "verify_openbot_signal_url": "OPENBOT_SIGNAL_URL",
    }.items():
        assert env_key in facts[variable]
        assert "verify_openbot_env_file" in facts[variable]
    assert "OPENBOT_IPV4_CIDR" in facts["verify_openbot_address"]
    assert "split('/')" in facts["verify_openbot_address"]
    assert "OPENBOT_NEVER_ALLOW" in facts["verify_openbot_never_allow"]
    assert "split(',')" in facts["verify_openbot_never_allow"]
    assert "reject('equalto', '')" in facts["verify_openbot_never_allow"]

    add_host = tasks[1]["ansible.builtin.add_host"]
    assert add_host["name"] == "openbot-host"
    assert add_host["groups"] == ["openbot_host"]
    assert add_host["ansible_host"] == "{{ verify_openbot_address }}"
    assert add_host["ansible_user"] == "{{ verify_openbot_admin_user }}"
    for fact in expected_keys:
        assert add_host[fact] == "{{ " + fact + " }}"

    second = playbook[1]
    assert second["name"] == "Verify the OpenBot host"
    assert second["hosts"] == "openbot_host"
    assert second["become"] is True
    assert second["gather_facts"] is True
    assert second["vars_files"] == ["../roles/openbot_host/vars/main.yml"]


def test_verify_task_order():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    assert [task["name"] for task in play["tasks"]] == [
        "Check the installed OpenBot version",
        "Check the OpenBot update timer is disabled and stopped",
        "Check the OpenBot update request units are inactive and blocked",
        "Read the OpenBot main process",
        "Check the running OpenBot has the Signal address",
        "Check the OpenBot service user cannot reach the LAN",
        "Check the OpenBot service user can reach public HTTPS",
        "Check the OpenBot service user cannot use sudo",
        "Check the OpenBot service user has no sudo rule",
        "Check the OpenBot service user has no other group",
        "Check IPv6 is disabled",
        "Reboot the OpenBot host",
        "Wait for OpenBot after the reboot",
        "Check the installed OpenBot version after the reboot",
        "Check the OpenBot update timer after the reboot",
        "Check the OpenBot update request units after the reboot",
        "Read the OpenBot main process after the reboot",
        "Check the Signal address after the reboot",
        "Check the firewall after the reboot",
        "Check the LAN is still blocked after the reboot",
    ]


def test_verify_update_request_checks():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    tasks = {task["name"]: task for task in play["tasks"]}
    _, role_arguments, role_task = task_in(
        TASKS / "install.yml",
        "Check the OpenBot update request units are inactive and blocked",
    )
    role_failed_when = role_task["failed_when"]
    for name in (
        "Check the OpenBot update request units are inactive and blocked",
        "Check the OpenBot update request units after the reboot",
    ):
        task = tasks[name]
        module, arguments = module_of(task)
        assert module == "ansible.builtin.command"
        assert arguments == role_arguments
        assert task["loop"] == role_task["loop"]
        assert task["register"] == "verify_openbot_update_request_state"
        assert task["changed_when"] is False
        assert task["failed_when"] == role_failed_when.replace(
            "openbot_host_update_request_state", "verify_openbot_update_request_state"
        )
        for item, lines, rc in UPDATE_REQUEST_CHECK_PASS_CASES:
            assert (
                update_request_check_fails(
                    task["failed_when"],
                    "verify_openbot_update_request_state",
                    item,
                    lines,
                    rc=rc,
                )
                is False
            )
        for item, lines, rc in UPDATE_REQUEST_CHECK_FAIL_CASES:
            assert (
                update_request_check_fails(
                    task["failed_when"],
                    "verify_openbot_update_request_state",
                    item,
                    lines,
                    rc=rc,
                )
                is True
            )


def test_verify_probes_run_as_service_user():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    tasks = {task["name"]: task for task in play["tasks"]}
    runuser_prefix = ["/usr/sbin/runuser", "-u", "{{ openbot_host_service_user }}", "--"]

    lan = tasks["Check the OpenBot service user cannot reach the LAN"]
    argv = lan["ansible.builtin.command"]["argv"]
    assert argv[:4] == runuser_prefix
    assert argv[4:9] == ["/usr/bin/timeout", "15", "/usr/bin/python3", "-I", "-c"]
    probe = argv[9]
    assert "settimeout(5)" in probe
    assert "except TimeoutError:" in probe and "sys.exit(10)" in probe
    assert "except PermissionError:" in probe and "sys.exit(12)" in probe
    assert "except ConnectionRefusedError:" in probe and "sys.exit(11)" in probe
    assert "sys.exit(0)" in probe
    assert argv[10:] == ["{{ item[0] }}", "{{ item[1] }}"]
    assert lan["register"] == "verify_openbot_lan"
    assert lan["changed_when"] is False
    assert lan["failed_when"] == "verify_openbot_lan.rc not in [10, 12]"
    assert " ".join(lan["loop"].split()) == (
        "{{ ([verify_openbot_gateway] + verify_openbot_never_allow + "
        "['10.0.0.1', '172.16.0.1', '192.168.0.1', '100.64.0.1', "
        "'169.254.169.254']) | product([22, 80, 443, 8006]) | list }}"
    )

    https = tasks["Check the OpenBot service user can reach public HTTPS"]
    argv = https["ansible.builtin.command"]["argv"]
    assert argv[:4] == runuser_prefix
    assert argv[4:] == [
        "/usr/bin/curl",
        "--silent",
        "--show-error",
        "--output",
        "/dev/null",
        "--max-time",
        "10",
        "https://example.com/",
    ]
    assert https["changed_when"] is False
    assert https["failed_when"] == "verify_openbot_https.rc != 0"

    sudo_use = tasks["Check the OpenBot service user cannot use sudo"]
    argv = sudo_use["ansible.builtin.command"]["argv"]
    assert argv[:4] == runuser_prefix
    assert argv[4:] == ["/usr/bin/sudo", "-n", "true"]
    assert sudo_use["changed_when"] is False
    assert sudo_use["failed_when"] == "verify_openbot_sudo.rc == 0"

    sudo_rule = tasks["Check the OpenBot service user has no sudo rule"]
    assert sudo_rule["ansible.builtin.command"]["argv"] == [
        "/usr/bin/sudo",
        "-l",
        "-U",
        "{{ openbot_host_service_user }}",
    ]
    assert sudo_rule["changed_when"] is False
    assert "may run" in sudo_rule["failed_when"]
    assert "stdout" in sudo_rule["failed_when"]

    groups = tasks["Check the OpenBot service user has no other group"]
    assert groups["ansible.builtin.command"]["argv"] == [
        "/usr/bin/id",
        "-nG",
        "{{ openbot_host_service_user }}",
    ]
    assert groups["changed_when"] is False
    assert "openbot_host_service_user" in groups["failed_when"]
    assert "stdout" in groups["failed_when"]


def test_verify_version_timer_signal_and_platform_checks():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    tasks = {task["name"]: task for task in play["tasks"]}

    for name in (
        "Check the installed OpenBot version",
        "Check the installed OpenBot version after the reboot",
    ):
        task = tasks[name]
        argv = task["ansible.builtin.command"]["argv"]
        assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
        assert "glob" in argv[3]
        assert "/opt/OpenBot/app/*.desktop" in argv[3]
        assert "X-AppImage-Version" in argv[3]
        assert "verify_openbot_version" in task["failed_when"]
        assert "stdout" in task["failed_when"]
        assert task["changed_when"] is False

    for name in (
        "Check the OpenBot update timer is disabled and stopped",
        "Check the OpenBot update timer after the reboot",
    ):
        task = tasks[name]
        assert task["ansible.builtin.command"]["argv"] == [
            "/usr/bin/systemctl",
            "show",
            "openbot-update.timer",
            "--property=UnitFileState",
            "--property=ActiveState",
        ]
        assert task["changed_when"] is False
        assert "UnitFileState=disabled" in task["failed_when"]
        assert "ActiveState=inactive" in task["failed_when"]
        assert "not in" in task["failed_when"]

    for name in (
        "Read the OpenBot main process",
        "Read the OpenBot main process after the reboot",
    ):
        task = tasks[name]
        assert task["ansible.builtin.command"]["argv"] == [
            "/usr/bin/systemctl",
            "show",
            "openbot.service",
            "--property=MainPID",
            "--value",
        ]
        assert task["until"] == "verify_openbot_main_pid.stdout is match('^[1-9][0-9]*$')"
        assert task["retries"] == 12
        assert task["delay"] == 5
        assert task["changed_when"] is False

    for name in (
        "Check the running OpenBot has the Signal address",
        "Check the Signal address after the reboot",
    ):
        task = tasks[name]
        argv = task["ansible.builtin.command"]["argv"]
        assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
        assert argv[3].strip().splitlines() == [
            "import sys",
            'data = open("/proc/" + sys.argv[1] + "/environ", "rb").read()',
            'print("\\n".join(item.decode() for item in data.split(b"\\0") if item))',
        ]
        assert argv[4] == "{{ verify_openbot_main_pid.stdout }}"
        assert "OPENBOT_REMOTE_SIGNAL_URL=" in task["failed_when"]
        assert "verify_openbot_signal_url" in task["failed_when"]
        assert "verify_openbot_process_env.stdout_lines" in task["failed_when"]
        assert task["changed_when"] is False

    ipv6 = tasks["Check IPv6 is disabled"]
    assert ipv6["ansible.builtin.command"]["argv"] == [
        "/usr/sbin/sysctl",
        "-n",
        "net.ipv6.conf.all.disable_ipv6",
    ]
    assert ipv6["changed_when"] is False
    assert "verify_openbot_ipv6.stdout" in ipv6["failed_when"]
    assert "'1'" in ipv6["failed_when"]

    reboot = tasks["Reboot the OpenBot host"]
    assert reboot["ansible.builtin.reboot"] == {"reboot_timeout": 600}

    wait = tasks["Wait for OpenBot after the reboot"]
    assert wait["ansible.builtin.command"]["argv"] == [
        "/usr/bin/systemctl",
        "is-active",
        "openbot.service",
    ]
    assert wait["until"] == "verify_openbot_active.stdout == 'active'"
    assert wait["retries"] == 30
    assert wait["delay"] == 10
    assert wait["changed_when"] is False

    firewall = tasks["Check the firewall after the reboot"]
    assert firewall["ansible.builtin.command"]["argv"] == [
        "/usr/sbin/nft",
        "list",
        "table",
        "inet",
        "openbot_host",
    ]
    assert firewall["changed_when"] is False
    assert "rc != 0" in firewall["failed_when"]
    assert "ip daddr @blocked_ipv4 drop" in firewall["failed_when"]
    assert "stdout" in firewall["failed_when"]

    last = tasks["Check the LAN is still blocked after the reboot"]
    argv = last["ansible.builtin.command"]["argv"]
    assert argv[:9] == [
        "/usr/sbin/runuser",
        "-u",
        "{{ openbot_host_service_user }}",
        "--",
        "/usr/bin/timeout",
        "15",
        "/usr/bin/python3",
        "-I",
        "-c",
    ]
    assert argv[10:] == ["{{ verify_openbot_gateway }}", "443"]
    assert last["changed_when"] is False
    assert last["failed_when"] == "verify_openbot_lan_after.rc not in [10, 12]"


def test_verify_signal_check_condition():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    task = {task["name"]: task for task in play["tasks"]}[
        "Check the running OpenBot has the Signal address"
    ]

    def fails(lines):
        variables = dict(FICTIONAL)
        variables["verify_openbot_signal_url"] = "wss://signal.example.test/ws"
        variables["verify_openbot_process_env"] = {"rc": 0, "stdout_lines": lines}
        return holds(task["failed_when"], variables)

    assert fails(["OPENBOT_REMOTE_SIGNAL_URL=wss://signal.example.test/ws"]) is False
    assert fails([]) is True
    assert fails(["OPENBOT_REMOTE_SIGNAL_URL=wss://other.example.test/ws"]) is True


def test_verify_lan_probe_result():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    lan = {task["name"]: task for task in play["tasks"]}[
        "Check the OpenBot service user cannot reach the LAN"
    ]

    def task_fails(rc):
        return holds(lan["failed_when"], {"verify_openbot_lan": {"rc": rc}})

    for rc in (10, 12):
        assert task_fails(rc) is False
    for rc in (0, 1, 11):
        assert task_fails(rc) is True


def test_verify_lan_targets():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    task = {task["name"]: task for task in play["tasks"]}[
        "Check the OpenBot service user cannot reach the LAN"
    ]
    rendered = render_text(
        task["loop"],
        {
            "verify_openbot_gateway": "192.0.2.1",
            "verify_openbot_never_allow": ["192.0.2.30"],
        },
    )
    if isinstance(rendered, str):
        rendered = yaml.safe_load(rendered)
    pairs = {(str(pair[0]), int(pair[1])) for pair in rendered}
    addresses = [
        "192.0.2.1",
        "192.0.2.30",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.0.1",
        "100.64.0.1",
        "169.254.169.254",
    ]
    expected = {(address, port) for address in addresses for port in (22, 80, 443, 8006)}
    assert pairs == expected


def test_verify_changes_nothing():
    play = play_tasks(VERIFY_OPENBOT, "Verify the OpenBot host")
    allowed = {
        "ansible.builtin.command",
        "ansible.builtin.assert",
        "ansible.builtin.reboot",
    }
    for task in play["tasks"]:
        module, arguments = module_of(task)
        assert module in allowed, (task.get("name"), module)
        if module == "ansible.builtin.command":
            assert task.get("changed_when") is False, task.get("name")
