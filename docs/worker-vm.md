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

## Worker VM lifecycle

`ansible/worker.yml` runs the role `worker_vm`, whose role-local module
`ansible/roles/worker_vm/library/pve_worker_vm.py` provisions, starts or destroys the
single operator worker VM. Only the operator runs this playbook. Nothing in the automated
workflow calls it, and the module never runs a playbook, downloads an image or contacts a
host other than the Proxmox API URL in the operator's environment file.

The playbook accepts exactly one action, `worker_action`:

| Action | What it does |
|---|---|
| `provision` | creates the VM from a staged image, or fixes safely fixable drift on the matching VM |
| `start` | starts the stopped worker VM after the e2e, `onboot` and memory checks pass |
| `destroy` | destroys the stopped worker VM after an explicit name confirmation |

Every action first refuses the e2e VMIDs (`9901`, `9902`, `9903`) and VMIDs below `100`,
then proves that the token can audit every guest, then finds the VM by VMID, name and the
`orca-worker` tag. A VM whose VMID, name or tag does not all match is refused. An
unchanged rerun reports `changed: false`; safely fixable drift is fixed only while the VM
is stopped, and any other drift is an error.

### Configuration

`ansible/roles/worker_vm/defaults/main.yml` reads the operator values from the gitignored
`config/worker.env`. Use fictional values
like these in the file; the addresses are TEST-NET-1 documentation addresses:

```ini
# config/worker.env (gitignored). Fictional example values.
WORKER_PVE_API_URL=https://pve.example.test:8006
WORKER_PVE_CA_FILE=/etc/pve-orchenv/pve-ca.pem
WORKER_PVE_TOKEN_ID=worker@pve!orca
WORKER_NODE=pve1
WORKER_VMID=120
WORKER_NAME=orca-worker
WORKER_STORAGE=local-lvm
WORKER_BRIDGE=vmbr0
WORKER_IMAGE_VOLID=local:import/debian-13-worker.qcow2
WORKER_IMAGE_SIZE=2147483648
WORKER_CI_USER=orca
WORKER_SSH_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalOperatorKey orca@example
WORKER_IPV4_CIDR=192.0.2.20/24
WORKER_GATEWAY=192.0.2.1
WORKER_NAMESERVER=192.0.2.53
```

The token secret is **not** in that file. Store it in 1Password and let `op run` inject
it as `WORKER_PVE_TOKEN_SECRET`, keeping `ANSIBLE_CONFIG` in the environment:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/worker.op.env -- \
  ansible-playbook ansible/worker.yml -i localhost, -e worker_action=provision
```

`config/worker.op.env` holds only `WORKER_PVE_TOKEN_SECRET=op://<vault>/<item>/<field>`
references. The token secret must be the UUID Proxmox issued. The module marks the
secret `no_log`, withholds any response or result that contains it, refuses anything
other than a UUID secret or a malformed token ID before it opens a connection, and
always verifies TLS against `WORKER_PVE_CA_FILE`; no option weakens certificate
checking. The tests never read `config/worker.env` or the 1Password reference file.

### Image staging

The module never downloads an image. Stage exactly one volume on storage whose content
list includes `import`, then record the vendor's signed checksum and the exact byte size:

```sh
# On an operator machine, with the vendor's signed checksum files:
gpg --verify SHA256SUMS.sig SHA256SUMS
sha256sum -c SHA256SUMS --ignore-missing

# On the Proxmox node (directory storage example):
install -d -m 0750 /var/lib/vz/import
scp debian-13-worker.qcow2 pve1:/var/lib/vz/import/debian-13-worker.qcow2
ssh pve1 sha256sum /var/lib/vz/import/debian-13-worker.qcow2
ssh pve1 stat -c %s /var/lib/vz/import/debian-13-worker.qcow2

# Confirm the storage advertises import content:
pvesh get /nodes/pve1/storage/local/status --output-format json
```

Set `WORKER_IMAGE_VOLID` to the exact volume name (`local:import/debian-13-worker.qcow2`)
and `WORKER_IMAGE_SIZE` to the recorded byte count. `provision` refuses when the volume is
missing, appears more than once, has another size, or the storage does not list `import`.

### Minimum token privileges

The token needs these privileges. VM write privileges belong on `/vms/<worker VMID>`
only; storage and bridge privileges are separate grants on their own paths.

