# AGENTS.md

## Project

pve-orchenv provisions Proxmox VE 9 on bare metal. A PXE boot server (TFTP + nginx + the
answer service, one Podman pod) boots the stock installer over iPXE. The installer posts
its system info to the answer service, which matches the NIC MAC against the inventory
and returns a rendered `answer.toml` or nothing. After install, Ansible configures the
nodes: base, network (with automatic rollback), cluster create/join, storage and access.
The design is in `docs/superpowers/specs/2026-11-06-pve-bare-metal-provisioning-design.md`.

## Contract Master workflow

Automated work arrives through the Contract Master workflow. Before planning or editing,
explicitly read the issue and latest HANDOFF from Linear (project PVE Orchestration Env),
and the task's read-only Contract Master context bundle (verify its recorded source
commit and digest) with the shared workflow, security and contract guidance inside it.
Links alone do not load those files.

Claude investigates and plans; DeepSeek implements and tests; Antigravity independently
verifies and reviews; the Codex GitHub App approves and merges. Send results to the
coordinator. Only the manager writes Linear. Humans handle escalations. Follow the task's
allowed scope, acceptance criteria and required checks. Issues for this repository carry
exactly one `repo:pve-orchenv` label.

Registered checks (offline apart from PyPI and Ansible Galaxy, no credentials; each
builds a fresh Python 3.12 venv in a temporary directory outside the checkout):

- `test`: `pip install -r requirements-dev.txt -e bootserver/answer`, then
  `pytest -q -p no:cacheprovider bootserver/answer/tests`.
- `lint`: `pip install -r requirements-dev.txt`, then
  `ANSIBLE_CONFIG=ansible/ansible.cfg ANSIBLE_VAULT_PASSWORD_FILE=<throwaway file> ansible-lint ansible/`
  and `yamllint .`. The throwaway password only satisfies `ansible.cfg`; lint never
  decrypts the vault.

Work test-first: for each plan step, write the failing test, run it and see it fail,
make the smallest change that passes, then run the required checks. Report check output
as evidence; never claim a check passed without running it. When a test fails
unexpectedly, find the cause before changing code.

## Commands

Use Python 3.12. Run commands from the repository root.

- Dev venv: `make venv` (creates `.venv`, installs `requirements-dev.txt` and the answer
  package in editable mode).
- Tests: `make test` (pytest for `bootserver/answer/tests`).
- Lint: `make lint` (ansible-lint for `ansible/`, yamllint for all YAML). Without
  `config/vault-pass`, set `ANSIBLE_VAULT_PASSWORD_FILE` to a temporary file as the
  `lint` check does.

Operator-only targets (never run them in a task; they need podman, the vault password,
SSH keys or real hosts): `make build`, `make check`, `make bootserver-*`, `make e2e-*`
and any `ansible-playbook` run.

## Layout

- `bootserver/answer/`: Flask answer service. `inventory.py` loads and lints the
  inventory, `render.py` renders `answer.toml` and the first-boot script (disk filters
  select exactly the listed serials, otherwise `DiskMismatch`), `secrets.py` reads the
  vault, `state.py` records served hosts, `app.py` holds the routes (any doubt returns
  404, never an answer). Templates are in `answer/templates/`; tests and fixtures in
  `tests/`.
- `ansible/site.yml`: plays in order base, network, cluster (create, then join one node
  at a time), storage, access.
- `ansible/roles/`: `base`, `network`, `cluster`, `storage`.
- `ansible/tasks/`: shared task files (Proxmox API calls, VM lifecycle, diagnostics).
- `ansible/tests/`: `verify_*.yml` playbooks that check configured nodes.
- `ansible/e2e_*.yml`: nested PVE test VMs on the e2e hypervisor.
- `build/`: PXE build pipeline (`build/README.md` explains it and the boot spike).
- `bootserver/`: boot server pod definition and `bootserver.sh`.
- `inventory/`, `config/`, `versions.env`: site data, the encrypted vault and pinned
  build inputs. Operator-owned.

## Conventions

- Ansible: fully qualified module names, named tasks, idempotent changes; destructive
  steps fail closed when state is unclear. Keep ansible-lint at the `production`
  profile with no new skips.
- YAML: two-space indentation; lines up to 160 characters (`.yamllint`).
- Python: type hints, small functions, standard library first; add a test for every
  behavior change in `bootserver/answer/tests`.
- Use conventional commit subjects (`feat(ansible): …`, `fix(answer): …`). PRs explain
  behavior changes, link the Linear issue and list validation results.

## Boundaries

Always:
- Read a file before editing it and keep changes within the requested task.
- Use fictional values in tests and fixtures (example MACs, `CHANGEME-*` serials,
  made-up private IPs).

