"""Local HTTP API for the dashboards (TUI and web GUI), plus the web GUI's static files.

Routes (server.build_app mounts them next to /health and /mcp):

  GET  /api/tasks?scope=active|all       task summaries, newest first, at most 200
  GET  /api/tasks/{id}                   full task, summary, docs entries, needs_user sentence
  GET  /api/tasks/{id}/activity?limit=N  parsed tail of the worker's stream log
  POST /api/tasks/{id}/cancel            same as the MCP cancel_task
  GET  /api/events                       SSE: `snapshot` on connect, `task` on change, `ping` every 15 s
  POST /api/ui-session                   bearer only: a one-time, 60 s browser login code
  GET  /ui/login?code=...                code -> session cookie, 303 to /ui/
  GET  /  (307 to /ui/),  GET /ui/  (web/index.html),  GET /ui/static/<file>  (files in web/)

Auth (DashboardGuard, on /, /api/* and /ui/* only; /mcp keeps server.AuthMiddleware's bearer check):
- Host must be loopback (DNS rebinding), else 403.
- /api/* needs `Authorization: Bearer <token>` or a valid `bridge_session_<port>` cookie, else a JSON
  401 without WWW-Authenticate. A valid worker token in X-Bridge-Task gets 403 (defence in depth).
  Cookie-authenticated non-GET requests also need `X-Bridge-Csrf: 1` and a loopback Origin on the
  request's port.
- / and /ui/* need no auth (static files); every response there carries a strict CSP.
Sessions and login codes live in memory only: a restart signs the browser out.

SSE: one shared poller per app (started with the first stream, stopped with the last) computes the
summaries in a worker thread whenever TaskService.changed() fires, and about once a second while a
task is active (new docs entries), then sends the diffs to every open stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bridge import paths
from bridge.adapters import get_adapter
from bridge.config import local_base_url
from bridge.docswatch import DOCS_FILES, DocsWatcher
from bridge.models import DocsEntry, Harness, Task, TaskState, WorkerEvent
from bridge.runner import StateUpdateError, needs_user_sentence
from bridge.server import (
    TokenSource,
    _bearer_ok,
    _is_local_origin,
    _scrub,
    as_token_source,
    worker_token_from_headers,
)

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
SESSION_COOKIE_PREFIX = "bridge_session_"  # + the server's port: browsers share cookies across ports
CSRF_HEADER = "x-bridge-csrf"
AUTH_SCOPE_KEY = "bridge.auth"  # "bearer" | "cookie", set by DashboardGuard on /api/*
LOGIN_CODE_TTL_S = 60
SESSION_TTL_S = 12 * 3600
MAX_TASKS = 200
MAX_STREAMS = 32
STREAM_QUEUE_MAX = 1000  # a stream this far behind is ended; the client reconnects and gets a snapshot
ACTIVITY_DEFAULT = 200
ACTIVITY_MAX = 1000
ACTIVITY_TAIL_BYTES = 4 * 1024 * 1024  # only the end of a long worker log is parsed
SUMMARY_MAX = 300
TITLE_MAX = 100
REDACTED = "***"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})

UI_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
API_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_MEDIA_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain",
}
_ARG_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt", "name")

_LOGIN_FAILED_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Bridge: sign-in link expired</title></head>
<body><h1>This sign-in link is invalid or has expired</h1>
<p>Sign-in links work once and only for 60 seconds. Run <code>bridge open</code> in a terminal again.</p>
</body></html>
"""
_NO_GUI_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Bridge: dashboard not installed</title></head>
<body><h1>The web dashboard isn't installed</h1>
<p>This Bridge install has no web dashboard files. Reinstall agent-bridge, or use <code>bridge tui</code>.</p>
</body></html>
"""


# ---------------------------------------------------------------- small helpers


def iso(ts: float) -> str:
    """Epoch seconds -> ISO-8601 UTC with milliseconds, e.g. 2026-12-22T10:00:00.123Z."""
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")



def session_cookie_name(port: int) -> str:
    return f"{SESSION_COOKIE_PREFIX}{port}"


def redact(text: str, secrets_: Iterable[str]) -> str:
    """Replace every secret in text. Always call this BEFORE clipping: a clipped secret no longer
    matches, so scrubbing afterwards would leak its first part."""
    for secret in secrets_:
        if secret and secret in text:
            text = text.replace(secret, REDACTED)
    return text


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(value: Any, secrets_: Iterable[str] = (), limit: int = SUMMARY_MAX) -> str:
    return _clip(" ".join(redact(str(value), secrets_).split()), limit)


def _title(description: str, secrets_: Iterable[str] = ()) -> str:
    for line in redact(description, secrets_).splitlines():
        if line.strip():
            return _one_line(line, (), TITLE_MAX)
    return ""


def _host_parts(value: str) -> tuple[str, int | None] | None:
    """(hostname, port) of a Host header value, or None if it isn't a bare host[:port]."""
    try:
        parts = urlsplit("//" + value)
        port = parts.port
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None or parts.path or parts.query or parts.fragment:
        return None
    return (parts.hostname or "").lower(), port


