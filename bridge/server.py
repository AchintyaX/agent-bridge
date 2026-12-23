"""MCP over Streamable HTTP on 127.0.0.1, plus the dashboards' HTTP API and web GUI (bridge.api).

Auth on /mcp: `Origin` checked (DNS rebinding), then either `Authorization: Bearer
<~/.bridge/token>` (a person's session) or a valid worker token alone in `X-Bridge-Task` (a
worker's session); anything else gets a JSON 401 without an OAuth-style `WWW-Authenticate` header.
Harnesses reach /mcp through `bridge mcp` (bridge.mcp_relay), which reads the bearer token per
request; workers can't read it (sandbox), so they only ever hold their own task's token.
/api/* and /ui/* have their own guard (bridge.api.DashboardGuard).
`X-Bridge-Task: <worker token>` identifies a worker (M6): workers may call report_issue and read
their own task (get_task, wait_task, read_task_docs); everything else is refused, even when the
request also carries the bearer token.
Tools: submit_task, wait_task (timeout capped at 50 s), get_task, list_tasks, cancel_task,
read_task_docs, report_issue (workers only). needs_user results open with needs_user_sentence().
Task results come in three views (bridge.views): status (wait_task's default), report (get_task's
default) and full (with the spec). A `cursor` in each result, passed back as `since`, makes an
unchanged task a one-line answer.
The server binds to loopback only (serve() refuses any other host).

One endpoint (`/mcp`) serves both protocol generations: the stateless 2026-07-28 protocol
(Claude Code) and the 2025-11-25 initialize handshake (Cursor CLI). The `mcp` SDK routes on the
`MCP-Protocol-Version` header, so nothing here depends on either generation.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import FrameType
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from bridge import __version__, paths, version, views
from bridge.config import Config
from bridge.models import DocsEntry, Task, TaskSpec, TaskState
from bridge.runner import SubmitError, TaskService, needs_user_sentence

WAIT_DEFAULT_S = 45.0
WAIT_CAP_S = 50.0  # must stay well inside the Cursor CLI's hard 60 s per-call limit
SHUTDOWN_GRACE_S = 5  # serve(): uvicorn cancels requests still open this long after an exit signal
WORKER_HEADER = "x-bridge-task"
PROTECTED_PREFIXES = ("/mcp",)  # /api/* and /ui/* are guarded by bridge.api.DashboardGuard
LOCAL_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
UNAUTHORIZED_BODY = {
    "error": "invalid Bridge token — re-run `bridge setup`",
    "detail": "Bridge expects `Authorization: Bearer <token>` with the token in ~/.bridge/token. "
    "`bridge setup` points the Claude Code, Cursor, Pi and Codex MCP entries at `bridge mcp`, which sends it. "
    "Bridge does not use OAuth.",
}

INSTRUCTIONS = (
    "Bridge delegates a coding task to another coding agent (Claude Code, Cursor, Pi or Codex) "
    "running headless in its own git worktree, then verifies the result itself and fast-forward merges "
    "it into the target branch. Flow: submit_task, then wait without polling: run the shell "
    "command `bridge wait <task_id>` in the background (you're woken when it exits, with one line "
    "and an exit code: 0 succeeded, 1 failed, 3 needs the user, 4 cancelled). If you can't run "
    "background commands, run it in the foreground, or call wait_task(task_id, since=<cursor>) "
    "until the state is terminal. If a result starts with "
    "'Task ... needs the user', relay that sentence to the user and do not retry on your own."
)

# ---------------------------------------------------------------- caller identity


def _is_placeholder(value: str) -> bool:
    """An unexpanded `${...}` header template (the human caller's MCP config)."""
    return value.startswith("${") and value.endswith("}")


def worker_token_from_headers(headers: Mapping[str, str] | None) -> str | None:
    """The worker token in `X-Bridge-Task`, or None for a human caller.

    Empty values, `human`, and unexpanded templates (`${BRIDGE_TASK_TOKEN}`,
    `${env:BRIDGE_TASK_TOKEN}`, `${BRIDGE_TASK_TOKEN:-}`) all mean a person is calling.
    """
    if not headers:
        return None
    raw = headers.get(WORKER_HEADER)
    if raw is None:
        raw = next((v for k, v in headers.items() if k.lower() == WORKER_HEADER), None)
    value = (raw or "").strip()
    if not value or value.lower() == "human" or _is_placeholder(value):
        return None
    return value


def _caller_token(ctx: Context) -> str | None:
    try:
        headers = ctx.headers
    except ValueError:  # no active request (never happens over HTTP)
        return None
    return worker_token_from_headers(headers)


WORKER_REFUSED = (
    "Bridge worker sessions may only call report_issue and read their own task "
    "(get_task, wait_task, read_task_docs)."
)


def _worker(service: TaskService, ctx: Context) -> str | None:
    """The caller's worker token if it belongs to a Bridge task, else None (a person is calling)."""
    caller = _caller_token(ctx)
    return caller if caller is not None and service.is_worker_token(caller) else None


def _refuse_worker(service: TaskService, ctx: Context, tool_name: str) -> None:
    if _worker(service, ctx) is not None:
        raise ToolError(f"{tool_name} is refused for workers. {WORKER_REFUSED}")


def _check_own_task(service: TaskService, ctx: Context, task_id: str) -> None:
    """M6: a worker may read only its own task; humans may read any."""
    worker = _worker(service, ctx)
    if worker is None:
        return
    try:
        own = hmac.compare_digest(service.get(task_id).worker_token.encode(), worker.encode())
    except KeyError:
        own = False
    if not own:  # same answer for "other task" and "no such task"
        raise ToolError(f"Task {task_id} is not yours. {WORKER_REFUSED}")


# ---------------------------------------------------------------- HTTP guard


def _is_local_origin(origin: str) -> bool:
    try:
        parts = urlsplit(origin)
        port = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.scheme != "http" or parts.path not in ("", "/") or parts.query or parts.username:
        return False
    host = (parts.hostname or "").lower()
    host = f"[{host}]" if ":" in host else host
    return host in LOCAL_ORIGIN_HOSTS and (port is None or port > 0)


def _bearer_ok(header: str | None, token: str) -> bool:
    if not header:
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip().encode(), token.encode())


