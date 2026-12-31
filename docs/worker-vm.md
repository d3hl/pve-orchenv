# Worker VM and e2e starts

The e2e nodes run on the same hypervisor as the worker VM, but not at the same time. A host
reboot can start the worker while an e2e run expects the nodes to have the hypervisor to
themselves. `ansible/tasks/worker_guard.yml` therefore refuses every e2e VM start while the
worker VM is running, or while that cannot be proven. The guard also refuses every e2e VM
start while the OpenBot VM runs, or while that cannot be proven.

## Setting

`E2E_WORKER_VMID` in `config/e2e.env` holds the worker VM's VMID (for example `120`).

| Value | Meaning |
|---|---|
| a plain positive number | check that VMID before every e2e VM start |
| `none` | skip the check: the operator states that no worker VM exists |
| empty, or anything else that is not a plain number | refuse every e2e VM start |

The check reads the VM list from the e2e Proxmox API. It continues only when exactly one
listed VM has that VMID with status `stopped`. It never changes the worker VM.

## OpenBot VM setting

`E2E_OPENBOT_VMID` in `config/e2e.env` holds the OpenBot VM's VMID (for example `121`).

| Value | Meaning |
|---|---|
| a plain positive number | check that VMID before every e2e VM start |
| `none` | skip the check: the operator states that no OpenBot VM exists |
| empty, or anything else that is not a plain number | refuse every e2e VM start |

The check reads the same VM list and continues only when exactly one listed VM has that
VMID with status `stopped`. It never changes the OpenBot VM. Both the worker check and the
OpenBot check must pass before a start.

After this change e2e starts are refused until the operator adds `E2E_OPENBOT_VMID` to
`config/e2e.env` (use `none` until the OpenBot VM exists). `config/e2e.env.example` does
not list `E2E_OPENBOT_VMID` yet.

## Refusals