def is_loopback_host(value: str | None) -> bool:
    """True for a Host header naming 127.0.0.1, localhost or [::1], with any port."""
    parsed = _host_parts(value or "")
    return parsed is not None and parsed[0] in LOOPBACK_NAMES


def _same_server_origin(origin: str | None, host: str) -> bool:
    """Origin is a loopback http origin on the port the request was sent to (from Host)."""
    if origin is None or not _is_local_origin(origin):
        return False
    parsed = _host_parts(host)
    if parsed is None:
        return False
    return (urlsplit(origin).port or 80) == (parsed[1] or 80)


def _error(status: int, error: str, detail: str | None = None) -> JSONResponse:
    body = {"error": error} if detail is None else {"error": error, "detail": detail}
    return JSONResponse(body, status_code=status)


def _sse(event: str, data: Any) -> str:
    """One SSE frame. json.dumps escapes newlines, so data is always a single line."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'), default=str)}\n\n"


async def _wait_any(events: Iterable[asyncio.Event], timeout: float | None) -> None:
    waiters = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()


# ---------------------------------------------------------------- browser sessions


class Sessions:
    """One-time login codes (60 s) and browser sessions (12 h), in memory only. Expiry uses wall
    time, so a session doesn't outlive its 12 h because the Mac slept."""

    MAX_CODES = 64

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._codes: dict[str, float] = {}  # code -> expiry
        self._sessions: dict[str, float] = {}  # session id -> expiry

    def new_code(self) -> str:
        self._purge()
        while len(self._codes) >= self.MAX_CODES:
            self._codes.pop(next(iter(self._codes)))
        code = secrets.token_urlsafe(24)
        self._codes[code] = self.clock() + LOGIN_CODE_TTL_S
        return code

    def redeem(self, code: str | None) -> str | None:
        """A new session id for a valid code (which is used up either way), else None."""
        expiry = self._codes.pop(code, None) if code else None
        if expiry is None or expiry < self.clock():
            return None
        self._purge()
        session = secrets.token_urlsafe(32)
        self._sessions[session] = self.clock() + SESSION_TTL_S
        return session

    def valid(self, session: str | None) -> bool:
        expiry = self._sessions.get(session) if session else None
        if expiry is None:
            return False
        if expiry < self.clock():
            self._sessions.pop(session, None)  # type: ignore[arg-type]
            return False
        return True

    def _purge(self) -> None:
        now = self.clock()
        for table in (self._codes, self._sessions):
            for key in [k for k, exp in table.items() if exp < now]:
                del table[key]


# ---------------------------------------------------------------- activity log


def _tool_name(name: Any) -> str:
    text = str(name or "")
    return text.removesuffix("ToolCall") if text.endswith("ToolCall") and len(text) > 8 else text


def _short_args(args: Any, secrets_: Iterable[str] = ()) -> str:
    if not isinstance(args, dict) or not args:
        return ""
    for key in _ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str | int | float) and str(value).strip():
            return _one_line(value, secrets_, 200)
    return _one_line(json.dumps(args, separators=(",", ":"), default=str), secrets_, 200)