class TokenSource:
    """The bearer token. With a path, the file is re-read whenever it changes, so `bridge setup
    --rotate-token` takes effect without restarting the server (and the tasks it runs). If the
    file goes missing, empty or unreadable, the last good token stays in force."""

    def __init__(self, token: str, path: Path | None = None) -> None:
        if not token:
            raise ValueError("token must not be empty")
        self._token = token
        self._path = path
        # None: the first call re-reads the file, in case it was rotated after `token` was read.
        self._stamp: tuple[int, int, int] | None = None

    def _stat(self) -> tuple[int, int, int] | None:
        if self._path is None:
            return None
        try:
            st = self._path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)  # a rotation is an atomic rename: new inode

    def __call__(self) -> str:
        if self._path is not None:
            stamp = self._stat()
            if stamp is not None and stamp != self._stamp:
                try:
                    fresh = self._path.read_text().strip()
                except OSError:
                    fresh = ""
                if fresh:  # otherwise keep the old token and try again on the next call
                    self._token = fresh
                    self._stamp = stamp
        return self._token


def as_token_source(token: str | TokenSource) -> TokenSource:
    return token if isinstance(token, TokenSource) else TokenSource(token)


class AuthMiddleware:
    """Origin check (403), then auth (401) on /mcp: the bearer token, or the worker token of an
    unfinished task on its own (`is_worker`). Never accepts a session cookie. /health is open; /api/* and /ui/* go
    through bridge.api.DashboardGuard instead."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str | TokenSource,
        is_worker: Callable[[str], bool] = lambda _t: False,
    ) -> None:
        self.app = app
        self.token = as_token_source(token)
        self.is_worker = is_worker

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PROTECTED_PREFIXES):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        origin = request.headers.get("origin")
        if origin is not None and not _is_local_origin(origin):
            await JSONResponse({"error": "origin not allowed"}, status_code=403)(scope, receive, send)
            return
        worker = worker_token_from_headers(request.headers)
        if not _bearer_ok(request.headers.get("authorization"), self.token()) and not (
            worker is not None and self.is_worker(worker)
        ):
            # No WWW-Authenticate header: some MCP clients treat `Bearer` there as a cue to start
            # OAuth discovery, which Bridge doesn't support. The body says what to do instead.
            await JSONResponse(UNAUTHORIZED_BODY, status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------- result helpers


def _scrub(obj: Any, secret: str | None) -> Any:
    """Drop `worker_token` keys and any occurrence of the caller's own token."""
    if isinstance(obj, dict):
        return {k: _scrub(v, secret) for k, v in obj.items() if k != "worker_token"}
    if isinstance(obj, list | tuple):
        return [_scrub(v, secret) for v in obj]
    if secret and isinstance(obj, str) and secret in obj:
        return obj.replace(secret, "***")
    return obj


