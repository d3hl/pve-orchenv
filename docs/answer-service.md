# Answer service HTTP interface

The answer service is the Flask application built by `create_app` in
`bootserver/answer/answer/app.py`. Gunicorn serves it on `127.0.0.1:8000`; nginx, on the
boot server's HTTP port, proxies the six routes below (`/boot/<mac>`, `/answer`,
`/first-boot/<name>`, `/done/<name>`, `/reset/<name>` and `/status`). Examples here use
the fixture values base URL `http://10.0.10.5:8080`, MAC `AA:BB:CC:DD:EE:01` and host
`pve1`.

A host's install state moves `new` -> `served` -> `installed`. It is stored per host in
the JSON state file written atomically by `state.py`; a host absent from the file is
`new`. The inventory is reloaded on every request, and an unreadable or malformed
inventory fails closed. Flask refuses a request body over 1 MiB (`MAX_CONTENT_LENGTH`)
with `413` and a wrong method with `405`; neither response runs a route or writes an
audit line. A denial written by a route has an empty body.

## GET /boot/<mac>

The iPXE boot gate (`boot.ipxe` asks this before loading the installer). It is
read-only: it never changes a host's install state.

Request: `GET /boot/<mac>` with the boot NIC's MAC in the path, for example
`GET /boot/AA:BB:CC:DD:EE:01`. The value is normalised, so `aa-bb-cc-dd-ee-01` and
`aabbccddee01` match the same host.

Success: `200` with media type `text/plain` and body `install` followed by a newline,
audit outcome `install`. This is returned only when the host passes the same
eligibility checks that `POST /answer` applies before rendering, so `/answer` can still
refuse (for example with `disk-mismatch`) if rendering fails.

Statuses:

- `400`, empty body, outcome `bad-request`: `normalize_mac` rejects the path value.
- `404`, empty body, one of:
  - `unknown-mac`: no inventory host has this MAC; the audit `host` field is `null`.
  - `ambiguous-mac`: more than one host has this MAC; the audit `host` field is the
    list of their names.
  - `invalid-host`: the inventory cannot be read, or the inventory lint reports an
    error that names this host, its MAC or its `mgmt_ip`.
  - `install-disabled`: the host is present but has `install: false`.
  - `already-installed`: the host's state is `installed`.
  - `state-error`: the state file is unreadable or one of its records is invalid.
  - `internal-error`: any other exception; a second audit line records only the
    exception type.
- `405` for any method other than `GET` (Flask; no audit line).
- `413` if the request carries a body over 1 MiB (Flask; no audit line).

The eligibility order used by `eligible()` is: `unknown-mac`, `ambiguous-mac`,
`invalid-host` (lint errors), `install-disabled`, `already-installed`.

## POST /answer

Request: the Proxmox installer's JSON system-info payload. The body is parsed with
`force=True`, so the `Content-Type` header is not checked. MACs are read from
`network_interfaces[].mac`, normalised, and invalid entries are skipped.

Success: `200` with media type `application/toml` and the rendered `answer.toml` body,
audit outcome `served`. The host is marked `served` before the answer is returned.

Statuses:

- `400`, empty body, outcome `bad-request`: the body is not JSON, or it yields no valid
  MAC.
- `404`, empty body, one of:
  - `unknown-mac`: no inventory host has any of the MACs.
  - `ambiguous-mac`: the MACs match more than one host.
  - `invalid-host`: the inventory cannot be read; the matched host has inventory lint
    errors; or rendering raises `ValueError`, `KeyError` or `TypeError` (for example an
    invalid hostname or a missing group variable).
  - `install-disabled`: the matched host has `install: false`.
  - `already-installed`: the matched host's state is `installed`.
  - `disk-mismatch`: the host's `root_disks` serials do not select exactly the listed
    disks (`DiskMismatch` from `select_disks`), so no answer can be rendered safely.
  - `state-error`: the state file could not be read, or `mark_served` failed. No answer
    is returned.
  - `internal-error`: any other exception; a second audit line records only the
    exception type.
- `413` if the body is over 1 MiB (Flask, before the route runs; no audit line).
- `405` for any method other than `POST` (Flask; no audit line).

## Fail-closed behaviour

