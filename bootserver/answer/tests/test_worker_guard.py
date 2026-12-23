"""ansible/tasks/worker_guard.yml evaluated offline with ansible-core itself.

Nothing here runs ansible-playbook or reaches a host: the guard's real YAML is loaded and
its `that`/`when` expressions are evaluated with Templar. A failed or unreadable condition
is a refusal, exactly like the task would fail closed in a play.
"""
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

REPO = Path(__file__).resolve().parents[3]
TASKS = REPO / "ansible" / "tasks"
GUARD = TASKS / "worker_guard.yml"
VM_POWER = TASKS / "vm_power.yml"
PVE_API = TASKS / "pve_api.yml"
E2E_VARS = REPO / "ansible" / "e2e_vars.yml"

# ansible-core only registers lookups after plugin loading; the ini lookup needs it.
init_plugin_loader([])

META_KEYS = {
    "name", "when", "vars", "block", "rescue", "always", "register", "tags", "become",
    "become_user", "delegate_to", "run_once", "no_log", "changed_when", "failed_when",
    "ignore_errors", "loop", "with_items", "until", "retries", "delay", "environment",
}


@dataclass
class Outcome:
    """Result of walking the guard: allowed plus the first refusing assertion."""

    allowed: bool
    fail_msg: str | None = None
    includes: list = field(default_factory=list)


def load(path):
    return yaml.safe_load(Path(path).read_text())


def conditions_hold(value, variables):
    """Evaluate a `that`/`when` value (string or list) in order, stopping at the first false."""
    conditions = value if isinstance(value, list) else [value]
    for condition in conditions:
        if isinstance(condition, bool):
            if not condition:
                return False
            continue
        templar = Templar(loader=DataLoader(), variables=variables)
        try:
            if not templar.evaluate_conditional(trust_as_template(condition)):
                return False
        except AnsibleError:
            return False
    return True


def module_of(task):
    """Return (module name, arguments) for a guard task, failing on anything unexpected."""
    if "block" in task:
        return "block", task["block"]
    modules = set(task) - META_KEYS
    if len(modules) != 1:
        pytest.fail(f"task {task.get('name')!r} must use exactly one module, got {sorted(modules)}")
    module = modules.pop()
    return module, task[module]


def guard_allows(worker_vmid, response=None, openbot_vmid="none"):
    """Walk the real worker_guard.yml in order and report whether it lets a start through."""
    outcome = Outcome(allowed=True)
    _walk(
        load(GUARD),
        {
            "e2e_worker_vmid": worker_vmid,
            "e2e_openbot_vmid": openbot_vmid,
            "e2e_node": "e2e.example",
        },
        response,
        outcome,
    )
    return outcome


def _walk(tasks, variables, response, outcome):
    for task in tasks:
        if "rescue" in task or "always" in task:
            pytest.fail("the guard must not rescue or always-run tasks")
        module, arguments = module_of(task)
        if module == "block":
            if not conditions_hold(task.get("when", True), variables):
                continue
            _walk(arguments, variables, response, outcome)
            if not outcome.allowed:
                return
        elif module == "ansible.builtin.assert":
            if not conditions_hold(arguments.get("that", []), variables):
                outcome.allowed = False
                outcome.fail_msg = arguments.get("fail_msg")
                return
        elif module == "ansible.builtin.include_tasks":
            if arguments != "pve_api.yml":
                pytest.fail(f"the guard includes {arguments!r}, only pve_api.yml is allowed")
            outcome.includes.append(dict(task.get("vars") or {}))
            if response is None:
                pytest.fail("the guard read the VM list although the setting skips the check")
            variables = dict(variables)
            variables["pve_result"] = response
            api_assert = next(
                t["ansible.builtin.assert"] for t in load(PVE_API) if "ansible.builtin.assert" in t
            )
            if not conditions_hold(api_assert["that"], {"pve_result": response}):
                outcome.allowed = False
                outcome.fail_msg = api_assert.get("fail_msg")
                return
        else:
            pytest.fail(f"the guard uses {module!r}, only assert and include_tasks are allowed")


def stopped(rows):
    return {"status": 200, "json": {"data": rows}}


# --- E2E_WORKER_VMID setting -------------------------------------------------

@pytest.mark.parametrize("value", ["", "None", "NONE", "12a", "-5", "0", "0120", "1.5", "120 # worker", None])
def test_invalid_setting_is_refused(value):
    outcome = guard_allows(value)
    assert outcome.allowed is False
    assert "E2E_WORKER_VMID" in outcome.fail_msg
    assert outcome.includes == []