def _dump(obj: Any, secret: str | None = None) -> str:
    return json.dumps(_scrub(obj, secret), indent=2, default=str)


def _task_text(
    task: Task,
    extra: dict[str, Any] | None = None,
    secret: str | None = None,
    *,
    view: views.View = "full",
    entries: list[DocsEntry] | None = None,
    counts: dict[str, int] | None = None,
) -> str:
    """JSON of the task in the given view; a needs_user task opens with the sentence to relay to
    the user."""
    data = views.task_view(task, view, entries=entries, counts=counts)
    body = _dump({**data, **(extra or {})}, secret)
    if task.state == TaskState.NEEDS_USER:
        return f"{needs_user_sentence(task)}\n\n{body}"
    return body


ViewArg = Annotated[
    Literal["status", "report", "full"],
    Field(description="status: compact; report: plus paths and the full verification report; full: plus the spec."),
]


async def _guard[T](call: Awaitable[T] | Callable[[], T], task_id: str | None = None) -> T:
    """Run a service call and turn expected failures into tool errors the model can read."""
    try:
        return await call if isinstance(call, Awaitable) else call()
    except SubmitError as e:
        raise ToolError(str(e)) from e
    except KeyError as e:
        raise ToolError(f"Unknown task: {task_id}" if task_id else f"Not found: {e}") from e
    except (ValueError, LookupError, FileNotFoundError) as e:
        raise ToolError(str(e)) from e


# ---------------------------------------------------------------- tools


def _wait_command(task_id: str) -> str:
    from bridge.waiting import wait_command

    return wait_command(task_id)