def activity_item(event: WorkerEvent, secrets_: Iterable[str] = ()) -> dict[str, Any] | None:
    """One dashboard activity line for a parsed worker event (secrets redacted before clipping);
    None for `other` events and for tools that completed fine (their start line says enough)."""
    d = event.data
    item: dict[str, Any] = {"kind": event.kind}
    match event.kind:
        case "text":
            text = d.get("text") or ""
        case "tool_started":
            text = f"{_tool_name(d.get('name')) or 'tool'} {_short_args(d.get('args'), secrets_)}"
        case "tool_completed":
            if d.get("ok"):
                return None  # the tool_started line already shows the call; only failures add news
            why = d.get("error")
            text = f"{_tool_name(d.get('name')) or 'tool'} failed" + (f": {why}" if why else "")
        case "result":
            is_error = bool(d.get("is_error"))
            text = d.get("text") or ("error" if is_error else "done")
            item["error"] = is_error
        case "notice":
            text = d.get("text") or ""
        case "init":
            bits = []
            if d.get("model"):
                bits.append(f"model {d['model']}")
            if d.get("permission_mode"):
                bits.append(f"permission mode {d['permission_mode']}")
            text = ", ".join(bits) or "session started"
        case _:
            return None
    item["summary"] = _one_line(text, secrets_)
    return item


def read_activity(
    log_file: Path, harness: Harness, limit: int, secrets_: Iterable[str] = ()
) -> tuple[list[dict[str, Any]], bool]:
    """Parse the tail of a worker stream log with a fresh adapter. Returns (events, truncated)."""
    secrets_ = tuple(secrets_)
    try:
        size = log_file.stat().st_size
        with log_file.open("rb") as fh:
            truncated = size > ACTIVITY_TAIL_BYTES
            if truncated:
                fh.seek(size - ACTIVITY_TAIL_BYTES)
                fh.readline()  # drop the partial first line
            data = fh.read()
    except OSError:
        return [], False
    adapter = get_adapter(harness)  # fresh: the Claude adapter keeps tool names between lines
    events: deque[dict[str, Any]] = deque(maxlen=limit)
    count = 0
    for raw in data.splitlines():
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        for event in adapter.parse_line(line):
            item = activity_item(event, secrets_)
            if item is None:
                continue
            # Both CLIs repeat the final message as the result text: show it once.
            if item["kind"] == "result" and events and events[-1]["kind"] == "text":
                if events[-1]["summary"] == item["summary"]:
                    events.pop()
                    count -= 1
            events.append(item)
            count += 1
    return list(events), truncated or count > limit


# ---------------------------------------------------------------- dashboard state


@dataclass
class _Row:
    """The poller's view of one task: enough to skip unchanged finished tasks cheaply."""

    updated_at: float
    state: str
    created_at: float
    fingerprint: str
    summary: dict[str, Any]


@dataclass(eq=False)
class _Stream:
    """One open /api/events response."""

    queue: asyncio.Queue[dict[str, Any] | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=STREAM_QUEUE_MAX)
    )

    def push(self, item: dict[str, Any] | None) -> None:
        """Queue a summary, or None to end the stream. A stream too far behind is ended."""
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)