**Audit must be effective on the worker path and the ACL list must be readable.**
Every action first reads `GET /access/permissions` and `GET /access/acl` for the token
itself. The guard refuses unless the map has propagating `VM.Audit` on `/vms`,
propagating `VM.Audit` on every `/vms/<id>` it reports, and `Sys.Audit` on `/access`
(propagation `0` is enough because the guard only reads `/access` itself). It then
refuses unless the ACL is a complete, well-formed list with an entry at `/vms` or `/`,
an entry at `/access` or `/`, and a permission-map entry with propagating `VM.Audit`
for every listed `/vms/<id>` path. Proxmox replaces the privileges inherited from
`/vms` with the ACL on `/vms/<worker VMID>`, so a write-only role there without
`VM.Audit` hides the VM from the guard and every action refuses. Without `Sys.Audit`,
Proxmox returns a restricted or empty ACL list, so the guard also refuses.

State every grant for the owning user and for the privilege-separated token separately,
with the propagation shown:

```sh
# Fictional values: owning user worker@pve, token worker@pve!orca, worker VMID 120.
pveum role add OrcaWorkerAcl --privs "Sys.Audit"
pveum acl modify /access --roles OrcaWorkerAcl --propagate 0 --users worker@pve
pveum acl modify /access --roles OrcaWorkerAcl --propagate 0 --tokens 'worker@pve!orca'

pveum role add OrcaWorkerAudit --privs "VM.Audit"
pveum acl modify /vms --roles OrcaWorkerAudit --propagate 1 --users worker@pve
pveum acl modify /vms --roles OrcaWorkerAudit --propagate 1 --tokens 'worker@pve!orca'

pveum role add OrcaWorkerVm --privs "VM.Audit,VM.Allocate,VM.Config.Disk,VM.Config.CDROM,VM.Config.CPU,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.Config.HWType,VM.Config.Cloudinit,VM.PowerMgmt"
pveum acl modify /vms/120 --roles OrcaWorkerVm --propagate 1 --users worker@pve
pveum acl modify /vms/120 --roles OrcaWorkerVm --propagate 1 --tokens 'worker@pve!orca'

pveum role add OrcaWorkerDisk --privs "Datastore.AllocateSpace"
pveum acl modify /storage/local-lvm --roles OrcaWorkerDisk --propagate 1 --users worker@pve
pveum acl modify /storage/local-lvm --roles OrcaWorkerDisk --propagate 1 --tokens 'worker@pve!orca'

pveum role add OrcaWorkerImage --privs "Datastore.Audit"
pveum acl modify /storage/local --roles OrcaWorkerImage --propagate 1 --users worker@pve
pveum acl modify /storage/local --roles OrcaWorkerImage --propagate 1 --tokens 'worker@pve!orca'

pveum role add OrcaWorkerNet --privs "SDN.Use"
pveum acl modify /sdn/zones/localnetwork/vmbr0 --roles OrcaWorkerNet --propagate 1 --users worker@pve
pveum acl modify /sdn/zones/localnetwork/vmbr0 --roles OrcaWorkerNet --propagate 1 --tokens 'worker@pve!orca'
```

Do not grant the VM write privileges at `/vms`; keep them scoped to `/vms/<worker VMID>`.
The image storage needs `Datastore.Audit` through `OrcaWorkerImage`, and the bridge needs
`SDN.Use` through `OrcaWorkerNet`. The `/access` grant is read-only, but `Sys.Audit` there lets the token read the whole ACL list,
with every user's and token's entries, not only its own.

The proof fails closed. It refuses a missing or malformed permission map, missing
`VM.Audit` on `/vms`, `/access` without `Sys.Audit`, a `/vms/<id>` path without
propagating `VM.Audit`, an ACL that is not a list, is empty, has a malformed or
incomplete entry, omits `/vms` or `/access`, lists a `/vms/<id>` path that the map does
not show with `VM.Audit`, or contains `NoAccess` at `/pool` or below. Such overrides
make every action refuse, because this design does not evaluate pool membership for
the token.

Before operating, check the token's own effective map instead of assuming the grants:

```sh
pveum user token permissions worker@pve orca
pvesh get /access/permissions --userid 'worker@pve!orca' --output-format json
```

Without `--userid`, `pvesh` shows the caller's permissions, not the token's.
`/access/permissions` must list `/vms` and `/vms/<worker VMID>` with `VM.Audit` set to
`1`, and `/access` with `Sys.Audit` present (`0` or `1`).