def _build_mcp(service: TaskService, dashboard_base: str) -> MCPServer:
    mcp = MCPServer(
        name="bridge",
        title="Bridge",
        instructions=INSTRUCTIONS,
        version=__version__,
        log_level=None,
    )
    tool = mcp.tool  # all tools return plain text (JSON); no output schema

    @tool(
        structured_output=False,
        description=(
            "Delegate a coding task to another coding agent (Claude Code, Cursor, Pi or Codex) running "
            "headless. Bridge creates a git worktree of repo_path on branch bridge/<task_id>, "
            "starts from where the user left off (current branch plus uncommitted files) unless "
            "base_branch is given, lets the worker commit there, runs your verification commands "
            "itself, and fast-forward merges into target_branch on success. Returns immediately "
            "with a task_id, a wait_command and a cursor: run wait_command (`bridge wait "
            "<task_id>`) as a background shell command to be woken when the task ends, or call "
            "wait_task(task_id, since=cursor) until the state is terminal. "
            "Write a self-contained description: the worker has no access to this conversation."
        ),
    )
    async def submit_task(
        harness: Annotated[
            Literal["claude-code", "cursor", "pi", "codex"], Field(description="Which coding agent does the work.")
        ],
        description: Annotated[str, Field(description="What to do, with all needed context.")],
        success_criteria: Annotated[
            list[str], Field(description="Checkable outcomes that define 'done'.")
        ],
        verification: Annotated[
            list[str],
            Field(description="Shell commands run in the worktree after the worker stops; all must exit 0."),
        ],
        repo_path: Annotated[str, Field(description="Absolute path of the git repo to work on.")],
        ctx: Context,
        base_branch: Annotated[
            str | None,
            Field(description="Start from this branch's tip instead of the user's current working state."),
        ] = None,
        target_branch: Annotated[
            str, Field(description="Branch to merge into when the task succeeds.")
        ] = "main",
        docs_path: Annotated[
            str | None,
            Field(description="Absolute folder for the worker's DECISIONS.md / CHANGELOG.md (default: Bridge's)."),
        ] = None,
        model: Annotated[
            str | None, Field(description="Model passed to the worker CLI; omit for its default.")
        ] = None,
        timeout_s: Annotated[
            int | None, Field(description="Wall-clock limit for the worker in seconds (default 30 min).")
        ] = None,
    ) -> str:
        caller = _caller_token(ctx)
        raw: dict[str, Any] = {
            "harness": harness,
            "description": description,
            "success_criteria": success_criteria,
            "verification": verification,
            "repo_path": repo_path,
            "base_branch": base_branch,
            "target_branch": target_branch,
            "docs_path": docs_path,
            "model": model,
            "timeout_s": timeout_s,
        }
        try:
            spec = TaskSpec.from_dict(raw)
        except (KeyError, ValueError, TypeError) as e:
            raise ToolError(f"Invalid task spec: {e}") from e
        task = await _guard(service.submit(spec, caller_token=caller))
        dashboard_url = f"{dashboard_base}/ui/#/tasks/{task.id}"
        _, counts = await _guard(lambda: service.docs_since(task.id, {}), task.id)
        if task.state == TaskState.NEEDS_USER:  # preflight found something only the user can fix
            return _task_text(task, {"dashboard_url": dashboard_url}, caller, view="status", counts=counts)
        cursor = views.make_cursor(task, counts)
        result = {
            "task_id": task.id,
            "state": str(task.state),
            "dashboard_url": dashboard_url,
            "cursor": cursor,
            "wait_command": _wait_command(task.id),
            "next": "Run wait_command as a background shell command: you're woken when it exits, "
            "with one line and an exit code (0 succeeded, 1 failed, 3 needs the user, 4 cancelled). "
            "Without background commands, run it in the foreground, or call "
            f"wait_task(task_id={task.id!r}, since={cursor!r}) until the state is terminal.",
        }
        return _dump(result, caller)

    @tool(
        structured_output=False,
        description=(
            "Wait for a delegated task: blocks until the task reaches a terminal state or "
            "timeout_s passes (default 45, capped at 50 seconds), then returns a compact status: "
            "state, error, warnings, a verification summary, the titles of DECISIONS/CHANGELOG "
            "entries added since `since`, and a new `cursor`. Pass the previous result's cursor "
            "as `since`; if nothing changed, the answer is one line. Repeat until the state is "
            "succeeded, failed, cancelled or needs_user. For needs_user, relay the opening "
            "sentence to the user and do not resubmit by yourself."
        ),
    )
    async def wait_task(
        task_id: Annotated[str, Field(description="The id submit_task returned.")],
        ctx: Context,
        timeout_s: Annotated[
            float, Field(description="Max seconds to block (server caps this at 50).")
        ] = WAIT_DEFAULT_S,
        since: Annotated[
            str | None, Field(description="The `cursor` from your previous submit_task/wait_task result.")
        ] = None,
        view: ViewArg = "status",
    ) -> str:
        _check_own_task(service, ctx, task_id)
        seen: tuple[str, dict[str, int], int] | None = None
        if since is not None:
            try:
                cursor_task, *rest = views.parse_cursor(since)
            except ValueError as e:
                raise ToolError(str(e)) from e
            if cursor_task is not None and cursor_task != task_id:
                raise ToolError(
                    f"since is a cursor for task {cursor_task}, not {task_id}: pass the cursor from "
                    f"this task's last reply, or leave since out."
                )
            seen = (rest[0], rest[1], rest[2])
            seen_fp = rest[3]
        timeout = min(max(float(timeout_s), 0.0), WAIT_CAP_S)
        task, entries = await _guard(service.wait(task_id, timeout, poll_docs=seen is None), task_id)
        if seen is None:
            counts = await _guard(lambda: service.wait_seen(task_id), task_id)
        else:
            entries, counts = await _guard(lambda: service.docs_since(task_id, seen[1]), task_id)
            unchanged = (
                not entries
                and str(task.state) == seen[0]
                and len(task.warnings) == seen[2]
                and seen_fp in (None, views.fingerprint(task))
            )
            # A finished task gets its full status every time: "keep waiting" would loop forever,
            # and a needs_user reply must open with the sentence for the user.
            if unchanged and view == "status" and not task.state.terminal:
                return views.unchanged_line(task, views.make_cursor(task, counts))
        return _task_text(task, None, _caller_token(ctx), view=view, entries=entries, counts=counts)

    @tool(
        structured_output=False,
        description=(
            "Get a delegated task's current state without blocking. Default view `report`: "
            "state, repo, branch, worktree, docs folder, error (if any), warnings and Bridge's "
            "full verification report. `status` is shorter; `full` adds the task spec."
        ),
    )
    async def get_task(
        task_id: Annotated[str, Field(description="The task id.")],
        ctx: Context,
        view: ViewArg = "report",
    ) -> str:
        _check_own_task(service, ctx, task_id)
        task = await _guard(lambda: service.get(task_id), task_id)
        return _task_text(task, None, _caller_token(ctx), view=view)

    @tool(
        structured_output=False,
        description=(
            "List delegated tasks: every active task, then the `limit` most recent finished ones "
            "(each group newest first). With `state`: tasks in that state, newest first (all of "
            "them for an active state; the newest `limit` for a finished one)."
        ),
    )
    async def list_tasks(
        ctx: Context,
        state: Annotated[
            Literal[
                "queued", "running", "verifying", "merging",
                "succeeded", "failed", "cancelled", "needs_user",
            ]
            | None,
            Field(description="Only tasks in this state."),
        ] = None,
        limit: Annotated[
            int, Field(description="How many finished tasks (or tasks in `state`) to list; 0 = active tasks only.")
        ] = 10,
    ) -> str:
        _refuse_worker(service, ctx, "list_tasks")
        limit = max(0, min(int(limit), 200))
        if state and not TaskState(state).terminal:  # active: all of them, like the default view
            tasks = await _guard(lambda: service.list(TaskState(state)))
        elif state:
            tasks = await _guard(lambda: service.list(TaskState(state), limit=limit)) if limit else []
        else:
            active = await _guard(lambda: service.list(terminal=False))
            finished = await _guard(lambda: service.list(terminal=True, limit=limit)) if limit else []
            tasks = [*active, *finished]
        return _dump({"tasks": [views.list_row(t) for t in tasks]}, _caller_token(ctx))

    @tool(
        structured_output=False,
        description=(
            "Cancel a delegated task: stops the worker's whole process group and marks the task "
            "cancelled. The worktree and branch are kept for inspection. Returns the final state."
        ),
    )
    async def cancel_task(
        task_id: Annotated[str, Field(description="The task id.")], ctx: Context
    ) -> str:
        _refuse_worker(service, ctx, "cancel_task")
        task = await _guard(service.cancel(task_id), task_id)
        return _task_text(task, None, _caller_token(ctx), view="status")

    @tool(
        structured_output=False,
        description=(
            "Read the Markdown the worker wrote for a task: DECISIONS (key choices and why) or "
            "CHANGELOG (milestones, verification results, BLOCKED entries)."
        ),
    )
    async def read_task_docs(
        task_id: Annotated[str, Field(description="The task id.")],
        file: Annotated[str, Field(description="DECISIONS or CHANGELOG.")],
        ctx: Context,
    ) -> str:
        name = file.strip().upper().removesuffix(".MD")
        if name not in ("DECISIONS", "CHANGELOG"):
            raise ToolError("file must be DECISIONS or CHANGELOG")
        _check_own_task(service, ctx, task_id)
        text = await _guard(lambda: service.read_docs(task_id, name), task_id)
        caller = _caller_token(ctx)
        return text.replace(caller, "***") if caller else text

    @tool(
        structured_output=False,
        description=(
            "WORKERS ONLY (sessions Bridge started; humans and their agents get an error). Report "
            "a problem to the person who delegated your task. blocking=true: something only the "
            "user can fix stops you (a login, missing access, a contradiction in the spec); Bridge "
            "stops this session and marks the task needs_user, so give the exact user_action. "
            "blocking=false: record a warning and carry on. Suggested kinds: harness_auth, "
            "mcp_auth, access, spec_conflict, quota, other."
        ),
    )
    async def report_issue(
        kind: Annotated[str, Field(description="Short category, e.g. mcp_auth or spec_conflict.")],
        message: Annotated[str, Field(description="One or two sentences: what is wrong.")],
        blocking: Annotated[bool, Field(description="True if you cannot continue without the user.")],
        ctx: Context,
        user_action: Annotated[
            str | None, Field(description="The exact thing the user must do, e.g. a command to run.")
        ] = None,
    ) -> str:
        caller = _caller_token(ctx)
        if caller is None or not service.is_worker_token(caller):
            raise ToolError(
                "report_issue is only for worker sessions started by Bridge (valid X-Bridge-Task "
                "header required). If you are the delegating agent, tell the user directly."
            )
        ack = await _guard(
            service.report_issue(
                caller, kind=kind, message=message, user_action=user_action, blocking=blocking
            )
        )
        return _dump(ack, caller)

    return mcp


