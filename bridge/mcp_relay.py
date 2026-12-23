"""`bridge mcp`: the MCP server entry every harness starts. It speaks MCP over stdio and passes
each message on to the local Bridge server's Streamable HTTP endpoint (/mcp).

Why a relay instead of a URL entry: a URL entry needs the bearer token written into the
harness's MCP config (~/.claude.json, ~/.cursor/mcp.json, ~/.pi/agent/mcp.json), and Bridge's
workers must read those files to start. The relay reads the token from ~/.bridge/token for
every request instead, so no config file holds it. The worker sandbox denies reading that file,
so a relay started inside a worker has no bearer token: it sends only the worker's own token
(BRIDGE_TASK_TOKEN, as X-Bridge-Task), which the server accepts for report_issue and the
worker's own task, nothing else.

Transport: one stdin line is one JSON-RPC message; each one becomes one POST. Both protocol
generations pass through unchanged:
- 2026-07-28 (stateless): every request carries its version in `params._meta`; the relay copies
  it into the MCP-Protocol-Version header the server checks.
- 2025-11-25 (initialize handshake): the relay remembers the Mcp-Session-Id and the negotiated
  version from the initialize exchange and sends both on later requests; DELETE on exit.
A response is JSON or an SSE stream; every JSON-RPC message in it is written to stdout as one
line. A failed request (server down, 401) answers the client with a JSON-RPC error that says
what to do, so the harness shows a reason instead of hanging.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

import httpx2
from mcp_types import PROTOCOL_VERSION_META_KEY

WORKER_ENV = "BRIDGE_TASK_TOKEN"
RELAY_ERROR = -32000  # JSON-RPC "server error" range: the relay couldn't get an answer
_READ_TIMEOUT_S = 120.0  # wait_task blocks up to 50 s; the server pings SSE streams meanwhile


def worker_token_from_env(env: dict[str, str] | os._Environ[str]) -> str | None:
    """BRIDGE_TASK_TOKEN, or None when unset, empty or an unexpanded `${...}` template."""
    value = (env.get(WORKER_ENV) or "").strip()
    if not value or (value.startswith("${") and value.endswith("}")):
        return None
    return value


def read_token(path: Path) -> str | None:
    """The bearer token, or None when the file is missing or unreadable (inside a worker the
    sandbox denies reading it, which is the point)."""
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


class Relay:
    """Passes MCP messages between a stdio client and Bridge's HTTP endpoint.

    `write` sends one JSON-RPC message to the client; `token` returns the current bearer token
    (read per request, so a rotated token is picked up without restarting the harness)."""

    def __init__(
        self,
        url: str,
        *,
        token: Callable[[], str | None],
        worker_token: str | None,
        write: Callable[[dict[str, Any]], None],
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url
        self._token = token
        self._worker = worker_token
        self._write = write
        self._http = httpx2.AsyncClient(
            timeout=httpx2.Timeout(10.0, read=_READ_TIMEOUT_S),
            transport=transport,
            trust_env=False,  # loopback only: never route the bearer token through a proxy
            follow_redirects=False,
        )
        self._session_id: str | None = None
        self._version: str | None = None  # negotiated by the initialize handshake
        self._inflight: dict[Any, asyncio.Task[None]] = {}  # requests, by id (for cancellation)
        self._tasks: set[asyncio.Task[None]] = set()  # every forward, notifications included

    # -- message handling

    def handle(self, message: Any) -> asyncio.Task[None]:
        """Start forwarding one client message; cancel the matching request on
        notifications/cancelled (2026-07-28 cancels by closing the response stream)."""
        if isinstance(message, dict) and message.get("method") == "notifications/cancelled":
            params = message.get("params")
            request_id = params.get("requestId") if isinstance(params, dict) else None
            task = self._inflight.get(request_id)
            if task is not None:
                task.cancel()
        task = asyncio.create_task(self._forward(message))
        self._tasks.add(task)  # a strong reference until it's done
        task.add_done_callback(self._tasks.discard)
        request_id = message.get("id") if isinstance(message, dict) and "method" in message else None
        if request_id is not None:
            self._inflight[request_id] = task
            task.add_done_callback(lambda t, rid=request_id: self._forget(rid, t))
        return task

    def _forget(self, request_id: Any, task: asyncio.Task[None]) -> None:
        if self._inflight.get(request_id) is task:  # a newer request may reuse the id
            del self._inflight[request_id]

    @property
    def pending(self) -> list[asyncio.Task[None]]:
        return list(self._tasks)

    def _headers(self, message: Any) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self._worker:
            headers["X-Bridge-Task"] = self._worker
        version = _meta_version(message) or self._version
        if version:
            headers["MCP-Protocol-Version"] = version
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _forward(self, message: Any) -> None:
        request_id = message.get("id") if isinstance(message, dict) and "method" in message else None
        is_initialize = isinstance(message, dict) and message.get("method") == "initialize"
        try:
            async with self._http.stream(
                "POST", self.url, content=json.dumps(message), headers=self._headers(message)
            ) as resp:
                if is_initialize and resp.headers.get("mcp-session-id"):
                    self._session_id = resp.headers["mcp-session-id"]
                if resp.status_code == 202:
                    return
                if resp.status_code >= 300:  # redirects aren't followed: nothing useful in them
                    body = (await resp.aread()).decode(errors="replace")
                    self._error(request_id, _http_error(resp.status_code, body))
                    return
                if resp.headers.get("content-type", "").startswith("text/event-stream"):
                    async for sse in httpx2.EventSource(resp):
                        if sse.data:
                            self._emit(sse.data, is_initialize)
                else:
                    self._emit((await resp.aread()).decode(), is_initialize)
        except asyncio.CancelledError:
            raise
        except httpx2.TransportError as exc:
            self._error(
                request_id,
                f"Can't reach the Bridge server at {self.url} ({type(exc).__name__}). "
                "Is it running? Run `bridge doctor` to check.",
            )
        except (httpx2.HTTPError, httpx2.StreamError, ValueError) as exc:
            self._error(request_id, f"Bridge relay error: {type(exc).__name__}: {exc}")

    def _emit(self, text: str, is_initialize: bool) -> None:
        if not text.strip():
            return
        data = json.loads(text)
        for msg in data if isinstance(data, list) else [data]:
            if is_initialize and isinstance(msg, dict):
                result = msg.get("result")
                if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                    self._version = result["protocolVersion"]
            self._write(msg)

    def _error(self, request_id: Any, text: str) -> None:
        if request_id is None:  # a notification or response: nobody waits for an answer
            print(f"bridge mcp: {text}", file=sys.stderr)
            return
        self._write({"jsonrpc": "2.0", "id": request_id, "error": {"code": RELAY_ERROR, "message": text}})

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:  # let them unwind before the client they stream from closes
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._session_id:  # end the 2025-11-25 session; the server forgets it anyway on restart
            try:
                await self._http.delete(self.url, headers=self._headers({}), timeout=2.0)
            except httpx2.HTTPError:
                pass
        await self._http.aclose()


def _meta_version(message: Any) -> str | None:
    if not isinstance(message, dict):
        return None
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(PROTOCOL_VERSION_META_KEY) if isinstance(meta, dict) else None
    return version if isinstance(version, str) else None


def _http_error(status: int, body: str) -> str:
    detail = ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            err = parsed.get("error") or parsed.get("detail") or ""
            detail = str(err.get("message", err)) if isinstance(err, dict) else str(err)
    except ValueError:
        detail = body.strip()[:200]
    if status == 401:
        return (
            "Bridge refused the request (HTTP 401): no valid token. Run `bridge setup` (or "
            "`bridge doctor` to see what's wrong), then restart this session."
        )
    if status == 404:
        return "Bridge doesn't know this MCP session (HTTP 404); the server restarted. Restart this session."
    return f"Bridge returned HTTP {status}" + (f": {detail}" if detail else "")


# ---------------------------------------------------------------- stdio entry point


def _stdin_lines(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str | None], stream: TextIO) -> None:
    """Thread: read stdin lines into the queue; None marks EOF."""
    try:
        for line in stream:
            loop.call_soon_threadsafe(queue.put_nowait, line)
    except RuntimeError:  # the loop closed under us (shutdown): nobody is reading any more
        return
    try:
        loop.call_soon_threadsafe(queue.put_nowait, None)
    except RuntimeError:
        pass


async def run(
    url: str,
    token_path: Path,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    env: dict[str, str] | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    lock = threading.Lock()

    def write(msg: dict[str, Any]) -> None:
        with lock:
            stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
            stdout.flush()

    relay = Relay(
        url,
        token=lambda: read_token(token_path),
        worker_token=worker_token_from_env(env if env is not None else os.environ),
        write=write,
    )
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    threading.Thread(target=_stdin_lines, args=(loop, queue, stdin), daemon=True).start()
    try:
        while (line := await queue.get()) is not None:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            relay.handle(message)
        # stdin closed: let answers already on their way reach the client, briefly.
        pending = relay.pending
        if pending:
            await asyncio.wait(pending, timeout=1.0)
    finally:
        await relay.close()
    return 0


def main(url: str) -> int:
    from bridge import paths

    try:
        return asyncio.run(run(url, paths.token_file()))
    except KeyboardInterrupt:
        return 0