class Dashboard:
    """Everything the dashboard routes share: the service, the bearer token, browser sessions,
    a docs cache, the SSE poller and the stop signal for server shutdown."""

    PING_S: float = 15.0
    POLL_S: float = 1.0  # docs poll for non-terminal tasks while an SSE client is connected

    def __init__(
        self, service: Any, *, token: str | TokenSource, host: str = "127.0.0.1", port: int = 7878
    ) -> None:
        self.service = service
        self._token = as_token_source(token)
        self.base_url = local_base_url(host, port)
        self.cookie_name = session_cookie_name(port)
        self.sessions = Sessions()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self._stopped = asyncio.Event()
        self._never = asyncio.Event()  # stands in for service.changed() on services without it
        self._docs_cache: dict[str, tuple[tuple[Any, ...], list[DocsEntry]]] = {}
        # SSE
        self._open: set[_Stream] = set()  # reserved slots (open responses)
        self._subscribers: set[_Stream] = set()  # streams that got their snapshot
        self._poller: asyncio.Task[None] | None = None
        self._rows: dict[str, _Row] | None = None
        self._ready = asyncio.Event()

    @property
    def token(self) -> str:
        """The current bearer token (re-read after `bridge setup --rotate-token`)."""
        return self._token()

    # -- lifecycle

    def start(self) -> None:
        """Remember the event loop (called from the app's lifespan)."""
        self._loop = asyncio.get_running_loop()
        self._stopping = False
        self._stopped = asyncio.Event()

    def stop(self) -> None:
        """Server exit: end every SSE stream and let pending wait_task calls return now.
        Safe from a signal handler or another thread."""
        self._stopping = True
        loop = self._loop
        if loop is None or loop.is_closed():
            self._stop_now()
            return
        try:
            loop.call_soon_threadsafe(self._stop_now)
        except RuntimeError:  # loop closed in between
            self._stop_now()

    def _stop_now(self) -> None:
        self._stopping = True
        self._stopped.set()
        for stream in list(self._open):
            stream.push(None)
        if self._poller is not None:
            self._poller.cancel()
            self._poller = None
        begin_shutdown = getattr(self.service, "begin_shutdown", None)
        if callable(begin_shutdown):
            begin_shutdown()

    @property
    def stopping(self) -> bool:
        return self._stopping

    # -- data (thread-safe: also called from worker threads)

    def secrets(self, task: Task) -> tuple[str, ...]:
        return tuple(s for s in (self.token, task.worker_token) if s)

    def clean(self, obj: Any, *tasks: Task) -> Any:
        """Drop worker_token keys and blank out the bridge token and these tasks' worker tokens."""
        out = _scrub(obj, self.token)
        for task in tasks:
            if task.worker_token:
                out = _scrub(out, task.worker_token)
        return out

    def entries(self, task: Task) -> list[DocsEntry]:
        """Both docs files' entries, oldest first; re-read only when a file changed."""
        if not task.docs_path:
            return []
        docs = Path(task.docs_path)
        key: tuple[Any, ...] = (task.docs_path, *(_stat_key(docs / name) for name in DOCS_FILES))
        hit = self._docs_cache.get(task.id)
        if hit is not None and hit[0] == key:
            return hit[1]
        found = DocsWatcher(docs).all_entries()
        if len(self._docs_cache) > 4 * MAX_TASKS:
            self._docs_cache.clear()
        self._docs_cache[task.id] = (key, found)
        return found

    def summary(self, task: Task, now: float | None = None) -> dict[str, Any]:
        entries = self.entries(task)
        last = entries[-1] if entries else None
        err = task.error
        spec = task.spec
        summary = {
            "id": task.id,
            "state": str(task.state),
            "terminal": task.state.terminal,
            "harness": str(spec.harness),
            "title": _title(spec.description, self.secrets(task)),
            "repo_path": spec.repo_path,
            "repo_name": Path(spec.repo_path).name if spec.repo_path else "",
            "target_branch": spec.target_branch,
            "model": spec.model,
            "created_at": iso(task.created_at),
            "updated_at": iso(task.updated_at),
            "age_s": _age(task.created_at, now),
            "entries": len(entries),
            "last_entry": (
                {"file": last.file, "timestamp": last.timestamp, "title": last.title, "blocked": last.blocked}
                if last
                else None
            ),
            "error": (
                {"kind": str(err.kind), "message": err.message, "user_action": err.user_action} if err else None
            ),
            "merged_commit": task.merged_commit,
        }
        return self.clean(summary, task)

    def tasks(self, *, active: bool = False) -> list[Task]:
        """The newest MAX_TASKS tasks (only unfinished ones if active), newest first."""
        return self.service.list(terminal=False if active else None, limit=MAX_TASKS)

    def summaries(self, *, active: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        return [self.summary(t, now) for t in self.tasks(active=active)]

    def detail(self, task: Task) -> dict[str, Any]:
        body = {
            "task": task.to_dict(),
            "summary": self.summary(task),
            "entries": [{**e.to_dict(), "blocked": e.blocked} for e in self.entries(task)],
            "needs_user_sentence": needs_user_sentence(task) if task.state == TaskState.NEEDS_USER else None,
        }
        return self.clean(body, task)

    def _compute(self, prev: dict[str, _Row]) -> tuple[dict[str, _Row], list[dict[str, Any]], bool]:
        """(rows, summaries that changed since prev, whether any task is active). Runs in a thread.
        A finished task is re-read only if its row changed; active ones also for new docs entries."""
        now = time.time()
        rows: dict[str, _Row] = {}
        updates: list[dict[str, Any]] = []
        active = False
        for task in self.tasks():
            state = str(task.state)
            active = active or not task.state.terminal
            old = prev.get(task.id)
            if old is not None and task.state.terminal and (old.updated_at, old.state) == (task.updated_at, state):
                rows[task.id] = old
                continue
            summary = self.summary(task, now)
            row = _Row(task.updated_at, state, task.created_at, _fingerprint(summary), summary)
            rows[task.id] = row
            if old is None or old.fingerprint != row.fingerprint:
                updates.append(summary)
        return rows, updates, active

    # -- SSE (event loop only)

    def _changed(self) -> asyncio.Event:
        changed = getattr(self.service, "changed", None)
        return changed() if callable(changed) else self._never

    def open_stream(self) -> _Stream | None:
        """Reserve a stream slot; None if MAX_STREAMS are open or the server is stopping."""
        if self._stopping or len(self._open) >= MAX_STREAMS:
            return None
        stream = _Stream()
        self._open.add(stream)
        return stream

    def close_stream(self, stream: _Stream) -> None:
        """Free the slot (idempotent). The last stream to go stops the poller."""
        self._open.discard(stream)
        self._subscribers.discard(stream)
        if not self._open and self._poller is not None:
            self._poller.cancel()
            self._poller = None
            self._rows = None

    async def _poll(self) -> None:
        rows: dict[str, _Row] = {}
        while True:
            changed = self._changed()  # taken before reading, so a change in between isn't missed
            try:
                rows, updates, active = await asyncio.to_thread(self._compute, rows)
            except Exception:  # noqa: BLE001 - keep the streams alive; try again shortly
                log.exception("dashboard: computing task summaries failed")
                await asyncio.sleep(self.POLL_S)
                continue
            if self._rows is not None:
                for stream in list(self._subscribers):
                    for summary in updates:
                        stream.push(summary)
            self._rows = rows
            self._ready.set()
            await _wait_any((changed,), self.POLL_S if active else None)

    async def _attach(self, stream: _Stream) -> list[dict[str, Any]] | None:
        """Subscribe the stream; returns its snapshot (None if the server is stopping)."""
        if self._poller is None or self._poller.done():
            self._rows = None
            self._ready = asyncio.Event()
            self._poller = asyncio.create_task(self._poll(), name="bridge-dashboard-poller")
        await _wait_any((self._ready, self._stopped), None)
        if self._stopping or self._rows is None or stream not in self._open:
            return None
        # No await from here on: the snapshot and the subscription see the same rows.
        now = time.time()
        snapshot = [{**row.summary, "age_s": _age(row.created_at, now)} for row in self._rows.values()]
        self._subscribers.add(stream)
        return snapshot

    async def stream(self, stream: _Stream) -> AsyncIterator[str]:
        """The /api/events body. Ends on server shutdown; Starlette cancels it when the client goes."""
        snapshot = await self._attach(stream)
        if snapshot is None:
            return
        yield _sse("snapshot", {"tasks": snapshot, "server_time": iso(time.time())})
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + self.PING_S
        while True:
            try:
                item = await asyncio.wait_for(stream.queue.get(), max(0.0, next_ping - loop.time()))
            except TimeoutError:
                yield _sse("ping", {})
                next_ping = loop.time() + self.PING_S
                continue
            if item is None:
                return
            yield _sse("task", item)


def _age(created_at: float, now: float | None = None) -> float:
    return round(max(0.0, (time.time() if now is None else now) - created_at), 1)


def _stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _fingerprint(summary: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in summary.items() if k != "age_s"}, sort_keys=True, default=str)


