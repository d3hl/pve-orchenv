"""The GitHub Actions CI workflow must run `make lint` and `make test` as the `pve-orchenv CI` Check."""
from pathlib import Path
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_workflow() -> dict:
    assert WORKFLOW.is_file(), f"Missing CI workflow: {WORKFLOW}"
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML 1.1 parses unquoted `on:` as boolean True.
    triggers = workflow.get("on") if "on" in workflow else workflow.get(True)
    assert isinstance(triggers, dict), "Workflow must define an `on` trigger mapping"
    return triggers


def test_ci_workflow_triggers_on_push_and_pr_to_main():
    triggers = _triggers(_load_workflow())
    assert "main" in triggers["push"]["branches"]
    assert "main" in triggers["pull_request"]["branches"]


def test_ci_workflow_exposes_exact_check_name():
    workflow = _load_workflow()
    jobs = workflow["jobs"]
    check_names = [job.get("name", job_id) for job_id, job in jobs.items()]
    assert "pve-orchenv CI" in check_names


def test_ci_workflow_runs_lint_and_test_without_secrets():
    raw_text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in raw_text

    workflow = _load_workflow()
    ci_job = next(
        job for job_id, job in workflow["jobs"].items()
        if job.get("name", job_id) == "pve-orchenv CI"
    )
    run_blocks = [step["run"] for step in ci_job["steps"] if "run" in step]
    combined = "\n".join(run_blocks)
    assert "make venv" in combined
    assert "make lint" in combined
    assert "make test" in combined
    assert "ANSIBLE_VAULT_PASSWORD_FILE" in combined


def test_ci_workflow_uses_minimal_permissions():
    workflow = _load_workflow()
    perms = workflow.get("permissions")
    assert perms == {"contents": "read"}