On every error `/boot` and `/answer` return `400` or `404` (or Flask's `413`/`405`),
never `500` and never an answer. An `answer.toml` is returned only after the host has
been marked `served`. The state-changing routes are different: `/done` and `/reset`
return `500` when their state write fails, because the caller must know the transition
did not happen.

## GET /first-boot/<name>

Request: `GET /first-boot/<name>` for a host name from the inventory, for example
`GET /first-boot/pve1`.

Success: `200` with media type `text/x-shellscript` and the rendered first-boot script,
audit outcome `first-boot`. The route does not change install state.

Statuses:

- `404`, empty body, outcome `unknown-host`: the name is not in the inventory, or the
  inventory cannot be read.
- `404`, empty body, outcome `invalid-host`: `render_first_boot` raises `ValueError`
  (for example an inventory hostname that is not a valid hostname).
- `500`: an unexpected exception from the template is not caught by this route.
- `405` for any method other than `GET`, and `413` for a body over 1 MiB (Flask; no
  audit lines).

## POST /done/<name>

Request: `POST /done/<name>`, sent by the first-boot script after the host has
installed and rebooted, for example `POST /done/pve1`. Marks the host `installed`.

Success: `200` with media type `application/json` and body
`{"host": "pve1", "outcome": "done"}`.

Statuses:

- `404`, empty body, outcome `unknown-host`: the name is not in the inventory, or the
  inventory cannot be read.
- `500`, empty body, outcome `state-error`: the state write raises `StateError`,
  `ValueError` or `OSError`.
- `500`: any other unexpected exception is not caught by this route.
- `405` for any method other than `POST`, and `413` for a body over 1 MiB (Flask; no
  audit lines).

## POST /reset/<name>

Request: `POST /reset/<name>`, for example `POST /reset/pve1`. Resets the host's state
to `new`.

Success: `200` with media type `application/json` and body
`{"host": "pve1", "outcome": "reset"}`.

Statuses: the same as `POST /done/<name>`, with outcome `reset` on success:
`404` `unknown-host`, `500` `state-error` when the state write raises `StateError`,
`ValueError` or `OSError`, an uncaught unexpected exception as `500`, plus Flask's
`405` and `413` without an audit line.

A reset alone never reinstalls a host: the host also needs `install: true` in the
inventory and a network boot. `/reset` and `/status` are unauthenticated and reachable
by anything that can reach the HTTP port, so keep the boot network trusted (see
`build/README.md`).

## GET /status

Request: `GET /status`.

Success: `200` with media type `application/json` and a body mapping every inventory
host name to an object with `inventory_install` (the inventory's `install` value),
`state` (`new` when the host is absent from the state file) and `last_seen` (an ISO
timestamp or `null`).

Statuses:

- `503` with body `inventory unreadable` followed by a newline, when the inventory
  cannot be read.
- `503` with body `state unreadable` followed by a newline, when `StateStore.all`
  raises `StateError`.
- `500`: an unexpected exception (for example an `OSError` other than a missing state
  file) is not caught by this route.
- `405` for any method other than `GET`, and `413` for a body over 1 MiB (Flask).

The route writes no audit line.

## Audit log

Every request that reaches a route except `/status` writes one JSON line to stderr
through the `answer.audit` logger. The line has these keys:

- `ts`: UTC time in ISO format, to the second.
- `route`: the route that handled the request (`/boot`, `/answer`, `/first-boot`,
  `/done` or `/reset`).
- `macs`: the normalised MAC list; empty for the name routes and for a bad `/boot`
  value.
- `host`: the host name, the list of names for `ambiguous-mac`, or `null`.
- `outcome`: one of the values in the table below.

An `internal-error` outcome also writes an error line with the keys `route` and
`error` (the exception type name, never its message).

| Outcome | Route(s) |
| --- | --- |
| `install` | `/boot` |
| `served` | `/answer` |
| `first-boot` | `/first-boot` |
| `done` | `/done` |
| `reset` | `/reset` |
| `unknown-mac` | `/boot`, `/answer` |
| `ambiguous-mac` | `/boot`, `/answer` |
| `invalid-host` | `/boot`, `/answer`, `/first-boot` |
| `install-disabled` | `/boot`, `/answer` |
| `already-installed` | `/boot`, `/answer` |
| `disk-mismatch` | `/answer` |
| `state-error` | `/boot`, `/answer`, `/done`, `/reset` |
| `bad-request` | `/boot`, `/answer` |
| `unknown-host` | `/first-boot`, `/done`, `/reset` |
| `internal-error` | `/boot`, `/answer` |

`/status`, Flask's `405` and `413` responses, and the `500` returned by `/done` or
`/reset` for an uncaught exception write no audit line.