# ---------------------------------------------------------------- app + serve


def build_app(
    service: TaskService, *, token: str | TokenSource, host: str = "127.0.0.1", port: int = 7878
):
    """Return the ASGI app: MCP at /mcp, health at /health, the dashboard API at /api/*, the web
    GUI at /ui/*. host/port build the links Bridge hands out (submit_task's dashboard_url, the
    browser sign-in link) and name the session cookie. `app.state.dashboard.stop()` ends open SSE
    streams and makes pending wait_task calls return now (serve() calls it on the exit signal)."""
    from bridge import api  # imports this module's helpers, so not at the top

    token = as_token_source(token)
    dashboard = api.Dashboard(service, token=token, host=host, port=port)
    mcp = _build_mcp(service, dashboard.base_url)
    # The SDK adds its own Host/Origin (DNS rebinding) check for a 127.0.0.1 host.
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", host="127.0.0.1")

    build = version.current().id  # now: an upgrade rewrites the metadata under a running server

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__, "build": build})

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        dashboard.start()
        async with mcp.session_manager.run():
            try:
                yield
            finally:
                dashboard.stop()
                await service.shutdown()

    routes: list[BaseRoute] = [
        Route("/health", health, methods=["GET"]),
        *mcp_app.routes,
        *api.build_routes(dashboard),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.dashboard = dashboard
    app.add_middleware(AuthMiddleware, token=token, is_worker=service.is_active_worker_token)
    app.add_middleware(api.DashboardGuard, dashboard=dashboard)
    return app


def check_loopback_host(host: str) -> None:
    """Refuse to bind anywhere but loopback: the bearer token is the only auth, and it isn't
    meant to cross a network."""
    normalized = host.strip().lower().removeprefix("[").removesuffix("]")
    if normalized not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"Refusing to serve on host {host!r}: Bridge binds to loopback only "
            "(127.0.0.1, ::1 or localhost). Fix `host` in ~/.bridge/config.toml."
        )


def serve(config: Config) -> None:
    """Load token + store, build TaskService and the app, run uvicorn on config.host:config.port."""
    check_loopback_host(config.host)
    from bridge.store import TaskStore

    token_path = paths.token_file()
    token = token_path.read_text().strip() if token_path.is_file() else ""
    if not token:
        raise SystemExit(f"No Bridge token found at {token_path}. Run `bridge setup` first.")
    service = TaskService(TaskStore(paths.db_file()), config)
    app = build_app(service, token=TokenSource(token, token_path), host=config.host, port=config.port)
    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
        timeout_graceful_shutdown=SHUTDOWN_GRACE_S,  # backstop for long-lived requests
    )
    ExitAwareServer(uv_config, on_exit=app.state.dashboard.stop).run()


class ExitAwareServer(uvicorn.Server):
    """uvicorn waits for open requests to finish before it runs the lifespan shutdown, so an open
    SSE stream would hold shutdown forever: end the streams as soon as the exit signal arrives."""

    def __init__(self, config: uvicorn.Config, *, on_exit: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._on_exit()
        super().handle_exit(sig, frame)
