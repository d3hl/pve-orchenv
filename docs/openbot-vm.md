# OpenBot VM

The OpenBot VM is a separate Ubuntu 24.04 guest on the Proxmox hypervisor, created and run
by the operator from `ansible/openbot.yml`. The owner ran the proven steps once, by hand, on
a real host during the go-live on 2026-12-24; each is marked `(proven 2026-12-24)` and they
are listed together under [Proven on a real host](#proven-on-a-real-host). The remaining
steps are still marked `(unproven)` and listed under [Not proven here](#not-proven-here).
Automated tests still prove only the rendered files, templates and the shared module offline
against a fake Proxmox API. All values below are fictional: host names are under
`example.test`, the node is `pve1`, the OpenBot VM is VMID `121` named `openbot-vm`, the
worker VM is VMID `120` named `orca-worker`, the restore-test VM is VMID `131`, and every
address is from TEST-NET-1 (`192.0.2.0/24`).

## What runs where

Only the operator runs `ansible/openbot.yml`; no automated workflow calls it. The playbook
accepts the five actions `provision`, `start`, `destroy`, `configure` and `configure-runner`:

- The role `openbot_vm` runs `provision`, `start` and `destroy` through
  `ansible/roles/openbot_vm/library/pve_worker_vm.py`, which is a symlink to the worker's
  module `ansible/roles/worker_vm/library/pve_worker_vm.py`. It calls the module with
  `vm_type: openbot`: a QEMU VM with the `openbot` tag, 4 cores, 4096 MiB memory, a 60 GiB
  disk, and `onboot` set to `1` at create. The role refuses an empty `OPENBOT_PVE_CA_FILE`
  before the module runs.
- The role `openbot_host` runs `configure` over SSH as `OPENBOT_CI_USER`, from the admin
  machine in `OPENBOT_ADMIN_IPV4`.
- The role `openbot_runner` runs `configure-runner` over SSH as `OPENBOT_CI_USER`, from the
  admin machine in `OPENBOT_ADMIN_IPV4`, in a separate play so `configure` and
  `configure-runner` never run each other's role. It sets up the dedicated `openbot-runner`
  account, its private state folder, its single sudoers rule, and the top-level Handoff
  Folder; installing and registering the runner software stays a manual operator step.
- `ansible/tests/verify_openbot.yml` is the live check for the configured host. It reads
  `config/openbot.env`, connects over SSH as `OPENBOT_CI_USER` from the admin address, and
  reboots the VM once.

The shared module and its visibility proof are the same as for the worker VM; see
[docs/worker-vm.md](worker-vm.md).

## Settings

All settings live in the gitignored `config/openbot.env`. Ansible reads it with the
`ansible.builtin.ini` lookup and `type=properties` (Python `configparser` underneath), so
the file format matters:

- One `KEY=value` per line.
- No quotes: quote characters become part of the value.
- No comment after a value: a `#` after the value becomes part of the value. Comments go on
  their own line starting with `#`.
- No leading spaces: an indented line continues the previous value.
- A key given twice stops the run (`configparser` refuses a duplicate option).

The lifecycle keys are read by `ansible/roles/openbot_vm/defaults/main.yml`. The configure
keys are read by `ansible/roles/openbot_host/defaults/main.yml` and checked by
`ansible/roles/openbot_host/tasks/validate.yml` before any change. The runner key
`OPENBOT_HANDOFF_ROOT` is read by `ansible/roles/openbot_runner/defaults/main.yml` and
checked by `ansible/roles/openbot_runner/tasks/validate.yml` before any change.

| Key | Fictional example | Rule the code enforces |
|---|---|---|
| `OPENBOT_PVE_API_URL` | `https://pve.example.test:8006` | The Proxmox API URL; it must use `https`, name a host, carry no user information, query or fragment, and TLS is always verified against the CA file. End the URL at the port (`https://pve.example.test:8006`) and never add `/api2/json`, because the module appends `/api2/json` to the URL itself (`ansible/roles/worker_vm/library/pve_worker_vm.py` line 229: `target = f"{self.prefix}/api2/json{path}"`, where the prefix is the URL's own path). |
| `OPENBOT_PVE_CA_FILE` | `/etc/pve-orchenv/openbot-ca.pem` | Required. An empty value stops the play before any Proxmox API call with `OPENBOT_PVE_CA_FILE in config/openbot.env is empty. Set it to the Proxmox CA certificate file; the play stops before any Proxmox API call.` The module refuses a path it cannot read before it connects. |
| `OPENBOT_PVE_TOKEN_ID` | `openbot@pve!openbot` | Must look like `user@realm!name`. |
| `OPENBOT_NODE` | `pve1` | The Proxmox node that holds the OpenBot VM. |
| `OPENBOT_VMID` | `121` | The OpenBot VM's VMID. The module refuses `9901`-`9903` and VMIDs below `100`. |
| `OPENBOT_NAME` | `openbot-vm` | The VM name; `destroy` needs it as `openbot_confirm`. |
| `OPENBOT_STORAGE` | `local-lvm` | Storage for the VM's disk and cloud-init drive. |
| `OPENBOT_BRIDGE` | `vmbr0` | The bridge of the VM's virtio NIC. |
| `OPENBOT_IMAGE_VOLID` | `local:import/ubuntu-24.04-openbot.qcow2` | Must match `<storage>:import/<file>.qcow2` or `<storage>:import/<file>.raw`. |
| `OPENBOT_IMAGE_SIZE` | `2147483648` | The exact byte count of the staged image; the module refuses a positive size that differs from the size Proxmox reports. |
| `OPENBOT_CI_USER` | `admin` | The cloud-init user and the SSH user for `configure` and `verify_openbot.yml`. A lowercase login matching `^[a-z_][a-z0-9_-]{0,31}$`, not `root` or `openbotd`. |
| `OPENBOT_SSH_KEY` | `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalOperatorKey admin@example.test` | One line of a supported public key (`ssh-`, `ecdsa-` or `sk-`); the matching private key is used for SSH. |
| `OPENBOT_IPV4_CIDR` | `192.0.2.30/24` | The VM's IPv4 address and prefix; `configure` and `verify_openbot.yml` connect to the address before the slash. |
| `OPENBOT_GATEWAY` | `192.0.2.1` | The IPv4 gateway; `verify_openbot.yml` checks that it is blocked on ports 22, 80, 443 and 8006. |
| `OPENBOT_NAMESERVER` | `192.0.2.53` | The cloud-init nameserver and the only DNS server the firewall allows. |
| `OPENBOT_WORKER_VMID` | `120` | The optional worker VMID for the start rule (see [Commands](#commands)); may be empty only together with `OPENBOT_WORKER_NAME`. |
| `OPENBOT_WORKER_NAME` | `orca-worker` | The optional worker VM name for the start rule; may be empty only together with `OPENBOT_WORKER_VMID`. |
| `OPENBOT_VERSION` | `0.95.0` | The pinned OpenBot release: an exact `x.y.z`. |
| `OPENBOT_APPIMAGE_SHA256` | `0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef` | The release AppImage's SHA-256: 64 lowercase hex characters. |
| `OPENBOT_AUTH_API_URL` | `https://api.openbot.run` | The official account service: an `https` origin with no path, query, user or trailing slash. |
| `OPENBOT_SIGNAL_URL` | `wss://signal.openbot.run/v1/signal` | The official Signal: a `wss` address with optional port and path, without CR or LF. |
| `OPENBOT_NTP_IPV4` | `192.0.2.123` | One IPv4 host address for chrony, not starting with `0.` or `127.`. |
| `OPENBOT_ADMIN_IPV4` | `192.0.2.10` | One IPv4 host address, not starting with `0.` or `127.`; the only address allowed to SSH in and the address from which `configure` runs. |
| `OPENBOT_NEVER_ALLOW` | `192.0.2.1,192.0.2.10,192.0.2.40` | Comma-separated, at least one IPv4 address: unique host addresses other than `0.` or `127.` addresses, never reachable outbound. |
| `OPENBOT_LAN_ALLOW` | *(empty)* | Comma-separated `address:port` pairs, may be empty: unique IPv4 address and TCP port pairs (port 1-65535 without leading zeroes), addresses not in `OPENBOT_NEVER_ALLOW` and not starting with `0.` or `127.`. |
| `OPENBOT_HANDOFF_ROOT` | `/srv/openbot/handoff` | Required for `configure-runner`. An absolute path to the top-level Handoff Folder without a trailing slash or `.` / `..` segments; a missing or malformed value stops `configure-runner` before any change. |

The exact `validate.yml` refusal messages are:

- Ubuntu check: `the OpenBot host must run Ubuntu 24.04; refusing to continue`
- Version and checksum: `OPENBOT_VERSION must be an exact x.y.z release and OPENBOT_APPIMAGE_SHA256 must be 64 lowercase hex characters`
- Account service and Signal addresses: `OPENBOT_AUTH_API_URL must be an https origin and OPENBOT_SIGNAL_URL must be a wss address without CR or LF`
- Resolver, NTP and admin addresses (`OPENBOT_NAMESERVER`, `OPENBOT_NTP_IPV4` and `OPENBOT_ADMIN_IPV4`, which may not start with `0.` or `127.`): `OPENBOT_NAMESERVER, OPENBOT_NTP_IPV4 and OPENBOT_ADMIN_IPV4 must each be one IPv4 host address`
- Admin user: `OPENBOT_CI_USER must be a lowercase login name other than root or openbotd`
- Never-allow list: `OPENBOT_NEVER_ALLOW must list non-empty unique IPv4 host addresses other than 0. and 127. addresses`
- LAN allowlist: `OPENBOT_LAN_ALLOW must list unique IPv4 address:TCP port pairs not in OPENBOT_NEVER_ALLOW`

One complete fictional `config/openbot.env`:

```ini
# config/openbot.env (gitignored). Fictional example values.
OPENBOT_PVE_API_URL=https://pve.example.test:8006
OPENBOT_PVE_CA_FILE=/etc/pve-orchenv/openbot-ca.pem
OPENBOT_PVE_TOKEN_ID=openbot@pve!openbot
OPENBOT_NODE=pve1
OPENBOT_VMID=121
OPENBOT_NAME=openbot-vm
OPENBOT_STORAGE=local-lvm
OPENBOT_BRIDGE=vmbr0
OPENBOT_IMAGE_VOLID=local:import/ubuntu-24.04-openbot.qcow2
OPENBOT_IMAGE_SIZE=2147483648
OPENBOT_CI_USER=admin
OPENBOT_SSH_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFictionalOperatorKey admin@example.test
OPENBOT_IPV4_CIDR=192.0.2.30/24
OPENBOT_GATEWAY=192.0.2.1
OPENBOT_NAMESERVER=192.0.2.53
OPENBOT_WORKER_VMID=120
OPENBOT_WORKER_NAME=orca-worker
OPENBOT_VERSION=0.95.0
OPENBOT_APPIMAGE_SHA256=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
OPENBOT_AUTH_API_URL=https://api.openbot.run
OPENBOT_SIGNAL_URL=wss://signal.openbot.run/v1/signal
OPENBOT_NTP_IPV4=192.0.2.123
OPENBOT_ADMIN_IPV4=192.0.2.10
OPENBOT_NEVER_ALLOW=192.0.2.1,192.0.2.10,192.0.2.40
OPENBOT_LAN_ALLOW=
OPENBOT_HANDOFF_ROOT=/srv/openbot/handoff
```

`OPENBOT_PVE_TOKEN_SECRET` is never in `config/openbot.env`. It comes from the environment
through the `ansible.builtin.env` lookup and is injected by `op run` from
`config/openbot.op.env`, which holds only `OPENBOT_PVE_TOKEN_SECRET=op://<vault>/<item>/<field>`.
The secret must be the UUID Proxmox issued. The module marks it `no_log`, refuses any
non-UUID value before opening a connection, and withholds any response or result that
contains it. Neither `configure` nor `configure-runner` needs or reads a PVE token.

### Proxmox API errors

| Error | Cause and fix |
|---|---|
| `HTTP 501 Method 'GET /api2/json/access/permissions' not implemented` | `OPENBOT_PVE_API_URL` ends in `/api2/json`; remove it so the URL ends at the port. |
| `HTTP 401 Authentication failed!` | Proxmox did not accept the token ID and secret: check `OPENBOT_PVE_TOKEN_ID` and the 1Password field that `config/openbot.op.env` points to for `OPENBOT_PVE_TOKEN_SECRET`. |
| `HTTP 403 Permission check failed` | A grant is missing, not a wrong token; see [Proxmox token](#proxmox-token). |

## Proxmox token

(proven 2026-12-24) Give the OpenBot VM a token of its own, never the worker's, following the pattern
in [Minimum token privileges](worker-vm.md#minimum-token-privileges). The module and its
visibility proof are the same as the worker's.

Stated for the owning user `openbot@pve` and the token `openbot@pve!openbot`, with each grant
given once with `--users` and once with `--tokens`. Every `pveum` command below uses the
fictional example values (VMID `121`, storage `local-lvm` and `local`, bridge `vmbr0`, user
`openbot@pve`, token `openbot@pve!openbot`); replace each of them with your own
`OPENBOT_VMID`, `OPENBOT_STORAGE`, image storage, `OPENBOT_BRIDGE`, user and token in every
command. Grant each role to both the user (`--users`) and the token (`--tokens`).

```sh
# Fictional values: owning user openbot@pve, token openbot@pve!openbot, OpenBot VMID 121.
pveum role add OpenBotAcl --privs "Sys.Audit"
pveum acl modify /access --roles OpenBotAcl --propagate 0 --users openbot@pve
pveum acl modify /access --roles OpenBotAcl --propagate 0 --tokens 'openbot@pve!openbot'

pveum role add OpenBotAudit --privs "VM.Audit"
pveum acl modify /vms --roles OpenBotAudit --propagate 1 --users openbot@pve
pveum acl modify /vms --roles OpenBotAudit --propagate 1 --tokens 'openbot@pve!openbot'

pveum role add OpenBotVm --privs "VM.Audit,VM.Allocate,VM.Config.Disk,VM.Config.CDROM,VM.Config.CPU,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.Config.HWType,VM.Config.Cloudinit,VM.PowerMgmt"
pveum acl modify /vms/121 --roles OpenBotVm --propagate 1 --users openbot@pve
pveum acl modify /vms/121 --roles OpenBotVm --propagate 1 --tokens 'openbot@pve!openbot'

pveum role add OpenBotDisk --privs "Datastore.AllocateSpace"
pveum acl modify /storage/local-lvm --roles OpenBotDisk --propagate 1 --users openbot@pve
pveum acl modify /storage/local-lvm --roles OpenBotDisk --propagate 1 --tokens 'openbot@pve!openbot'

pveum role add OpenBotImage --privs "Datastore.Audit"
pveum acl modify /storage/local --roles OpenBotImage --propagate 1 --users openbot@pve
pveum acl modify /storage/local --roles OpenBotImage --propagate 1 --tokens 'openbot@pve!openbot'

pveum role add OpenBotNet --privs "SDN.Use"
pveum acl modify /sdn/zones/localnetwork/vmbr0 --roles OpenBotNet --propagate 1 --users openbot@pve
pveum acl modify /sdn/zones/localnetwork/vmbr0 --roles OpenBotNet --propagate 1 --tokens 'openbot@pve!openbot'
```

VM write privileges sit only on `/vms/121` (`/vms/<OpenBot VMID>`), so the token can change
only the OpenBot VM. `VM.Audit` on `/vms` lets it see the other guests, which the start
checks need. The worker token gets no grant on `/vms/121`, and this token gets none on the
worker's path. `Sys.Audit` on `/access` is read-only and lets the token read the whole ACL
list, so the visibility proof can refuse a hidden guest instead of working from a partial
list. Do not grant the VM write privileges at `/vms`; keep them scoped to the OpenBot path.

(proven 2026-12-24) Check the token's own effective permissions:

```sh
pveum user token permissions openbot@pve openbot
pvesh get /access/permissions --userid 'openbot@pve!openbot' --output-format json
```

Without `--userid`, `pvesh` shows the caller's permissions, not the token's. The map must
list `/vms` and `/vms/121` with `VM.Audit` set to `1`, `/access` with `Sys.Audit` present
(`0` or `1`), `/storage/local-lvm` with `Datastore.AllocateSpace`, `/storage/local` with
`Datastore.Audit`, and `/sdn/zones/localnetwork/vmbr0` with `SDN.Use`. Before provision, the
map must also show `VM.Allocate` (as well as `VM.Audit`) on `/vms/<OPENBOT_VMID>` (fictional
`/vms/121`) and `Datastore.AllocateSpace` on `/storage/<OPENBOT_STORAGE>` (fictional
`/storage/local-lvm`). A `POST /nodes/<node>/qemu` that returns
`HTTP 403 Permission check failed` and names no path or privilege points to missing
`VM.Allocate` on `/vms/<OPENBOT_VMID>`, typically because the grants were copied with the
example VMID or storage; fix the ACL and rerun the check before provision.

## Image staging

(proven 2026-12-24) `configure` refuses any system other than Ubuntu 24.04 with
`the OpenBot host must run Ubuntu 24.04; refusing to continue`, so stage the Ubuntu 24.04
(noble) cloud image. Download `noble-server-cloudimg-amd64.img`, `SHA256SUMS` and
`SHA256SUMS.gpg` from <https://cloud-images.ubuntu.com/noble/current/> and verify them:

```sh
# On an operator machine, with the Ubuntu noble current checksum files:
gpg --verify SHA256SUMS.gpg SHA256SUMS
sha256sum -c SHA256SUMS --ignore-missing
```

The module accepts only a volume name ending in `.qcow2` or `.raw`, and the Ubuntu cloud
image is qcow2 despite its `.img` name, so copy it to the node under a `.qcow2` name (a
directory storage example):

```sh
# On the Proxmox node:
install -d -m 0750 /var/lib/vz/import
scp noble-server-cloudimg-amd64.img pve1:/var/lib/vz/import/ubuntu-24.04-openbot.qcow2
ssh pve1 sha256sum /var/lib/vz/import/ubuntu-24.04-openbot.qcow2
ssh pve1 stat -c %s /var/lib/vz/import/ubuntu-24.04-openbot.qcow2

# Confirm the storage advertises import content:
pvesh get /nodes/pve1/storage/local/status --output-format json
```

Record the `stat -c %s` output as `OPENBOT_IMAGE_SIZE` and set
`OPENBOT_IMAGE_VOLID=local:import/ubuntu-24.04-openbot.qcow2`. The storage must list
`import` content. `provision` refuses a missing, duplicate or differently sized volume.

## Commands

Run every command from the repository root on the admin machine whose address is
`OPENBOT_ADMIN_IPV4`, because the OpenBot firewall allows SSH only from there. Lifecycle
actions inject `OPENBOT_PVE_TOKEN_SECRET` with `op run`; `configure` and `configure-runner`
need no token and read no PVE token. The five actions are the ones named in the header of
`ansible/openbot.yml`: `provision`, `start` and `configure` were run once during the
go-live on 2026-12-24, while `destroy` and `configure-runner` have not been run yet:

```sh
# provision (proven 2026-12-24)
ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/openbot.op.env -- \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=provision

# start (proven 2026-12-24)
ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/openbot.op.env -- \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=start

# destroy (unproven)
ANSIBLE_CONFIG=ansible/ansible.cfg \
  op run --env-file=config/openbot.op.env -- \
  ansible-playbook ansible/openbot.yml -i localhost, \
  -e openbot_action=destroy -e openbot_confirm=<OpenBot VM name>

# configure (proven 2026-12-24)
ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=configure

# configure-runner (unproven)
ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=configure-runner
```

If the admin login key is not one SSH tries by default (for example
`~/.ssh/id_ed25519_openbot`, fictional), pass `--private-key ~/.ssh/id_ed25519_openbot` to
`ansible-playbook ansible/openbot.yml ... -e openbot_action=configure`,
`ansible-playbook ansible/openbot.yml ... -e openbot_action=configure-runner` and
`ansible-playbook ansible/tests/verify_openbot.yml`, or load it first with
`ssh-add ~/.ssh/id_ed25519_openbot`; otherwise SSH fails with
`Permission denied (publickey)`. Full commands with `--private-key`:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=configure \
  --private-key ~/.ssh/id_ed25519_openbot

ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/openbot.yml -i localhost, -e openbot_action=configure-runner \
  --private-key ~/.ssh/id_ed25519_openbot

ANSIBLE_CONFIG=ansible/ansible.cfg \
  ansible-playbook ansible/tests/verify_openbot.yml \
  --private-key ~/.ssh/id_ed25519_openbot
```

Any other action is refused with
`openbot_action must be provision, start, destroy, configure or configure-runner`.
`configure` and `configure-runner` refuse unless `OPENBOT_IPV4_CIDR` holds one IPv4 host
address and `OPENBOT_CI_USER` a valid admin login, with
`OPENBOT_IPV4_CIDR and OPENBOT_CI_USER in config/openbot.env must hold one IPv4 host address and the admin user`.
`destroy` refuses unless `openbot_confirm` equals `OPENBOT_NAME` and the VM is stopped: shut
the guest down from inside it first.

The start rule on the OpenBot side:

- `start` refuses while e2e guests `9901`-`9903` are not stopped, with
  `refusing to start the OpenBot VM: e2e guests are running: ...`.
- `start` refuses while another guest has `onboot=1`, with
  `refusing to start the OpenBot VM: other guests start on boot: ...`, unless that guest is
  exactly the worker named by `OPENBOT_WORKER_VMID` and `OPENBOT_WORKER_NAME`: a QEMU VM with
  that VMID, that name and the `orca-worker` tag. Both keys empty or absent means no worker
  is exempt; one set without the other is refused before any API call with
  `peer_vmid and peer_name must both be set, or both be empty`.
- `start` refuses when running guests plus the OpenBot VM's 4096 MiB would exceed the
  13312 MiB ceiling, for example
  `refusing to start the OpenBot VM: running guests use ... MiB and 4096 MiB would exceed the 13312 MiB ceiling`.

The worker side has the mirror settings `WORKER_OPENBOT_VMID` and `WORKER_OPENBOT_NAME`;
see [The OpenBot VM beside the worker](worker-vm.md#the-openbot-vm-beside-the-worker).

`configure` runs the role `openbot_host` in this order (proven 2026-12-24):

1. Validate the operator values from `config/openbot.env` in
   `ansible/roles/openbot_host/tasks/validate.yml` before any change: Ubuntu 24.04, the
   pinned version and checksum, the account service and Signal addresses, the resolver, NTP
   and admin addresses, the admin user, `OPENBOT_NEVER_ALLOW` and `OPENBOT_LAN_ALLOW`.
2. Install the packages `nftables`, `chrony` and `curl`.
3. Create the `openbotd` service account (system account, locked password, no extra groups).
4. Write the key-only sshd drop-in for the admin user
   (`/etc/ssh/sshd_config.d/10-openbot-host.conf`: no root login, no password or keyboard
   authentication, `AllowUsers` the admin user, no agent, TCP or X11 forwarding, no tunnel or
   gateway ports) and check it with `sshd -t`.
5. Point chrony at `OPENBOT_NTP_IPV4` and enable it.
6. Disable IPv6 with sysctl; install the nftables ruleset, stop and mask `ufw`, and enable
   and start `nftables`.
7. Write the OpenBot service override
   `/etc/systemd/system/openbot.service.d/50-openbot-host.conf` (which orders OpenBot after
   `nftables.service` and sets `OPENBOT_REMOTE_SIGNAL_URL`) and the update request drop-ins,
   then reload systemd.
8. Download the AppImage from
   `https://github.com/openbot-hub/openbot/releases/download/v<version>/OpenBot-<version>-x86_64.AppImage`
   into `/var/cache/openbot-host/<OPENBOT_APPIMAGE_SHA256>/`, checked against
   `OPENBOT_APPIMAGE_SHA256`, and unpack it with `--appimage-extract`.
9. Run the release setup script
   `/var/cache/openbot-host/<OPENBOT_APPIMAGE_SHA256>/squashfs-root/resources/hosting/openbot-server-setup`
   with the service user `openbotd`, the unpacked directory and `OPENBOT_AUTH_API_URL`.
10. Disable and stop the update timer, stop `openbot-update-request.path`, and restart
    `openbot.service` with the override.
11. Check it: the service has a main PID and its process environment has
    `OPENBOT_REMOTE_SIGNAL_URL=<OPENBOT_SIGNAL_URL>`, `openbot-update.timer` is disabled and
    inactive and not masked, both update request units are inactive with their drop-ins
    loaded, and `openbotd` belongs only to its own group.

Ansible connects to the IP address from `OPENBOT_IPV4_CIDR` (`ansible/openbot.yml` and
`ansible/tests/verify_openbot.yml` use `add_host` with `ansible_host` set to that address),
and Ansible checks SSH host keys. So confirm the VM's host key before the first `configure`
with one manual SSH login as the admin user: connect by address, `ssh admin@192.0.2.30`,
after comparing the fingerprint it offers with the one shown on the VM console (for example
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` run there) `(proven 2026-12-24)`. A key
trusted only under an SSH alias that uses `HostKeyAlias` is stored under the alias, and
Ansible then stops with `No ED25519 host key is known`; trust the key for the address as
well after the same fingerprint comparison. Never turn host key checking off: do not use
`StrictHostKeyChecking=no` or `ANSIBLE_HOST_KEY_CHECKING=False`. The live check is
`ansible/tests/verify_openbot.yml` `(proven 2026-12-24)`:

```sh
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook ansible/tests/verify_openbot.yml
```

It checks the installed OpenBot version, the disabled timer, the blocked update request
units, the running process's Signal address, that the service user cannot reach the LAN on
ports 22, 80, 443 and 8006 (the gateway, every `OPENBOT_NEVER_ALLOW` address and fixed
private ranges) or use sudo, that IPv6 is disabled and that public HTTPS works, then reboots
the VM once and repeats the version, timer, request-unit, Signal and firewall checks.

## Runner account

(unproven) `configure-runner` runs only the `openbot_runner` role (never `openbot_host`),
so the self-hosted GitHub Actions runner can run under its own limited account instead of
the admin account. Before changing anything, `ansible/roles/openbot_runner/tasks/validate.yml`
checks that `OPENBOT_HANDOFF_ROOT` in `config/openbot.env` is an absolute path (no trailing
slash or `.` / `..` segments), that the `openbotd` account and group exist, and that
`/opt/OpenBot/app/resources/cli/openbot-cli.mjs` and `/usr/bin/node` exist on the host.

When those checks pass, `openbot_runner` sets up the lasting access boundary:

- Creates the system account `openbot-runner` with a locked password, home directory
  `/var/lib/openbot-runner`, and `openbotd` as its only supplementary group (so `chmod` on
  shared folders keeps their setgid bit).
- Creates `/var/lib/openbot-runner/state` owned by `openbot-runner:openbot-runner` with mode
  `0700` for the runner's private state file.
- Installs `/etc/sudoers.d/50-openbot-runner` (`root:root`, mode `0440`), checked with
  `visudo -cf` before it is put in place. Its only rule lets `openbot-runner` run
  `/usr/bin/node /opt/OpenBot/app/resources/cli/openbot-cli.mjs` with any arguments as
  `openbotd` without a password. It grants no root access and no other `sudo` command.
- Sets the top-level directory named by `OPENBOT_HANDOFF_ROOT` to owner `openbot-runner`,
  group `openbotd`, and mode `2775` without recursing, leaving existing files inside it
  untouched.

What the `openbot-runner` account may do: run workflow jobs as itself, read and write its
private state directory and shared `openbotd`-group handoff folders, and invoke the OpenBot
CLI as `openbotd` through `sudo -n -u openbotd`. It has no password login, no SSH access
(`AllowUsers` in `sshd` remains limited to `OPENBOT_CI_USER`), and no `sudo` access to
`root` or any other command.

Installing, registering, starting and updating the GitHub Actions runner software remain
manual operator steps (registration requires a short-lived token), as do copying any
existing state file and switching over from a previous runner.

## Signing in

(proven 2026-12-24) After `configure` succeeds, SSH to the VM as the admin user (from the address in
`OPENBOT_ADMIN_IPV4`), run `sudo openbot login`, and enter the code OpenBot sends by email:

```sh
ssh admin@192.0.2.30
sudo openbot login
```

Then sign in to each AI provider you use.

## The official account service

Set `OPENBOT_AUTH_API_URL=https://api.openbot.run` and
`OPENBOT_SIGNAL_URL=wss://signal.openbot.run/v1/signal`. They belong together, because the
official Signal accepts only tickets from the official account service.

`configure` checks only the format of these addresses (an `https` origin with no path or
trailing slash, and a `wss` address, neither with CR or LF), not that they answer. The
account address is passed to the release setup script; the Signal address goes into
`/etc/systemd/system/openbot.service.d/50-openbot-host.conf` as
`OPENBOT_REMOTE_SIGNAL_URL`, and `configure` checks that the running OpenBot process has it.

The official service holds the keys that give access to hosts and sees connection metadata,
while Team data is encrypted end to end. The VM and its firewall are therefore the boundary:
keep nothing on the VM it does not need, and keep the LAN closed except for the allowlist.
The official account service, Signal and the provider sign-ins were used during the go-live on
2026-12-24, including a task sent through them `(proven 2026-12-24)`.

## LAN allowlist

`ansible/roles/openbot_host/templates/nftables.conf.j2` renders one `inet openbot_host`
table with default-drop input, forward and output chains, applied to every process on the
VM. It allows:

- Inbound only SSH (TCP 22) from `OPENBOT_ADMIN_IPV4`; IPv6 is dropped, and loopback and
  established/related traffic are accepted.
- Outbound DNS (UDP and TCP 53) to `OPENBOT_NAMESERVER` and NTP (UDP 123) to
  `OPENBOT_NTP_IPV4`, then each `OPENBOT_LAN_ALLOW` address and TCP port pair.
- Then it drops `OPENBOT_NEVER_ALLOW` and the fixed private and reserved ranges from
  `ansible/roles/openbot_host/vars/main.yml`: `10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `0.0.0.0/8`, `192.0.0.0/24`,
  `198.18.0.0/15`, `224.0.0.0/4` and `240.0.0.0/4`.
- Then it allows public TCP 80, 443, 3478 and 5349 and public UDP 3478 and 16384-65535.

(unproven) To allow one LAN address and port, add a pair such as `192.0.2.50:8443` to
`OPENBOT_LAN_ALLOW`, run `configure`, and check with
`sudo nft list table inet openbot_host` that the ruleset contains
`ip daddr 192.0.2.50 tcp dport 8443 accept`.

The role refuses a pair whose address is in `OPENBOT_NEVER_ALLOW`, a duplicate pair, or an
address starting with `0.` or `127.`, but it does not refuse any port. The owner must never
allow file sharing (445), remote control (3389, 5985) or the coordinator's ports 22, 6768
and 9090, and should list the coordinator and the Proxmox node in `OPENBOT_NEVER_ALLOW`.
`verify_openbot.yml` expects `OPENBOT_GATEWAY` and every `OPENBOT_NEVER_ALLOW` address to be
unreachable on ports 22, 80, 443 and 8006, so never allow the gateway on those ports.

## Updates

Update monthly, and promptly for a security fix, in this order; each step has its check.
All steps are unproven on a real host `(unproven)`.

1. Back up the VM as described in [Backup and restore](#backup-and-restore). Check that the
   new backup is listed for VMID `121` on the backup storage.
2. Set the new `OPENBOT_VERSION` and `OPENBOT_APPIMAGE_SHA256` in `config/openbot.env`. Take
   the checksum of `OpenBot-<version>-x86_64.AppImage` from
   `https://github.com/openbot-hub/openbot/releases/download/v<version>/` and check it
   yourself with `sha256sum`, for example:
   ```sh
   sha256sum OpenBot-0.96.0-x86_64.AppImage
   ```
   Check: the values match `x.y.z` and 64 lowercase hex, which `validate.yml` enforces.
3. Run `configure` (the configure command above). Check: the play ends with `failed=0`; its
   own checks prove the Signal address, the update timer and the update request units.
4. Run `ansible/tests/verify_openbot.yml`. Check: the installed version equals
   `OPENBOT_VERSION` before and after its reboot, and the LAN stays blocked.

Going back to an older release means restoring the backup, because OpenBot's setup script
refuses a version older than the installed one `(unproven)`.

## Why the VM does not update itself

The role disables and stops `openbot-update.timer` and blocks `openbot-update-request.path`
and `openbot-update-request.service` with systemd drop-ins
`/etc/systemd/system/openbot-update-request.path.d/50-openbot-host.conf` and
`/etc/systemd/system/openbot-update-request.service.d/50-openbot-host.conf`. Each drop-in
holds `ConditionPathExists=!/`, which is never true, so systemd skips every start. The update
button in the app may still show, but it must do nothing.

Do not remove the drop-ins and do not mask the units: `configure` and
`verify_openbot.yml` check this exact state (timer disabled and inactive, not masked;
request units inactive with the drop-ins listed in `DropInPaths`). Changing this state by
hand is unproven on a real host `(unproven)`.

## Backup and restore

(proven 2026-12-24) The owner sets up a weekly Proxmox backup job of the whole VM (in the web
interface under Datacenter, Backup, or with `vzdump` using `--storage`, `--mode snapshot` and
`--compress zstd`).

Run one backup manually before every update `(unproven)`; this backup belongs to the monthly
update steps and stays unproven:

```sh
vzdump 121 --storage <backup storage> --mode snapshot --compress zstd
```

Backups hold the OpenBot account sign-in and the AI provider sign-ins, so keep them on
storage only the owner can read, give neither the OpenBot token nor the worker token any
grant there, and never copy a backup off the host unencrypted. Use `--protected 1` (which
needs `--storage`) for the pre-update backup so pruning keeps it `(unproven)`; this protected
backup belongs to the monthly update steps and stays unproven:

```sh
vzdump 121 --storage <backup storage> --mode snapshot --compress zstd --protected 1
```

Restore test, at least after the first backup `(proven 2026-12-24)`:

1. Shut the original VM down from inside. It must stay off, because the copy comes up with
   the same address.
2. Restore the backup to the spare VMID `131`:

   ```sh
   qmrestore <archive> 131 --unique 1 --storage local-lvm
   ```

3. Start it by hand, which bypasses the playbook's start checks:

   ```sh
   qm start 131
   ```

4. Check that OpenBot works: `openbot.service` is active, it is still signed in, an AI
   provider answers, and `verify_openbot.yml` passes against the address (it reads
   `config/openbot.env`, and the original VM is off).
5. Shut the restored VM down and destroy that exact VM by hand after checking its VMID, name
   and tag. It keeps `onboot=1` and the `openbot` tag, so leaving it would make the
   original's `start` refuse. Check with `qm config 131` and destroy it with
   `qm destroy 131`.
6. Start the original VM with the playbook (`-e openbot_action=start`).

## Proven on a real host

The owner ran these steps once, by hand, on a real host during the go-live on 2026-12-24.
They are not tested automatically; they are marked `(proven 2026-12-24)` throughout this
document:

- The Proxmox token, its grants and the permission check.
- Staging and verifying the Ubuntu 24.04 image.
- `provision`, `start` and `configure`.
- The manual host key check before the first `configure`.
- `verify_openbot.yml`.
- `sudo openbot login` with the emailed code.
- The AI provider sign-ins.
- Using the official account service and Signal, including a task sent through them.
- The weekly backup job.
- One restore test.

## Not proven here

The tests only prove the rendered files, templates and the shared module offline against a
fake Proxmox API. These steps are still marked `(unproven)`:

- Destroying the VM through the playbook.
- Running `configure-runner` against a real host.
- Adding an `OPENBOT_LAN_ALLOW` pair, rerunning `configure` and checking its nftables rule.
- The monthly update steps, including the `--protected 1` backup.
- Going back to an older release by restoring a backup.
- Changing the blocked update units by hand.
