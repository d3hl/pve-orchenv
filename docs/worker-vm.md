# Worker VM and e2e starts

The e2e nodes run on the same hypervisor as the worker VM, but not at the same time. A host
reboot can start the worker while an e2e run expects the nodes to have the hypervisor to
themselves. `ansible/tasks/worker_guard.yml` therefore refuses every e2e VM start while the
worker VM is running, or while that cannot be proven.

## Setting

`E2E_WORKER_VMID` in `config/e2e.env` holds the worker VM's VMID (for example `120`).

| Value | Meaning |
|---|---|
| a plain positive number | check that VMID before every e2e VM start |
| `none` | skip the check: the operator states that no worker VM exists |
| empty, or anything else that is not a plain number | refuse every e2e VM start |

The check reads the VM list from the e2e Proxmox API. It continues only when exactly one
listed VM has that VMID with status `stopped`. It never changes the worker VM.

## Refusals

| Case | What to do |
|---|---|
| `E2E_WORKER_VMID` is empty or invalid | set it to the worker VM's VMID, or `none` if no worker VM exists |
| the VMID is not listed | check the VMID and that the e2e API token can see the worker VM |
| the VMID is listed more than once | fix the duplicate VM or use the correct VMID |
| the VM has any status other than `stopped` | shut the worker VM down before starting e2e VMs |
| the VM list or API response is unreadable | check the e2e API token, node and Proxmox API availability |

A VM that the e2e API token cannot see is missing from the list, so the start is refused.

## Limits

The guard runs before every e2e VM start and only for starts; shutdowns are not checked.
Starting a VM by hand in the Proxmox interface bypasses the guard entirely.