class _EventStreamResponse(StreamingResponse):
    """Frees the stream slot however the response ends, even if the body never started."""

    def __init__(self, content: AsyncIterator[str], *, release: Callable[[], None]) -> None:
        super().__init__(
            content, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )
        self._release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


# ---------------------------------------------------------------- guard middleware


def _with_headers(send: Send, headers: dict[str, str]) -> Send:
    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            h = MutableHeaders(scope=message)
            for key, value in headers.items():
                if key not in h:
                    h[key] = value
        await send(message)

    return wrapped


class DashboardGuard:
    """Host check on /, /api/* and /ui/*; auth + CSRF on /api/*; security headers on all three."""

    def __init__(self, app: ASGIApp, *, dashboard: Dashboard) -> None:
        self.app = app
        self.dashboard = dashboard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        is_api = path == "/api" or path.startswith("/api/")
        is_ui = path in ("/", "/ui") or path.startswith("/ui/")
        if scope["type"] != "http" or not (is_api or is_ui):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        host = request.headers.get("host", "")
        if not is_loopback_host(host):
            if is_ui:
                denied: Response = Response("Forbidden: Bridge serves only loopback hosts.\n", 403, UI_HEADERS)
            else:
                denied = _error(403, "forbidden", "host not allowed")
            await denied(scope, receive, send)
            return
        if is_ui:
            await self.app(scope, receive, _with_headers(send, UI_HEADERS))
            return
        refusal = self._check_api(request, scope, host)
        if refusal is not None:
            await refusal(scope, receive, _with_headers(send, API_HEADERS))
            return
        await self.app(scope, receive, _with_headers(send, API_HEADERS))

    def _check_api(self, request: Request, scope: Scope, host: str) -> Response | None:
        origin = request.headers.get("origin")
        if origin is not None and not _is_local_origin(origin):
            return _error(403, "forbidden", "origin not allowed")
        dash = self.dashboard
        if _bearer_ok(request.headers.get("authorization"), dash.token):
            auth = "bearer"
        elif dash.sessions.valid(request.cookies.get(dash.cookie_name)):
            auth = "cookie"
        else:
            return _error(401, "unauthorized")  # no WWW-Authenticate, like /mcp
        worker = worker_token_from_headers(request.headers)
        if worker is not None and dash.service.is_worker_token(worker):
            return _error(403, "forbidden", "Bridge worker sessions can't use the dashboard API")
        if auth == "cookie" and scope["method"] not in SAFE_METHODS:
            if request.headers.get(CSRF_HEADER) != "1" or not _same_server_origin(origin, host):
                return _error(403, "forbidden", "missing X-Bridge-Csrf header or same-origin Origin header")
        scope[AUTH_SCOPE_KEY] = auth
        return None