| Case | What to do |
|---|---|
| `E2E_WORKER_VMID` is empty or invalid | set it to the worker VM's VMID, or `none` if no worker VM exists |
| the VMID is not listed | check the VMID and that the e2e API token can see the worker VM |
| the VMID is listed more than once | fix the duplicate VM or use the correct VMID |
| the VM has any status other than `stopped` | shut the worker VM down before starting e2e VMs |
| the VM list or API response is unreadable | check the e2e API token, node and Proxmox API availability |
| `E2E_OPENBOT_VMID` is empty or invalid | set it to the OpenBot VM's VMID, or `none` if no OpenBot VM exists |
| the OpenBot VMID is not listed | check the VMID and that the e2e API token can see the OpenBot VM |
| the OpenBot VMID is listed more than once | fix the duplicate VM or use the correct VMID |
| the OpenBot VM has any status other than `stopped` | shut the OpenBot VM down before starting e2e VMs |
| an unreadable VM list or API response refuses both checks | check the e2e API token, node and Proxmox API availability |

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
| `start` | starts the stopped worker VM after the e2e, `onboot` and memory checks in [The OpenBot VM beside the worker](#the-openbot-vm-beside-the-worker) pass |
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
WORKER_CI_USER=admin
WORKER_SSH_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalOperatorKey orca@example
WORKER_IPV4_CIDR=192.0.2.20/24
WORKER_GATEWAY=192.0.2.1
WORKER_NAMESERVER=192.0.2.53
WORKER_OPENBOT_VMID=121
WORKER_OPENBOT_NAME=openbot-vm
```

`WORKER_PVE_CA_FILE` is required: an empty or whitespace-only value stops the play before
any Proxmox API call. The role checks only that the value is set; the module refuses a path
it cannot read before it connects.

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

### The OpenBot VM beside the worker

`ansible/roles/worker_vm/defaults/main.yml` reads `WORKER_OPENBOT_VMID` and
`WORKER_OPENBOT_NAME` from `config/worker.env`. Both keys empty or absent means no OpenBot VM
is configured beside the worker. Otherwise both must be set: one key without the other is
refused by `parse_peer` with `peer_vmid and peer_name must both be set, or both be empty`.
The VMID must be a plain positive number, not `9901`-`9903` or below `100`; the name must be
a safe VM name; and both must differ from `WORKER_VMID` and `WORKER_NAME`.

The `start` action in `ansible/roles/worker_vm/library/pve_worker_vm.py` refuses while e2e
guests `9901`-`9903` run (`refusing to start the worker VM: e2e guests are running: ...`),
while any other guest has `onboot=1` (`refusing to start the worker VM: other guests start on boot: ...`)
unless that guest is exactly the configured OpenBot VM (a QEMU VM with that VMID, that name
and the `openbot` tag), and when running guests plus the worker's 8192 MiB would exceed the
13312 MiB ceiling. Worker and OpenBot together need 12288 MiB, so they fit only when nothing
else runs; the remaining 1024 MiB is all that is left before the ceiling refuses the start.
A running OpenBot VM is not exempt from the memory check. The OpenBot side mirrors this with
`OPENBOT_WORKER_VMID` and `OPENBOT_WORKER_NAME` in the [OpenBot VM runbook](openbot-vm.md).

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

## Worker host configuration

After the VM exists, one deliberate operator run turns it into the sandboxed Orca worker
host. Run it from the coordinator address, because SSH and the worker service are allowed
only from `WORKER_COORDINATOR_IPV4`; `configure` connects as `admin` and reads no PVE token:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/worker.yml -i localhost, -e worker_action=configure \
  --private-key ~/.ssh/worker_admin_example
```

`configure` and `ansible/tests/verify_worker.yml` log in as `admin` with the private key
that matches `WORKER_SSH_KEY`. Pass it with `--private-key` as shown (the path is a
fictional example), or load it into a running ssh-agent first (`ssh-add ~/.ssh/worker_admin_example`)
and leave `--private-key` out. SSH offers only its default key names (such as
`~/.ssh/id_ed25519`) on its own, so a key under another name with no agent fails at
Gathering Facts with `Permission denied (publickey)`.

The first `configure` run logs in with the key cloud-init installed from `WORKER_SSH_KEY`.
From then on the role's sshd drop-in sets `AuthorizedKeysFile /etc/ssh/authorized_keys/%u`,
so sshd reads `admin`'s keys only from `/etc/ssh/authorized_keys/admin`, which the role
writes from `WORKER_SSH_KEY`. A key added any other way, for example by cloud-init to
`~admin/.ssh/authorized_keys`, no longer logs in; change `WORKER_SSH_KEY` and rerun
configure to replace the admin key.

The role `worker_host` reads these additional keys from the same gitignored
`config/worker.env`. `WORKER_NAMESERVER` is the only resolver the worker may use, because
cloud-init already configured it. The node version is fixed to the 24 line; all artifacts
are fetched over HTTPS and checked against a 64-character lowercase SHA-256.

```ini
# Fictional example values for config/worker.env.
WORKER_COORDINATOR_IPV4=192.0.2.10
WORKER_NAMESERVER=192.0.2.53
WORKER_NTP_IPV4=192.0.2.123
WORKER_SITE_PREFIXES=203.0.113.0/24
WORKER_COURIER_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalCourierKey courier@example.test
WORKER_NODE_VERSION=24.1.0
WORKER_NODE_URL=https://artifacts.example.test/node-<version>-linux-x64.tar.xz
WORKER_NODE_SHA256=1111111111111111111111111111111111111111111111111111111111111111
WORKER_OPENCODE_URL=https://artifacts.example.test/opencode-<version>-linux-x64.tar.gz
WORKER_OPENCODE_SHA256=2222222222222222222222222222222222222222222222222222222222222222
WORKER_ORCA_URL=https://artifacts.example.test/orca-<version>-linux-x64.tar.gz
WORKER_ORCA_SHA256=3333333333333333333333333333333333333333333333333333333333333333
```

`WORKER_SITE_PREFIXES` is a comma-separated list of IPv4 networks; an empty value blocks
only the fixed ranges. `WORKER_SSH_KEY` is the admin key and `WORKER_COURIER_KEY` the
read-only courier key. The configure run stops before any change when the coordinator,
resolver or NTP value is missing or malformed, when a key is not one allowed key line, or
when an artifact URL or checksum is wrong. No such value can widen a firewall rule.

### Accounts

| Account | Purpose | Rights |
|---|---|---|
| `admin` | operator, created by cloud-init | passwordless sudo through cloud-init's rule in `/etc/sudoers.d/90-cloud-init-users`, not `wheel`; key-only SSH from the coordinator |
| `worker` | runs the Orca service | no login shell, no home, no wheel, no sudo, no Docker |
| `courier` | fetches results into the coordinator | group `worker`, bash, loopback-only TCP forward to the service |

The role never creates or edits `admin`. It checks that `admin` exists and that `/etc/sudoers.d/90-cloud-init-users` holds cloud-init's line `admin ALL=(ALL) NOPASSWD:ALL`, reading the file without changing it. The AlmaLinux 10 GenericCloud image's cloud-init gives its default user the groups `adm` and `systemd-journal`, not `wheel`, and grants passwordless sudo through that file; `wheel`'s own sudo rule would ask for a password, and `admin` has none.

### Host files

The service state lives under `/var/lib/orca-worker`: `repos` and `worktrees` are `0750`
worker:worker so the courier can read through group `worker`, while `config`, `data`,
`cache`, `state` and `orca-serve` are `0700`. The courier's context directory is
`/srv/orca-context` (`0750` courier:worker) and `/srv` stays root-owned. The journal is
capped at 1G, chrony uses only the named NTP server, and `/etc/ssh/authorized_keys` holds
the two keys with root ownership. Runtimes are unpacked root-owned under
`/opt/orca-worker`; no runtime path is owned or writable by `worker`. The Orca tarball
ships private (`0700`) directories such as `resources/`, so after unpacking the role sets
`go-w,go+rX` recursively on the Node.js, OpenCode and Orca trees: every tree is readable and traversable
by every user, including `worker`, and writable only by root (setuid bits and owner rights are
unchanged). The distribution `python3` is Python 3.12 and provides venv.

The role also links `/opt/orca-worker/bin/opencode2` to the pinned OpenCode binary, the
command Orca's `opencode2` agent starts, and installs two root-owned `0644` configuration
files inside worker-owned `0700` directories. `/var/lib/orca-worker/config/opencode/opencode.json`
pins the model `opencode-go/deepseek-v4.1-flash` (the OpenCode Go subscription) and holds
no credentials. `/var/lib/orca-worker/config/git/config` sets the commit identity
`contract-master DeepSeek worker <d3-worker@d3hl.invalid>` and adds no credential helper.
The owner stores an OpenCode Go service account key (not a personal key) outside the role,
after the first `worker_action=configure` run (which creates `worker` and installs
`opencode2`) and before the worker takes any task. Log in to the VM as `admin` and,
as `worker`, run `opencode2 auth login` with the service's working directory and
environment, then choose OpenCode:

```sh
sudo -u worker /usr/bin/env -C /var/lib/orca-worker -i HOME=/var/lib/orca-worker \
  XDG_CONFIG_HOME=/var/lib/orca-worker/config XDG_DATA_HOME=/var/lib/orca-worker/data \
  XDG_CACHE_HOME=/var/lib/orca-worker/cache XDG_STATE_HOME=/var/lib/orca-worker/state \
  PATH=/opt/orca-worker/bin:/usr/bin opencode2 auth login
```

OpenCode keeps the key in `$XDG_DATA_HOME/opencode/opencode.db`, so a login without
`XDG_DATA_HOME=/var/lib/orca-worker/data` stores it where the service never reads it.
The key never goes into this repository, the role or its templates. Without the key
OpenCode falls back to `opencode/big-pickle` without an error, and the live check reads
only the configured model, so confirm with the same environment that `opencode2 models`
lists the pinned model itself. Resume tasks only when this check prints `1`:

```sh
sudo -u worker /usr/bin/env -C /var/lib/orca-worker -i HOME=/var/lib/orca-worker \
  XDG_CONFIG_HOME=/var/lib/orca-worker/config XDG_DATA_HOME=/var/lib/orca-worker/data \
  XDG_CACHE_HOME=/var/lib/orca-worker/cache XDG_STATE_HOME=/var/lib/orca-worker/state \
  PATH=/opt/orca-worker/bin:/usr/bin opencode2 models | grep -cx 'opencode-go/deepseek-v4.1-flash'
```

### Service

`orca-worker.service` runs as `worker:worker` with all settings in the unit file. It
requires `nftables.service`, writes only `/var/lib/orca-worker`, drops all capabilities and
new privileges, and limits itself to 6G memory (5G high), 1024 tasks and 350% CPU.
`MemoryDenyWriteExecute` is deliberately off because Node needs a JIT.
System calls outside `@system-service` fail with an error (`SystemCallErrorNumber=EPERM`)
instead of killing the process, because the TypeScript 7 compiler tries `fanotify_init` when
it starts and works without it.

`configure` first runs Orca's selection entry (`orcad-local-serve-selection-entry.js`) once
as `worker`. That run unpacks the worker-owned server runtime under
`/var/lib/orca-worker/orca-serve/orcad-artifacts/` and prints exactly one
`ORCA_SERVE_RUNTIME` line naming that Node runtime and `orcad-server.js`. Configure refuses
to install the unit unless the line appears once and both paths lie under that directory.
The unit then runs that Node runtime with `orcad-server.js` on `127.0.0.1:6792`; the
selection entry itself exits after unpacking, so it cannot be the service.

The minimal AlmaLinux GenericCloud image ships none of Electron's shared libraries.
`orca-ide` (Orca 1.4.281) is an Electron binary and links them even when it runs as Node
(`ELECTRON_RUN_AS_NODE=1`), so the role installs them: `nspr`, `nss`, `gtk3` and the rest
of its package list. The live check in `verify_worker.yml` runs `ldd` only against
the installed runtimes: `orca-ide`, `/opt/orca-worker/bin/node` and
`/opt/orca-worker/bin/opencode`. It does not run `ldd` against the selected Node
executable under `orcad-artifacts`. Configure waits for the listener (up to 60
seconds) after any pending service restart, then fails unless
`orca-worker` is active, running, has a main PID and has not restarted; the message tells
the operator to read `journalctl -u orca-worker`.

### Firewall

One `nftables` table, `inet worker_host`, is loaded atomically. All three chains default to
drop. IPv6 is dropped after loopback and disabled with sysctl. Input accepts only the
coordinator on TCP 22, plus loopback and established traffic. Output accepts only loopback,
established traffic, DNS to `WORKER_NAMESERVER`, NTP to `WORKER_NTP_IPV4`, and public TCP
80 and 443 after the blocked set. The blocked set always contains `10.0.0.0/8`,
`172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `0.0.0.0/8`,
`192.0.0.0/24`, `198.18.0.0/15`, `224.0.0.0/4` and `240.0.0.0/4`, followed by
`WORKER_SITE_PREFIXES`; none of these ranges can be removed through inventory.

### SELinux and the sandbox

SELinux stays enforcing. A root-started service normally runs unconfined, so
SELinux does not confine the worker; the sandbox is systemd hardening plus the nftables
firewall. The live check proves the resulting capabilities, writes, LAN denial, resource
limits and reboot behaviour.

The server runtime is unpacked under `/var/lib/orca-worker/orca-serve/orcad-artifacts/`,
where files are labelled `var_lib_t`. SELinux does not let a systemd service execute
`var_lib_t` files and does not log the denial, so the unit failed with 203/EXEC. The role
installs `policycoreutils-python-utils` and `python3-libsemanage`, adds a persistent
file-context rule with `semanage fcontext` (only when the local rule list does not
already have it) that labels as `bin_t` both `orcad-artifacts/<platform>/runtimes/<node>/bin`
and Orca 1.4.292's nested
`orcad-artifacts/<platform>/orca-server-<version>-<platform>/runtimes/<node>/bin`, and
configure makes sure the new all-files rule is present before removing the old
all-files rule. It runs `restorecon -R` on the artifacts tree after every runtime
selection so a new Orca version's runtime is labelled too. The rest of `/var/lib/orca-worker` stays `var_lib_t`.

`configure` keeps Orca's upgrade drop-ins and reads each `*.conf` in
`/etc/systemd/system/orca-worker.service.d` in filename order. Each drop-in must be
a root-owned regular file that group and others cannot write. It refuses worker
drop-ins in other systemd locations, including `/run`, dash-prefix, alias and
service-wide drop-in directories. It also refuses lines ending in a backslash,
a carriage return or other unsupported control characters, sections other than
`[Service]`, settings before the first `[Service]` line, and multiple commands on
a single `ExecStart` line. A final `ExecStart=` reset with no replacement command
is an error.

A drop-in that sets `User=` or `Group=` to anything but `worker`, or that sets
`ExecStartPre=`, `ExecStartPost=` or `ExecReload=`, is refused with a message
naming the file and the setting. The refusal message shows the scanner's text
whether it arrives on stdout or stderr, including over SSH where stderr also
carries the connection-close notice. Configure does not start or restart the
service when any of these checks fails.

Configure checks the resolved runtime and each effective `ExecStart` runtime
in this order. Each must be a plain absolute path under
`/var/lib/orca-worker/orca-serve/orcad-artifacts/`. After `restorecon`, the expected
label from `matchpathcon -n` and the target label from
`stat --dereference --format=%C` must both show `bin_t`. The `stat` command follows
symlinks so it checks the file systemd will execute. Configure then checks that
each runtime prints a Node version in a transient `systemd-run` service as `worker`,
with `NoNewPrivileges=yes` and a 30-second runtime limit.

Configure rechecks drop-in names and contents before installing the unit and
again after reload. The scanner returns only each drop-in's path and SHA-256 plus
the parsed `ExecStart` paths, and its tasks run with `no_log`, so drop-in contents
are never written to the play output or logs. Before starting or restarting the
worker, configure verifies that systemd loaded the managed unit, the same drop-in
paths and the checked `ExecStart` paths, and checks the loaded unit's `User`,
`Group`, `ExecStartPre`, `ExecStartPost` and `ExecReload` through `busctl`. If that
loaded-unit check refuses, configure runs `systemctl disable`, `systemctl stop` and
`systemctl daemon-reload` for `orca-worker.service` as separate steps that a unit
load error cannot skip, then fails with a message that says whether all three worked
or names each step that failed; fix the drop-in and rerun configure.
If a drop-in changed instead, finish the upgrade or edit and rerun configure.

### Collecting results

The courier fetches by full object ID, never a branch name, and never runs repository
commands on the worker:

```sh
git fetch courier@orca-worker-host:/var/lib/orca-worker/worktrees/<repo>/<name> <full 40-character commit SHA>
git cat-file -e <full 40-character commit SHA>^{commit}
```

Pin the worker host key before fetching. Read the ED25519 fingerprint from the VM console,
then scan the key exactly once into a file, fingerprint that same file, and install that
same file's key under a stable alias:

```sh
ssh-keyscan -t ed25519 192.0.2.20 > worker-hostkey.scan
ssh-keygen -lf worker-hostkey.scan    # must match the console fingerprint
sed 's/^192[.]0[.]2[.]20/orca-worker-host/' worker-hostkey.scan >> ~/.ssh/known_hosts
```

Add the alias to `~/.ssh/config` so every documented connection uses the pinned key with
strict checking:

```
Host orca-worker-host
  HostName 192.0.2.20
  HostKeyAlias orca-worker-host
  StrictHostKeyChecking yes
```

Use the alias for administration as well as the fetch:

```sh
ssh admin@orca-worker-host
```

After a rebuild the key changes: remove the old pin with `ssh-keygen -R orca-worker-host`,
read the new fingerprint from the console, and repeat the same single-scan procedure.
Do not disable host-key checking.

### Live check and updates

Run the live check from the repository root after configure and after every deliberate
update. It fails first when `worker` cannot read the Orca runtime (`test -r` on
`resources/app.asar` and `test -x` on `orca-ide`, run as `worker` through `runuser`), then
when the service is not running with a main PID, and when `ldd` reports a missing library
for `orca-ide`, `node` or `opencode`. It rejects capabilities,
system or context writes, LAN reachability, wrong resource
limits, a non-loopback listener, enabled IPv6 and a failed reboot, and it checks that the
worker runs OpenCode 2.1.4, reads the pinned model and reports the worker git identity.
It uses the same admin key as `configure`:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/tests/verify_worker.yml --private-key ~/.ssh/worker_admin_example
```

Updates are a deliberate operator run of `worker_action=configure` with new pinned versions
or checksums, followed by a fresh live check. No automated workflow configures or updates
the worker.

To switch an already-active worker to another OpenCode provider or model, put its key in
place first, because `configure` repins the model at once, starts the service again and
does not stop the worker from taking tasks. Hold task dispatch through the switch: pause
the coordinator automation that dispatches to this worker. Then store the new key with the
`opencode2 auth login` command in "Host files", and only then rerun `worker_action=configure`
and the live check. Resume tasks only after the `opencode2 models` check in "Host files",
run with the same environment, prints `1`: the live check reads only the configured
model, not the provider.

### Not proven here

Orca 1.4.281 and OpenCode on AlmaLinux 10 under these settings is proven by the owner at
activation. This repository only proves the rendered files and the check playbook offline.
