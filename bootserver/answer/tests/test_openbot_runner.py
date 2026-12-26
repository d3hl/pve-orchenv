"""The openbot_runner role and configure-runner playbook action exercised offline.

Templates are rendered with ansible-core's own Templar, task and playbook files are
loaded as YAML, and every behaviour is checked against fictional values only.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

REPO = Path(__file__).resolve().parents[3]
ANSIBLE = REPO / "ansible"
ROLE = ANSIBLE / "roles" / "openbot_runner"
TEMPLATES = ROLE / "templates"
TASKS = ROLE / "tasks"
VARS_FILE = ROLE / "vars" / "main.yml"
DEFAULTS_FILE = ROLE / "defaults" / "main.yml"
OPENBOT_PLAYBOOK = ANSIBLE / "openbot.yml"
DOCS_FILE = REPO / "docs" / "openbot-vm.md"

init_plugin_loader([])

META_KEYS = {
    "name", "when", "vars", "block", "rescue", "always", "register", "tags", "become",
    "become_user", "delegate_to", "run_once", "no_log", "changed_when", "failed_when",
    "ignore_errors", "loop", "with_items", "until", "retries", "delay", "environment",
    "notify", "listen", "args", "loop_control", "check_mode", "diff", "connection",
}

READ_ONLY_MODULES = {
    "ansible.builtin.assert",
    "ansible.builtin.getent",
    "ansible.builtin.stat",
}


class _Missing:
    """Sentinel that removes a fictional default, so it is truly undefined."""


MISSING = _Missing()

FICTIONAL = {
    "openbot_runner_handoff_root": "/srv/openbot/handoff",
    "ansible_facts": {
        "getent_passwd": {
            "openbotd": ["x", "995", "995", "", "/var/lib/openbotd", "/bin/bash"],
        },
        "getent_group": {
            "openbotd": ["x", "995", ""],
        },
    },
    "openbot_runner_cli_stat": {
        "stat": {"exists": True, "isreg": True},
    },
    "openbot_runner_node_stat": {
        "stat": {"exists": True, "isreg": True, "executable": True},
    },
}

BAD_HANDOFF_ROOTS = [
    MISSING,
    "",
    " ",
    "handoff",
    "srv/openbot/handoff",
    "./handoff",
    "../handoff",
    "~openbot/handoff",
    "/",
    "//",
    "/srv/openbot/handoff/",
    "/srv//openbot/handoff",
    "/srv/openbot/../etc",
    "/srv/openbot/./handoff",
    "/..",
    "/.",
    " /srv/openbot/handoff",
    "/srv/openbot/handoff ",
    "/srv/openbot/handoff\n",
    "/srv/openbot/handoff\r",
    "/srv/openbot\n/handoff",
]


def load_yaml(path: Path):
    return yaml.safe_load(Path(path).read_text())


def module_of(task: dict) -> tuple[str, object]:
    modules = set(task) - META_KEYS
    if len(modules) != 1:
        pytest.fail(
            f"task {task.get('name')!r} must use exactly one module, got {sorted(modules)}"
        )
    module = modules.pop()
    return module, task[module]


def _flatten(tasks: list[dict]):
    for task in tasks:
        if "block" in task:
            yield "block", task["block"], task
            yield from _flatten(task["block"])
            yield from _flatten(task.get("rescue") or [])
            yield from _flatten(task.get("always") or [])
        else:
            module, arguments = module_of(task)
            yield module, arguments, task


def tasks_of(path: Path):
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


def templar(variables: dict | None = None) -> Templar:
    values = {
        key: _trusted(value)
        for key, value in (load_yaml(VARS_FILE) or {}).items()
    }
    values.update(FICTIONAL)
    values.update(variables or {})
    values = {key: value for key, value in values.items() if value is not MISSING}
    return Templar(loader=DataLoader(), variables=values)


def render_text(text: str, variables: dict | None = None):
    return templar(variables).template(trust_as_template(text))


def render(template_name: str, variables: dict | None = None) -> str:
    return render_text((TEMPLATES / template_name).read_text(), variables)


def render_value(value, variables: dict | None = None):
    if isinstance(value, str):
        return render_text(value, variables)
    if isinstance(value, list):
        return [render_value(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: render_value(item, variables) for key, item in value.items()}
    return value


def holds(conditions, variables: dict | None = None) -> bool:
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


def asserts_of(path: Path) -> list[dict]:
    return [
        task["ansible.builtin.assert"]
        for task in load_yaml(path) or []
        if "ansible.builtin.assert" in task
    ]


def validate_allows(variables: dict | None = None) -> bool:
    return all(
        holds(assertion["that"], variables)
        for assertion in asserts_of(TASKS / "validate.yml")
    )


def non_comment_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


# --- defaults, vars and role hygiene ----------------------------------------


def test_defaults_read_handoff_root_from_openbot_env(tmp_path: Path):
    defaults = load_yaml(DEFAULTS_FILE)
    assert defaults["openbot_runner_env_file"] == "{{ playbook_dir }}/../config/openbot.env"
    expr = defaults["openbot_runner_handoff_root"]
    assert "lookup('ansible.builtin.ini'" in expr
    assert "'OPENBOT_HANDOFF_ROOT type=properties file=' ~ openbot_runner_env_file" in expr

    env_file = tmp_path / "openbot.env"
    env_file.write_text("OPENBOT_HANDOFF_ROOT=/srv/openbot/handoff\n")
    assert (
        render_text(expr, {"openbot_runner_env_file": str(env_file)})
        == "/srv/openbot/handoff"
    )

    missing_env = tmp_path / "openbot-missing.env"
    missing_env.write_text("OPENBOT_CI_USER=admin\n")
    assert render_text(expr, {"openbot_runner_env_file": str(missing_env)}) == ""


def test_role_vars_are_fixed():
    role_vars = load_yaml(VARS_FILE)
    assert role_vars["openbot_runner_user"] == "openbot-runner"
    assert role_vars["openbot_runner_home"] == "/var/lib/openbot-runner"
    assert role_vars["openbot_runner_state_dir"] == "/var/lib/openbot-runner/state"
    assert role_vars["openbot_runner_service_user"] == "openbotd"
    assert role_vars["openbot_runner_service_group"] == "openbotd"
    assert role_vars["openbot_runner_node_path"] == "/usr/bin/node"
    assert (
        role_vars["openbot_runner_cli_path"]
        == "/opt/OpenBot/app/resources/cli/openbot-cli.mjs"
    )
    sudoers_path = role_vars["openbot_runner_sudoers_path"]
    assert sudoers_path.startswith("/etc/sudoers.d/")
    filename = Path(sudoers_path).name
    assert "." not in filename and "~" not in filename


def test_only_ansible_builtin_modules_are_used():
    seen = list(role_tasks())
    assert seen
    for path, module, _, task in seen:
        assert module.startswith("ansible.builtin."), (path, task.get("name"), module)


def test_main_runs_validation_before_changes():
    main_tasks = list(tasks_of(TASKS / "main.yml"))
    imports = [
        arguments
        for module, arguments, _ in main_tasks
        if module == "ansible.builtin.import_tasks"
    ]
    assert imports == ["validate.yml", "runner.yml"]

    for module, _, task in tasks_of(TASKS / "validate.yml"):
        assert module in READ_ONLY_MODULES, (task.get("name"), module)


# --- pre-change validation --------------------------------------------------


def test_validate_accepts_fictional_values():
    assert validate_allows(FICTIONAL) is True
    assert validate_allows({"openbot_runner_handoff_root": "/var/lib/openbot/handoff"}) is True


@pytest.mark.parametrize("bad_path", BAD_HANDOFF_ROOTS)
def test_validate_refuses_missing_or_non_absolute_handoff_root(bad_path):
    assert validate_allows({"openbot_runner_handoff_root": bad_path}) is False


@pytest.mark.parametrize(
    "facts",
    [
        {},
        {"getent_passwd": {}, "getent_group": {"openbotd": ["x", "995", ""]}},
        {
            "getent_passwd": {"openbotd": None},
            "getent_group": {"openbotd": ["x", "995", ""]},
        },
        {
            "getent_passwd": {
                "openbotd": ["x", "995", "995", "", "/var/lib/openbotd", "/bin/bash"]
            },
            "getent_group": {},
        },
        {
            "getent_passwd": {
                "openbotd": ["x", "995", "995", "", "/var/lib/openbotd", "/bin/bash"]
            },
            "getent_group": {"openbotd": None},
        },
    ],
)
def test_validate_refuses_missing_openbotd_account_or_group(facts):
    assert validate_allows({"ansible_facts": facts}) is False


@pytest.mark.parametrize(
    "override",
    [
        {"openbot_runner_cli_stat": {}},
        {"openbot_runner_cli_stat": {"stat": {"exists": False, "isreg": False}}},
        {"openbot_runner_cli_stat": {"stat": {"exists": True, "isreg": False}}},
        {"openbot_runner_node_stat": {}},
        {
            "openbot_runner_node_stat": {
                "stat": {"exists": False, "isreg": False, "executable": False}
            }
        },
        {
            "openbot_runner_node_stat": {
                "stat": {"exists": True, "isreg": True, "executable": False}
            }
        },
    ],
)
def test_validate_refuses_missing_cli_or_node(override):
    assert validate_allows(override) is False


def test_validate_probes_openbotd_and_cli_before_changes():
    validate_tasks = list(tasks_of(TASKS / "validate.yml"))
    getent_calls = [
        render_value(arguments)
        for module, arguments, _ in validate_tasks
        if module == "ansible.builtin.getent"
    ]
    assert {
        "database": "passwd",
        "key": "openbotd",
        "fail_key": False,
    } in getent_calls
    assert {
        "database": "group",
        "key": "openbotd",
        "fail_key": False,
    } in getent_calls

    stat_calls = [
        render_value(arguments)
        for module, arguments, _ in validate_tasks
        if module == "ansible.builtin.stat"
    ]
    assert {
        "path": "/opt/OpenBot/app/resources/cli/openbot-cli.mjs",
        "follow": True,
    } in stat_calls
    assert {"path": "/usr/bin/node", "follow": True} in stat_calls


# --- account, state directory, sudoers and handoff folder -------------------


def test_runner_account_task():
    users = [
        render_value(arguments)
        for module, arguments, _ in tasks_of(TASKS / "runner.yml")
        if module == "ansible.builtin.user"
    ]
    assert users == [
        {
            "name": "openbot-runner",
            "system": True,
            "shell": "/bin/bash",
            "home": "/var/lib/openbot-runner",
            "create_home": True,
            "groups": ["openbotd"],
            "append": False,
            "password_lock": True,
        }
    ]


def test_state_and_handoff_directory_tasks():
    files = [
        render_value(arguments)
        for module, arguments, _ in tasks_of(TASKS / "runner.yml")
        if module == "ansible.builtin.file"
    ]
    assert files == [
        {
            "path": "/var/lib/openbot-runner/state",
            "state": "directory",
            "owner": "openbot-runner",
            "group": "openbot-runner",
            "mode": "0700",
        },
        {
            "path": "/srv/openbot/handoff",
            "state": "directory",
            "owner": "openbot-runner",
            "group": "openbotd",
            "mode": "2775",
            "recurse": False,
        },
    ]


def test_sudoers_task_and_rendered_rule(tmp_path: Path):
    templates = [
        render_value(arguments)
        for module, arguments, _ in tasks_of(TASKS / "runner.yml")
        if module == "ansible.builtin.template"
    ]
    assert len(templates) == 1
    sudoers_task = templates[0]
    assert sudoers_task["src"] == "sudoers-openbot-runner.j2"
    assert sudoers_task["dest"].startswith("/etc/sudoers.d/")
    assert sudoers_task["owner"] == "root"
    assert sudoers_task["group"] == "root"
    assert sudoers_task["mode"] == "0440"
    assert sudoers_task["validate"] == "/usr/sbin/visudo -cf %s"

    rendered = render("sudoers-openbot-runner.j2")
    rules = non_comment_lines(rendered)
    assert rules == [
        "openbot-runner ALL=(openbotd) NOPASSWD: "
        "/usr/bin/node /opt/OpenBot/app/resources/cli/openbot-cli.mjs, "
        "/usr/bin/node /opt/OpenBot/app/resources/cli/openbot-cli.mjs *"
    ]
    assert "(ALL)" not in rendered
    assert "(root)" not in rendered

    visudo = shutil.which("visudo") or (
        "/usr/sbin/visudo" if Path("/usr/sbin/visudo").exists() else None
    )
    if visudo:
        candidate = tmp_path / "openbot-runner"
        candidate.write_text(rendered)
        result = subprocess.run(
            [visudo, "-cf", str(candidate)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr + result.stdout


# --- playbook action and play separation ------------------------------------


@pytest.mark.parametrize(
    "action,runs_vm,checks_host,adds_host,adds_runner",
    [
        ("provision", True, False, False, False),
        ("start", True, False, False, False),
        ("destroy", True, False, False, False),
        ("configure", False, True, True, False),
        ("configure-runner", False, True, False, True),
    ],
)
def test_playbook_action_routing_and_play_separation(
    action, runs_vm, checks_host, adds_host, adds_runner
):
    playbook = load_yaml(OPENBOT_PLAYBOOK)
    first, second, third = playbook
    ctx = {"openbot_action": action}

    assert holds(first["roles"][0]["when"], ctx) is runs_vm
    assert holds(first["tasks"][0]["when"], ctx) is checks_host
    assert holds(first["tasks"][1]["when"], ctx) is adds_host
    assert holds(first["tasks"][2]["when"], ctx) is adds_runner

    assert second["hosts"] == "openbot_host"
    assert second["roles"] == [{"role": "openbot_host"}]
    assert third["hosts"] == "openbot_runner"
    assert third["roles"] == [{"role": "openbot_runner"}]


# --- documentation ----------------------------------------------------------


def test_docs_cover_runner_setup():
    text = DOCS_FILE.read_text()
    assert "OPENBOT_HANDOFF_ROOT" in text
    assert "configure-runner" in text
    assert "openbot-runner" in text
    assert "/var/lib/openbot-runner/state" in text
    assert "/opt/OpenBot/app/resources/cli/openbot-cli.mjs" in text
    assert "manual" in text.lower()
