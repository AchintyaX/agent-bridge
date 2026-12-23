# Dashboard API

The Bridge server serves a small HTTP API next to its MCP endpoint. Both dashboards use it: the terminal dashboard (`bridge tui`) and the web dashboard (`bridge open`). You can call it yourself too, for example from a script. It listens on the server's address, `http://127.0.0.1:7878` by default (`host` and `port` in `~/.bridge/config.toml`), and only on loopback.

The API only reports on tasks and cancels them. To submit tasks, use the MCP tools (see [Task spec](task-spec.md)).

## Authentication

Every `/api/*` request needs one of these:

- **Bearer token.** `Authorization: Bearer <token>`, with the token from `~/.bridge/token` (the one `bridge mcp` sends for your sessions). The terminal dashboard and the CLI use this.
- **Browser session.** The `bridge_session_<port>` cookie (for example `bridge_session_7878`), which `bridge open` sets up (see [Web dashboard sign-in](#web-dashboard-sign-in)).

Other rules:

| Rule | Response if broken |
|---|---|
| The `Host` header must be `127.0.0.1`, `localhost` or `[::1]` (any port), on `/api/*` and `/ui/*`. This blocks DNS rebinding | `403` |
| An `Origin` header, if sent, must be a local `http://` origin | `403` |
| No valid token or session | `401` `{"error": "unauthorized"}`, with no `WWW-Authenticate` header |
| A `POST` authenticated by the cookie must also send `X-Bridge-Csrf: 1` and an `Origin` on loopback with the server's port. Bearer requests don't need these | `403` |

Responses never contain the Bridge token or a worker token: they show up as `***`.

As an extra safeguard, a request that carries a Bridge worker token in `X-Bridge-Task` gets `403`, since workers have no business with the dashboards. Workers can't read `~/.bridge/token` (the sandbox denies it), so a worker has no bearer token to try instead.

## Errors

Errors are JSON with an `error` code and sometimes a `detail`:

| Status | Body |
|---|---|
| 400 | `{"error": "bad_request", "detail": "..."}` |
| 401 | `{"error": "unauthorized"}` |
| 403 | `{"error": "forbidden", "detail": "..."}` |
| 404 | `{"error": "not_found"}` |
| 503 | `{"error": "too_many_streams", "detail": "..."}` (more than 32 open event streams) or `{"error": "shutting_down"}` |

## Endpoints

All responses are JSON unless noted. `created_at` and `updated_at` in a task summary are ISO-8601 UTC strings, for example `2026-12-22T10:00:00.123Z`; `age_s` is the number of seconds since the task was created, computed by the server. The full `task` object (from `GET /api/tasks/{id}` and `cancel`) keeps the stored form: seconds since the epoch.

### `GET /api/tasks`

Query: `scope=all` (default) or `scope=active` (only tasks that haven't finished). Returns at most 200 tasks, newest first.

```json
{"tasks": [TaskSummary, ...], "server_time": "2026-12-22T10:00:05.000Z"}
```

A `TaskSummary`:

```json
{
  "id": "t-1a2b3c4d",
  "state": "running",
  "terminal": false,
  "harness": "cursor",
  "title": "First line of the description, at most 100 characters",
  "repo_path": "/Users/me/src/app",
  "repo_name": "app",
  "target_branch": "main",
  "model": null,
  "created_at": "2026-12-22T10:00:00.000Z",
  "updated_at": "2026-12-22T10:03:12.512Z",
  "age_s": 192.4,
  "entries": 3,
  "last_entry": {"file": "CHANGELOG.md", "timestamp": "2026-12-22T10:03:00Z", "title": "Added the flag", "blocked": false},
  "error": null,
  "merged_commit": null
}
```

`state` is one of `queued`, `running`, `verifying`, `merging`, `succeeded`, `failed`, `cancelled`, `needs_user`. `entries` counts the entries the worker has written to `DECISIONS.md` and `CHANGELOG.md`, and `last_entry` is the newest one. `error`, when set, is `{"kind", "message", "user_action"}`.

### `GET /api/tasks/{id}`

```json
{
  "task": { "id": "...", "spec": {...}, "state": "...", "error": {...}, "verification_report": [...], "warnings": [...], "branch": "...", "worktree_path": "...", "merged_commit": null, ... },
  "summary": TaskSummary,
  "entries": [{"file": "CHANGELOG.md", "timestamp": "...", "title": "...", "body": "...", "blocked": false}],
  "needs_user_sentence": null
}
```

`entries` lists both docs files' entries, oldest first. `needs_user_sentence` is the sentence to relay to the user when the state is `needs_user`, else `null`. Unknown id: `404`.

### `GET /api/tasks/{id}/activity`

What the worker has been doing, read from the end of its raw output log. Query: `limit` (default 200, at most 1000).

```json
{
  "events": [
    {"kind": "init", "summary": "model opus, permission mode auto"},
    {"kind": "text", "summary": "Looking at the CLI parser first."},
    {"kind": "tool_started", "summary": "Bash pytest -q"},
    {"kind": "tool_completed", "summary": "Bash ok"},
    {"kind": "result", "summary": "All done", "error": false}
  ],
  "truncated": false
}
```

Oldest first, each `summary` one line of at most 300 characters. `result` events also carry an `error` flag. `truncated` is `true` when older events were left out. Progress on the dashboards comes from the docs entries and the state; this log is extra detail.

### `POST /api/tasks/{id}/cancel`

Same as the MCP `cancel_task` tool: stops the worker and marks the task `cancelled`. A task that has already finished is returned unchanged.

```json
{"task": { ... }}
```

### `POST /api/tasks/{id}/state-update`

What [`bridge state-update`](commands.md#bridge-state-update) calls: finish an unfinished task by hand. Body:

```json
{"to": "done", "commit": false}
{"to": "failed", "reason": "the API it needs is down"}
{"to": "cancelled"}
```

`to` defaults to `done`: stop the worker, commit its leftovers if `commit` is `true`, rebase onto the target if needed, then verify and merge as for any task. The reply comes once the worker is stopped, with the task still `running` or `verifying`; follow it with `GET /api/tasks/{id}` or the event stream. `failed` (needs `reason`) and `cancelled` end it at once.

```json
{"task": { ... }}
```

`400` for a malformed body; `409` with `{"error": "refused", "detail": "..."}` when it can't be done that way (the task has ended, hasn't started, is already verifying, or has uncommitted changes without `commit`); nothing is changed then. Dashboards don't offer it yet.

### `GET /api/events`

A [server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html) stream (`text/event-stream`). Each event is an `event:` line, one `data:` line of JSON, and a blank line:

```text
event: snapshot
data: {"tasks":[...],"server_time":"2026-12-22T10:00:05.000Z"}

event: task
data: {"id":"t-1a2b3c4d","state":"verifying",...}

event: ping
data: {}

```

| Event | When | Data |
|---|---|---|
| `snapshot` | First, on every connect | Same as `GET /api/tasks?scope=all` |
| `task` | A task's summary changed: its state, `updated_at`, or a new docs entry (docs are checked about once a second while a task is active) | One `TaskSummary` |
| `ping` | Every 15 seconds | `{}` |

If the connection drops, reconnect and treat the next `snapshot` as the full truth. Browsers' `EventSource` reconnects by itself. The stream ends when the server shuts down.

### `POST /api/ui-session`

Bearer token only (a browser session gets `403`). Creates a one-time sign-in link for the web dashboard, valid for 60 seconds:

```json
{"code": "...", "expires_in": 60, "login_url": "http://127.0.0.1:7878/ui/login?code=..."}
```

## Web dashboard sign-in

`bridge open [task_id]` asks the server for a sign-in link (`POST /api/ui-session`), prints it, and opens it in your browser. The link uses the `host` and `port` from `~/.bridge/config.toml`. `GET /ui/login?code=...` turns the code into a session cookie (`bridge_session_<port>`, `HttpOnly`, `SameSite=Strict`) and redirects to `/ui/`. A code works once. A used, wrong or expired code gets a page that tells you to run `bridge open` again.

Sessions last 12 hours and are kept in memory only, so restarting the server signs the browser out. Run `bridge open` again.

Browsers don't keep cookies apart by port. Any other web server on `127.0.0.1` that you open in the same browser also receives the session cookie, so only run local servers you trust next to Bridge. The port in the cookie's name keeps two Bridge servers on different ports from overwriting each other's sessions.

The pages themselves need no sign-in, since they're only static files: `GET /` redirects to `/ui/`, `/ui/` is the dashboard page, and `/ui/static/<file>` serves its scripts, styles and images. They are sent with a strict `Content-Security-Policy` (same-origin scripts, styles and connections only; no framing), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.

The MCP `submit_task` result includes a `dashboard_url` that links straight to the task: `http://127.0.0.1:7878/ui/#/tasks/<id>`.