# ---------------------------------------------------------------- routes


def _limit(raw: str | None) -> int:
    """?limit= for /activity: default 200, clamped to 1..1000. ValueError if not an integer."""
    if raw is None or raw == "":
        return ACTIVITY_DEFAULT
    return min(max(int(raw), 1), ACTIVITY_MAX)


def _web_file(rel: str) -> Path | None:
    """A file under WEB_DIR for a /ui/static/ path, or None (no dotfiles, no traversal)."""
    if not rel or "\\" in rel or "\x00" in rel:
        return None
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or any(p.startswith(".") for p in parts):
        return None
    root = WEB_DIR.resolve()
    try:
        target = (root / Path(*parts)).resolve()
    except (OSError, RuntimeError):
        return None
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


def _media_type(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def build_routes(dash: Dashboard) -> list[BaseRoute]:
    service = dash.service

    def find(request: Request) -> Task | None:
        try:
            return service.get(request.path_params["task_id"])
        except KeyError:
            return None

    async def list_tasks(request: Request) -> Response:
        scope = request.query_params.get("scope", "all")
        if scope not in ("active", "all"):
            return _error(400, "bad_request", "scope must be active or all")
        tasks = await asyncio.to_thread(dash.summaries, active=scope == "active")
        return JSONResponse({"tasks": tasks, "server_time": iso(time.time())})

    async def get_task(request: Request) -> Response:
        task = find(request)
        if task is None:
            return _error(404, "not_found")
        return JSONResponse(await asyncio.to_thread(dash.detail, task))

    async def activity(request: Request) -> Response:
        try:
            limit = _limit(request.query_params.get("limit"))
        except ValueError:
            return _error(400, "bad_request", "limit must be an integer")
        task = find(request)
        if task is None:
            return _error(404, "not_found")
        events, truncated = await asyncio.to_thread(
            read_activity, paths.task_log_file(task.id), task.spec.harness, limit, dash.secrets(task)
        )
        return JSONResponse(dash.clean({"events": events, "truncated": truncated}, task))

    async def cancel(request: Request) -> Response:
        try:
            task = await service.cancel(request.path_params["task_id"])
        except KeyError:
            return _error(404, "not_found")
        return JSONResponse(dash.clean({"task": task.to_dict()}, task))

    async def state_update(request: Request) -> Response:
        """Finish a stuck task by hand: {"to": "done"|"failed"|"cancelled", "reason": str, "commit": bool}."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return _error(400, "bad_request", 'send a JSON object like {"to": "done"}')
        to, reason, commit = body.get("to", "done"), body.get("reason"), body.get("commit", False)
        if to not in ("done", "failed", "cancelled") or not isinstance(commit, bool) or not (
            reason is None or isinstance(reason, str)
        ):
            return _error(400, "bad_request", "to must be done, failed or cancelled; commit a boolean; reason a string")
        try:
            task = await service.state_update(request.path_params["task_id"], to=to, reason=reason, commit=commit)
        except KeyError:
            return _error(404, "not_found")
        except StateUpdateError as e:
            return _error(409, "refused", str(e))
        return JSONResponse(dash.clean({"task": task.to_dict()}, task))

    async def events(_: Request) -> Response:
        stream = dash.open_stream()
        if stream is None:
            if dash.stopping:
                return _error(503, "shutting_down")
            return _error(503, "too_many_streams", f"at most {MAX_STREAMS} event streams can be open")
        return _EventStreamResponse(dash.stream(stream), release=lambda: dash.close_stream(stream))

    async def ui_session(request: Request) -> Response:
        if request.scope.get(AUTH_SCOPE_KEY) != "bearer":
            return _error(403, "forbidden", "a browser session can't create sign-in links; use the bearer token")
        code = dash.sessions.new_code()
        return JSONResponse(
            {"code": code, "expires_in": LOGIN_CODE_TTL_S, "login_url": f"{dash.base_url}/ui/login?code={code}"}
        )

    async def api_not_found(_: Request) -> Response:
        return _error(404, "not_found")

    async def login(request: Request) -> Response:
        session = dash.sessions.redeem(request.query_params.get("code"))
        if session is None:
            return HTMLResponse(_LOGIN_FAILED_PAGE, 403, {"Cache-Control": "no-store"})
        response = RedirectResponse("/ui/", status_code=303, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            dash.cookie_name, session, max_age=SESSION_TTL_S, path="/", httponly=True, samesite="strict"
        )
        return response

    async def root(_: Request) -> Response:
        return RedirectResponse("/ui/", status_code=307)

    async def ui_index(_: Request) -> Response:
        index = WEB_DIR / "index.html"
        if not index.is_file():
            return HTMLResponse(_NO_GUI_PAGE, 503, {"Cache-Control": "no-store"})
        return FileResponse(index, media_type="text/html", headers={"Cache-Control": "no-cache"})

    async def ui_static(request: Request) -> Response:
        target = _web_file(request.path_params["path"])
        if target is None:
            return Response("Not Found\n", 404, media_type="text/plain")
        return FileResponse(target, media_type=_media_type(target), headers={"Cache-Control": "no-cache"})

    any_method = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    return [
        Route("/api/tasks", list_tasks, methods=["GET"]),
        Route("/api/tasks/{task_id}", get_task, methods=["GET"]),
        Route("/api/tasks/{task_id}/activity", activity, methods=["GET"]),
        Route("/api/tasks/{task_id}/cancel", cancel, methods=["POST"]),
        Route("/api/tasks/{task_id}/state-update", state_update, methods=["POST"]),
        Route("/api/events", events, methods=["GET"]),
        Route("/api/ui-session", ui_session, methods=["POST"]),
        Route("/api/{rest:path}", api_not_found, methods=any_method),
        Route("/", root, methods=["GET"]),
        Route("/ui", root, methods=["GET"]),
        Route("/ui/", ui_index, methods=["GET"]),
        Route("/ui/login", login, methods=["GET"]),
        Route("/ui/static/{path:path}", ui_static, methods=["GET"]),
    ]