def test_none_setting_skips_the_check():
    outcome = guard_allows("none")
    assert outcome.allowed is True
    assert outcome.fail_msg is None
    assert outcome.includes == []


@pytest.mark.parametrize("content,expected", [
    ("OTHER=1\n", ""),
    ("E2E_WORKER_VMID=\n", ""),
    ("E2E_WORKER_VMID=none\n", "none"),
    ("E2E_WORKER_VMID=120\n", "120"),
])
def test_e2e_vars_setting_template(tmp_path, content, expected):
    env_file = tmp_path / "e2e.env"
    env_file.write_text(content)
    definitions = load(E2E_VARS)
    templar = Templar(loader=DataLoader(), variables={"e2e_env_file": str(env_file)})
    assert templar.template(trust_as_template(definitions["e2e_worker_vmid"])) == expected


# --- E2E_OPENBOT_VMID setting ------------------------------------------------

@pytest.mark.parametrize("openbot_vmid", ["", "None", "NONE", "12a", "-5", "0", "0121", "1.5", "121 # openbot", None])
@pytest.mark.parametrize("worker_vmid", ["none", "120"])
def test_invalid_openbot_setting_is_refused(worker_vmid, openbot_vmid):
    response = stopped([{"vmid": 120, "status": "stopped"}])
    outcome = guard_allows(worker_vmid, response, openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "E2E_OPENBOT_VMID" in outcome.fail_msg
    assert outcome.includes == []


def test_both_settings_none_skip_every_read():
    outcome = guard_allows("none", openbot_vmid="none")
    assert outcome.allowed is True
    assert outcome.fail_msg is None
    assert outcome.includes == []


@pytest.mark.parametrize("content,expected", [
    ("OTHER=1\n", ""),
    ("E2E_OPENBOT_VMID=\n", ""),
    ("E2E_OPENBOT_VMID=none\n", "none"),
    ("E2E_OPENBOT_VMID=121\n", "121"),
])
def test_e2e_vars_openbot_setting_template(tmp_path, content, expected):
    env_file = tmp_path / "e2e.env"
    env_file.write_text(content)
    definitions = load(E2E_VARS)
    templar = Templar(loader=DataLoader(), variables={"e2e_env_file": str(env_file)})
    assert templar.template(trust_as_template(definitions["e2e_openbot_vmid"])) == expected


# --- VM list state -----------------------------------------------------------

@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("row_vmid", [120, "120"])
def test_stopped_worker_vmid_is_allowed(worker_vmid, row_vmid):
    outcome = guard_allows(worker_vmid, stopped([{"vmid": row_vmid, "status": "stopped"}]))
    assert outcome.allowed is True
    assert outcome.includes == [{"pve_method": "GET", "pve_path": "/nodes/{{ e2e_node }}/qemu"}]


@pytest.mark.parametrize("worker_vmid", ["120", 120])
def test_stopped_worker_beside_unrelated_rows_is_allowed(worker_vmid):
    response = stopped([
        {"vmid": 121, "status": "running"},
        {"vmid": worker_vmid, "status": "stopped"},
        {"vmid": 122, "status": "paused"},
    ])
    assert guard_allows(worker_vmid, response).allowed is True


@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("status", ["running", "paused"])
def test_worker_not_stopped_is_refused(worker_vmid, status):
    outcome = guard_allows(worker_vmid, stopped([{"vmid": worker_vmid, "status": status}]))
    assert outcome.allowed is False
    assert "not stopped" in outcome.fail_msg.lower()


@pytest.mark.parametrize("worker_vmid", ["120", 120])
def test_worker_row_without_status_is_refused(worker_vmid):
    assert guard_allows(worker_vmid, stopped([{"vmid": worker_vmid}])).allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
def test_missing_worker_vmid_is_refused(worker_vmid):
    assert guard_allows(worker_vmid, stopped([{"vmid": 1200, "status": "stopped"}])).allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
def test_empty_vm_list_is_refused(worker_vmid):
    assert guard_allows(worker_vmid, stopped([])).allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("rows", [
    [{"vmid": 120, "status": "stopped"}, {"vmid": 120, "status": "stopped"}],
    [{"vmid": 120, "status": "stopped"}, {"vmid": "120", "status": "stopped"}],
])
def test_duplicate_worker_vmid_is_refused(worker_vmid, rows):
    outcome = guard_allows(worker_vmid, stopped(rows))
    assert outcome.allowed is False
    assert "exactly once" in outcome.fail_msg


@pytest.mark.parametrize("worker_vmid", ["120", 120])
def test_duplicate_with_one_running_is_refused(worker_vmid):
    rows = [{"vmid": 120, "status": "stopped"}, {"vmid": "120", "status": "running"}]
    assert guard_allows(worker_vmid, stopped(rows)).allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("status", [403, 500, 595])
def test_api_error_with_a_valid_list_is_refused(worker_vmid, status):
    response = stopped([{"vmid": worker_vmid, "status": "stopped"}])
    response["status"] = status
    assert guard_allows(worker_vmid, response).allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("response", [
    {"status": 200},
    {"status": 200, "json": {}},
    {"status": 200, "json": {"data": None}},
    {"status": 200, "json": {"data": "120"}},
    {"status": 200, "json": {"data": {"vmid": 120, "status": "stopped"}}},
])
def test_unreadable_vm_list_is_refused(worker_vmid, response):
    assert guard_allows(worker_vmid, response).allowed is False


# --- OpenBot VM list state ---------------------------------------------------

@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_stopped_openbot_is_allowed(openbot_vmid, row_vmid):
    outcome = guard_allows("none", stopped([{"vmid": row_vmid, "status": "stopped"}]), openbot_vmid=openbot_vmid)
    assert outcome.allowed is True
    assert outcome.includes == [{"pve_method": "GET", "pve_path": "/nodes/{{ e2e_node }}/qemu"}]


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_both_stopped_beside_unrelated_rows_is_allowed(openbot_vmid, row_vmid):
    response = stopped([
        {"vmid": 9901, "status": "running"},
        {"vmid": 120, "status": "stopped"},
        {"vmid": row_vmid, "status": "stopped"},
        {"vmid": 122, "status": "paused"},
    ])
    outcome = guard_allows("120", response, openbot_vmid=openbot_vmid)
    assert outcome.allowed is True
    expected = {"pve_method": "GET", "pve_path": "/nodes/{{ e2e_node }}/qemu"}
    assert outcome.includes == [expected, expected]


@pytest.mark.parametrize("worker_vmid", ["none", "120"])
@pytest.mark.parametrize("status", ["running", "paused"])
@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_openbot_not_stopped_is_refused(worker_vmid, status, openbot_vmid, row_vmid):
    rows = [{"vmid": row_vmid, "status": status}]
    if worker_vmid != "none":
        rows.insert(0, {"vmid": 120, "status": "stopped"})
    outcome = guard_allows(worker_vmid, stopped(rows), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "OpenBot VM" in outcome.fail_msg
    assert "not stopped" in outcome.fail_msg.lower()


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_openbot_row_without_status_is_refused(openbot_vmid, row_vmid):
    outcome = guard_allows("none", stopped([{"vmid": row_vmid}]), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "OpenBot VM" in outcome.fail_msg


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("rows", [
    [{"vmid": 1210, "status": "stopped"}],
    [],
])
def test_missing_openbot_vmid_is_refused(openbot_vmid, rows):
    outcome = guard_allows("none", stopped(rows), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "E2E_OPENBOT_VMID" in outcome.fail_msg
    assert "exactly once" in outcome.fail_msg


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("rows", [
    [{"vmid": 121, "status": "stopped"}, {"vmid": 121, "status": "stopped"}],
    [{"vmid": 121, "status": "stopped"}, {"vmid": "121", "status": "stopped"}],
    [{"vmid": 121, "status": "stopped"}, {"vmid": 121, "status": "running"}],
])
def test_duplicate_openbot_vmid_is_refused(openbot_vmid, rows):
    outcome = guard_allows("none", stopped(rows), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "exactly once" in outcome.fail_msg


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("response", [
    {"status": 200},
    {"status": 200, "json": {}},
    {"status": 200, "json": {"data": None}},
    {"status": 200, "json": {"data": "121"}},
    {"status": 200, "json": {"data": {"vmid": 121, "status": "stopped"}}},
])
def test_unreadable_vm_list_refuses_the_openbot_check(openbot_vmid, response):
    outcome = guard_allows("none", response, openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "OpenBot VM check fails closed" in outcome.fail_msg


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("status", [403, 500, 595])
def test_api_error_refuses_the_openbot_check(openbot_vmid, status):
    response = stopped([{"vmid": openbot_vmid, "status": "stopped"}])
    response["status"] = status
    outcome = guard_allows("none", response, openbot_vmid=openbot_vmid)
    assert outcome.allowed is False


@pytest.mark.parametrize("worker_vmid", ["120", 120])
@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_running_worker_is_refused_with_openbot_stopped(worker_vmid, openbot_vmid, row_vmid):
    rows = [
        {"vmid": 120, "status": "running"},
        {"vmid": row_vmid, "status": "stopped"},
    ]
    outcome = guard_allows(worker_vmid, stopped(rows), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "worker VM" in outcome.fail_msg
    assert "OpenBot" not in outcome.fail_msg


@pytest.mark.parametrize("openbot_vmid", ["121", 121])
@pytest.mark.parametrize("row_vmid", [121, "121"])
def test_stopped_worker_with_running_openbot_is_refused(openbot_vmid, row_vmid):
    rows = [
        {"vmid": 120, "status": "stopped"},
        {"vmid": row_vmid, "status": "running"},
    ]
    outcome = guard_allows("120", stopped(rows), openbot_vmid=openbot_vmid)
    assert outcome.allowed is False
    assert "OpenBot VM" in outcome.fail_msg
    assert "not stopped" in outcome.fail_msg.lower()


# --- Guard structure and read-only behaviour ---------------------------------

def _all_tasks(tasks):
    for task in tasks:
        yield task
        if "block" in task:
            yield from _all_tasks(task["block"])


def test_guard_is_read_only_and_ordered():
    tasks = list(_all_tasks(load(GUARD)))
    assert sum("block" in task for task in tasks) == 2
    modules = {module_of(task)[0] for task in tasks if module_of(task)[0] != "block"}
    assert modules == {"ansible.builtin.assert", "ansible.builtin.include_tasks"}
    for task in tasks:
        assert not task.get("ignore_errors")
        assert "failed_when" not in task
        assert "rescue" not in task and "always" not in task
    includes = [task for task in tasks if "ansible.builtin.include_tasks" in task]
    assert len(includes) == 2
    for include in includes:
        assert include["ansible.builtin.include_tasks"] == "pve_api.yml"
        assert include["vars"] == {"pve_method": "GET", "pve_path": "/nodes/{{ e2e_node }}/qemu"}
    text = GUARD.read_text()
    for method in ("POST", "PUT", "DELETE"):
        assert method not in text


def test_guard_checks_the_setting_before_the_vm_list():
    tasks = load(GUARD)
    assert "ansible.builtin.assert" in tasks[0]
    assert "E2E_WORKER_VMID" in tasks[0]["ansible.builtin.assert"]["fail_msg"]
    assert "ansible.builtin.assert" in tasks[1]
    assert "E2E_OPENBOT_VMID" in tasks[1]["ansible.builtin.assert"]["fail_msg"]
    assert "block" in tasks[2]
    assert "e2e_worker_vmid" in tasks[2]["when"]
    assert "block" in tasks[3]
    assert "e2e_openbot_vmid" in tasks[3]["when"]
    without = guard_allows("none")
    assert without.includes == []


# --- vm_power.yml include ----------------------------------------------------

GUARD_VMID = {
    "name": "Guard VMID",
    "ansible.builtin.assert": {
        "that": "vmid | int in e2e_allowed_vmids",
        "fail_msg": "refusing to touch VMID {{ vmid }}",
        "quiet": True,
    },
}
POWER_CALL = {
    "name": "Power action on VM {{ vmid }}",
    "ansible.builtin.include_tasks": "pve_api.yml",
    "vars": {
        "pve_method": "POST",
        "pve_path": "/nodes/{{ e2e_node }}/qemu/{{ vmid }}/status/{{ power_action }}",
        "pve_body": "{{ {'timeout': 180, 'forceStop': 1} if power_action == 'shutdown' else {'timeout': 60} }}",
    },
}
WAIT_TASK = {
    "name": "Wait for power action on VM {{ vmid }}",
    "ansible.builtin.include_tasks": "pve_wait_task.yml",
    "vars": {"pve_upid": "{{ pve_result.json.data }}", "pve_task_retries": 60},
}


def test_vm_power_includes_guard_after_vmid_check_and_before_start():
    tasks = load(VM_POWER)
    assert tasks[0] == GUARD_VMID
    assert tasks[1].get("ansible.builtin.include_tasks") == "worker_guard.yml"
    assert tasks[2] == POWER_CALL
    when = tasks[1].get("when")
    assert conditions_hold(when, {"power_action": "start"}) is True
    assert conditions_hold(when, {"power_action": "shutdown"}) is False
    assert "when" not in tasks[2]
    assert "when" not in tasks[3]


def test_vm_power_other_tasks_are_unchanged():
    tasks = load(VM_POWER)
    remaining = [task for task in tasks if task.get("ansible.builtin.include_tasks") != "worker_guard.yml"]
    assert remaining == [GUARD_VMID, POWER_CALL, WAIT_TASK]
