# Answer service HTTP interface

The answer service is the Flask application built by `create_app` in
`bootserver/answer/answer/app.py`. Gunicorn serves it on `127.0.0.1:8000`; nginx, on the
boot server's HTTP port, proxies the six routes below (`/boot/<mac>`, `/answer`,
`/first-boot/<name>`, `/done/<name>`, `/reset/<name>` and `/status`). Examples here use
the fixture values base URL `http://10.0.10.5:8080`, MAC `AA:BB:CC:DD:EE:01` and host
`pve1`.

A host's install state moves `new` -> `served` -> `installed`. It is stored per host in
the JSON state file written atomically by `state.py`; a host absent from the file is
`new`. A view reloads the inventory only when it reaches inventory resolution (the
`inventory()` helper). Requests that return before that point do not load it: an invalid
`/boot` MAC and an `/answer` body with no valid MAC are refused first, and
framework-handled `OPTIONS` and wrong-method requests never enter a view. An unreadable
or malformed inventory fails closed once a view does load it.

Flask enforces `MAX_CONTENT_LENGTH` (1 MiB) only when a view reads the request body. Of
the six routes only `/answer` does, through `request.get_json` (`app.py:118`), so only
`/answer` can return `413`: Flask raises it after the view is entered and before the view
writes an audit line. `/boot`, `/first-boot`, `/done`, `/reset` and `/status` never read
the body, so a body over 1 MiB is ignored there; an oversized `/done` or `/reset` still
performs its state transition.

Flask answers `OPTIONS` on all six paths itself with an empty `200` (`text/html`) and no
audit line. On the `GET` routes it answers `HEAD` by running the `GET` view and
suppressing the response body, so `HEAD` writes the same audit line as `GET` (`/status`
never audits). Any other method returns Flask's `405` HTML page without an audit line.
Denials returned by a route have an empty body and the default `text/html` media type of
a bare `Response`; Flask's `405`, `413` and default uncaught-exception `500` pages are
HTML as well.

## GET /boot/<mac>

The iPXE boot gate (`boot.ipxe` asks this before loading the installer). It is
read-only: it never changes a host's install state.

Request: `GET /boot/<mac>` with the boot NIC's MAC in the path, for example
`GET /boot/AA:BB:CC:DD:EE:01`. The value is normalised, so `aa-bb-cc-dd-ee-01` and
`aabbccddee01` match the same host. A request body is ignored.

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
  - `state-error`: the state file is unreadable or is not a JSON object, or the record
    for the matched host is invalid. `StateStore.get` validates only the matched host's
    record, so a malformed record for another host does not by itself prevent
    `install`.
  - `internal-error`: any other exception; an error line records only the exception
    type.
- `405` for a method other than `GET` or `HEAD`; `OPTIONS` returns an empty `200`.
  Flask handles these responses, which write no audit line.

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
  - `state-error`: the state file could not be read, the record for the matched host is
    invalid, or `mark_served` failed. No answer is returned.
  - `internal-error`: any other exception; an error line records only the exception
    type.
- `413` if the body is over 1 MiB: Flask raises it while `request.get_json` reads the
  body, after the view is entered but before it writes an audit line. The response is
  Flask's HTML error page.
- `405` for a method other than `POST`; `OPTIONS` returns an empty `200`. Flask handles
  these responses, which write no audit line.

## Fail-closed behaviour

For every error the route itself handles, `/boot` returns `400` or `404`, and `/answer`
returns `400` or `404`; neither returns `500` and neither returns an answer. Flask can
also answer on these paths with its own framework responses, which carry no answer and
write no audit line: `405` for a method other than the one `/boot` or `/answer` accepts,
and `413` when `/answer` reads a body over 1 MiB. An `answer.toml` is
returned only after the host has been marked `served`. The state-changing routes are
different: `/done` and `/reset` return `500` when their state write fails (with audit
outcome `state-error`), because the caller must know the transition did not happen, and
an uncaught exception there returns Flask's default `500` HTML page without an audit
line.

## GET /first-boot/<name>

Request: `GET /first-boot/<name>` for a host name from the inventory, for example
`GET /first-boot/pve1`. A request body is ignored.

Success: `200` with media type `text/x-shellscript` and the rendered first-boot script,
audit outcome `first-boot`. The route does not change install state.