| Call | Minimum privilege |
|---|---|
| `GET /access/permissions` | none (the token reads its own permissions) |
| `GET /access/acl` | `Sys.Audit` on `/access`; the list is read-only |
| `GET /nodes/{node}/qemu` and `/nodes/{node}/lxc` | `VM.Audit` on `/vms`, propagating |
| `GET /nodes/{node}/qemu/{vmid}/config` and `/nodes/{node}/lxc/{vmid}/config` | `VM.Audit` on `/vms`, propagating |
| `GET /nodes/{node}/storage/{storage}/status` | `Datastore.Audit` on the image storage |
| `GET /nodes/{node}/storage/{storage}/content?content=import` | `Datastore.Audit` on the image storage |
| `POST /nodes/{node}/qemu` | `VM.Allocate`, `VM.Config.Disk`, `VM.Config.CDROM`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Network`, `VM.Config.Options`, `VM.Config.HWType`, `VM.Config.Cloudinit`; `Datastore.AllocateSpace` on the VM storage; `Datastore.Audit` on the image storage; `SDN.Use` on the bridge |
| `PUT /nodes/{node}/qemu/{vmid}/config` | the matching `VM.Config.*` privileges (Disk, CPU, Memory, Network, Options, Cloudinit, HWType) |
| `PUT /nodes/{node}/qemu/{vmid}/resize` | `VM.Config.Disk` and `Datastore.AllocateSpace` |
| `POST /nodes/{node}/qemu/{vmid}/status/start` | `VM.PowerMgmt` |
| `DELETE /nodes/{node}/qemu/{vmid}` | `VM.Allocate` |
| `GET /nodes/{node}/tasks/{upid}/status` | the token's own task only |

No `Sys.AccessNetwork` privilege is needed or requested.

### Commands

Run from the repository root with the operator's environment file in place. Every
command injects the secret through `op run` and keeps `ANSIBLE_CONFIG`:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/worker.op.env -- \
  ansible-playbook ansible/worker.yml -i localhost, -e worker_action=provision

ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/worker.op.env -- \
  ansible-playbook ansible/worker.yml -i localhost, -e worker_action=start

ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/worker.op.env -- \
  ansible-playbook ansible/worker.yml -i localhost, \
  -e worker_action=destroy -e worker_confirm=<worker name>
```

`destroy` refuses unless `worker_confirm` equals the VM name (`WORKER_NAME`, for
example `orca-worker`), and it refuses a VM that is not stopped: shut the guest down
from inside it first.

To rebuild the worker VM, shut it down, then run `destroy`, restore the grants on
`/vms/<worker VMID>`, and run `provision` and `start` in that order:

```sh
# Fictional values again: token worker@pve!orca, owning user worker@pve, VMID 120.
pveum acl modify /vms/120 --roles OrcaWorkerVm --propagate 1 --users worker@pve
pveum acl modify /vms/120 --roles OrcaWorkerVm --propagate 1 --tokens 'worker@pve!orca'
```

`destroy` removes the VM together with its own ACLs, so only the `/vms/<worker VMID>`
grants are gone; the `/vms`, `/access`, storage and bridge grants survive. The
`/access` grant survives `destroy` for the user and the token, so the ACL list stays
readable for the replacement. `provision` uses the storage and bridge grants to create
the replacement. Restore the worker path's `VM.Audit` and VM write privileges before
rerunning `provision`; the audit grant on `/vms` is not affected.

### An interrupted create

`provision` never silently replaces a VM. If the create task or the operator is
interrupted, a rerun finds the existing VM and refuses while it is locked, reporting the
lock. Inspect the node's task list and the partial VM by hand (`qm status 120`,
`qm config 120`, `pvesh get /nodes/pve1/qemu/120/config`), wait for the lock to clear,
and if the VM cannot be repaired, destroy that exact VM by hand after checking its VMID,
name and tag, restore the grants on `/vms/<worker VMID>` as in the rebuild steps (the
deletion removes them; the `/access` grant survives), then rerun `provision`.

### Lifecycle limits

- A `NoAccess` ACL at `/pool` or below makes every action refuse, regardless of the
  principal or the pool membership. Remove such an override instead of relying on it;
  keep write privileges at `/vms/<worker VMID>`.
- The operator runs one lifecycle command at a time. No lock enforces that; two
  concurrent runs could race.
- A VM started outside the playbook bypasses the e2e, `onboot` and memory checks.
- Nothing in this document has been proven on a real host.