Ask first unless already authorized by the task:
- Adding dependencies or Ansible collections, changing pinned versions, adding a
  playbook, or changing lint configuration.
- Deleting files.

Never:
- Run anything that reaches real or e2e hosts, the hypervisor, the boot server or the
  network: playbooks, `make build/check/bootserver-*/e2e-*`, SSH or the Proxmox API.
- Read, decrypt, re-encrypt or edit `inventory/group_vars/all/vault.yml`; read
  `config/vault-pass`, `config/*.env` or `config/ssh/`; expose or commit secrets. This
  repository is public.
- Put real hostnames, MACs, serials, IPs or tokens from a live site into the repository.
- Push directly to `main`, force-push, or rewrite history.

<!-- BEGIN BEADS INTEGRATION v:1 profile:full hash:bacef91e -->
## Issue Tracking with bd (beads)

**IMPORTANT**: This project uses **bd (beads)** for ALL issue tracking. Do NOT use markdown TODOs, task lists, or other tracking methods.

### Why bd?

- Dependency-aware: Track blockers and relationships between issues
- Git-friendly: Dolt-powered version control with native sync
- Agent-optimized: JSON output, ready work detection, discovered-from links
- Prevents duplicate tracking systems and confusion

### Quick Start

**Check for ready work:**

```bash
bd ready --json
```

**Create new issues:**

```bash
bd create "Issue title" --description="Detailed context" -t bug|feature|task -p 0-4 --json
bd create "Issue title" --description="What this issue is about" -p 1 --deps discovered-from:bd-123 --json
```

**Claim and update:**

```bash
bd update <id> --claim --json
bd update bd-42 --priority 1 --json
```

**Complete work:**

```bash
bd close bd-42 --reason "Completed" --json
```

### Issue Types

- `bug` - Something broken
- `feature` - New functionality
- `task` - Work item (tests, docs, refactoring)
- `epic` - Large feature with subtasks
- `chore` - Maintenance (dependencies, tooling)

### Priorities

- `0` - Critical (security, data loss, broken builds)
- `1` - High (major features, important bugs)
- `2` - Medium (default, nice-to-have)
- `3` - Low (polish, optimization)
- `4` - Backlog (future ideas)

### Workflow for AI Agents

1. **Check ready work**: `bd ready` shows unblocked issues
2. **Claim your task atomically**: `bd update <id> --claim`
3. **Work on it**: Implement, test, document
4. **Discover new work?** Create linked issue:
   - `bd create "Found bug" --description="Details about what was found" -p 1 --deps discovered-from:<parent-id>`
5. **Complete**: `bd close <id> --reason "Done"`

### Quality
- Use `--acceptance` and `--design` fields when creating issues
- Use `--validate` to check description completeness

### Lifecycle
- `bd defer <id>` / `bd supersede <id>` for issue management
- `bd stale` / `bd orphans` / `bd lint` for hygiene
- `bd human <id>` to flag for human decisions
- `bd formula list` / `bd mol pour <name>` for structured workflows

### Sync

bd stores issue history in Dolt:

- Each write auto-commits to Dolt history
- Use `bd dolt push`/`bd dolt pull` for remote sync
- Do not treat `.beads/issues.jsonl` as the sync protocol

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

### Important Rules

- ✅ Use bd for ALL task tracking
- ✅ Always use `--json` flag for programmatic use
- ✅ Link discovered work with `discovered-from` dependencies
- ✅ Check `bd ready` before asking "what should I work on?"
- ❌ Do NOT create markdown TODO lists
- ❌ Do NOT use external issue trackers
- ❌ Do NOT duplicate tracking systems

For more details, see README.md and https://github.com/gastownhall/beads/blob/main/docs/getting-started/quickstart.md.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.

<!-- END BEADS INTEGRATION -->

<!-- BEGIN BEADS CODEX SETUP: generated by bd setup codex -->
## Beads Issue Tracker

Use Beads (`bd`) for durable task tracking in repositories that include it. Use the `beads` skill at `.agents/skills/beads/SKILL.md` (project install) or `~/.agents/skills/beads/SKILL.md` (global install) for Beads workflow guidance, then use the `bd` CLI for issue operations.

### Quick Reference

```bash
bd ready                # Find available work
bd show <id>            # View issue details
bd update <id> --claim  # Claim work
bd close <id>           # Complete work
bd prime                # Refresh Beads context
```

### Rules

- Use `bd` for all task tracking; do not create markdown TODO lists.
- Run `bd prime` when Beads context is missing or stale. Codex 0.129.0+ can load Beads context automatically through native hooks; use `/hooks` to inspect or toggle them.
- Keep persistent project memory in Beads via `bd remember`; do not create ad hoc memory files.

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.
<!-- END BEADS CODEX SETUP -->