Statuses:

- `404`, empty body, outcome `unknown-host`: the name is not in the inventory, or the
  inventory cannot be read.
- `404`, empty body, outcome `invalid-host`: `render_first_boot` raises `ValueError`
  (for example an inventory hostname that is not a valid hostname).
- `500`: an unexpected exception from the template is not caught by this route. Flask
  returns its default `500` HTML page, and because `_log` is never reached, no audit
  line is written.
- `405` for a method other than `GET` or `HEAD`; `OPTIONS` returns an empty `200`.
  Flask handles these responses, which write no audit line.

## POST /done/<name>

Request: `POST /done/<name>`, sent by the first-boot script after the host has
installed and rebooted, for example `POST /done/pve1`. Marks the host `installed`. The
request body is ignored, including a body over 1 MiB: the transition still happens.

Success: `200` with media type `application/json` and body
`{"host": "pve1", "outcome": "done"}`.

Statuses:

- `404`, empty body, outcome `unknown-host`: the name is not in the inventory, or the
  inventory cannot be read.
- `500`, empty body, outcome `state-error`: the state write raises `StateError`,
  `ValueError` or `OSError`.
- `500`: any other unexpected exception is not caught by this route. Flask returns its
  default `500` HTML page without an audit line.
- `405` for a method other than `POST`; `OPTIONS` returns an empty `200`. Flask handles
  these responses, which write no audit line.

## POST /reset/<name>

Request: `POST /reset/<name>`, for example `POST /reset/pve1`. Resets the host's state
to `new`. The request body is ignored, including a body over 1 MiB: the transition
still happens.

Success: `200` with media type `application/json` and body
`{"host": "pve1", "outcome": "reset"}`.

Statuses: the same as `POST /done/<name>`, with outcome `reset` on success:
`404` `unknown-host`, `500` `state-error` when the state write raises `StateError`,
`ValueError` or `OSError`, an uncaught unexpected exception as Flask's `500` HTML page
without an audit line, plus `405` for a method other than `POST` and an empty `200` for
`OPTIONS` (Flask; no audit line).

A reset alone never reinstalls a host: the host also needs `install: true` in the
inventory and a network boot. `/reset` and `/status` are unauthenticated and reachable
by anything that can reach the HTTP port, so keep the boot network trusted (see
`build/README.md`).

## GET /status

Request: `GET /status`. A request body is ignored, including a body over 1 MiB.

Success: `200` with media type `application/json` and a body mapping every inventory
host name to an object with `inventory_install` (the inventory's `install` value),
`state` (the state record's `state` value, `new` when the host is absent from the state
file, its record is not a JSON object, or the record has no `state` key) and `last_seen`
(the record's `last_seen` value, or `null` when that key is absent). This route does not
validate individual state records or `last_seen` values: it passes dictionary fields
through and defaults absent fields, so a state file that is a JSON object but has
malformed field values can still produce a successful `200` response containing those
values.

Statuses:

- `503` with media type `text/html` and body `inventory unreadable` followed by a
  newline, when the inventory cannot be read.
- `503` with media type `text/html` and body `state unreadable` followed by a newline,
  when `StateStore.all` raises `StateError`.
- `500`: an unexpected exception (for example an `OSError` other than a missing state
  file) is not caught by this route. Flask returns its default `500` HTML page without
  an audit line.
- `405` for a method other than `GET` or `HEAD`; `OPTIONS` returns an empty `200`.
  Flask handles these responses, which write no audit line.

The route writes no audit line.

## Audit log

A request writes one audit line only when its view reaches `_log`. `/status` never does.
Some requests enter a view but return before logging: an `/answer` body over 1 MiB
returns `413` while `request.get_json` reads it, and uncaught exceptions in
`/first-boot`, `/done` and `/reset` return Flask's default `500` page. Framework-handled
`OPTIONS` and wrong-method `405` responses never enter a view, so they write nothing
either. `/boot` and `/answer` catch their unexpected exceptions and log `internal-error`
instead of returning `500`.

The line has these keys:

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

`/status`, Flask's `OPTIONS`, `405` and `413` responses, and the `500` returned by
`/first-boot`, `/done` or `/reset` for an uncaught exception write no audit line. The
`500` from `/done` or `/reset` with outcome `state-error` does write one.
