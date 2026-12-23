"""Async client for the Bridge dashboard API (`/api/*`, see docs/api.md).

The TUI only talks to the server through the `BridgeApi` protocol, so tests can inject a fake.
`HttpBridgeApi` is the real implementation over httpx2 (the HTTP library the MCP SDK already uses).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Protocol

import httpx2

# on_status(status, detail): status is "connecting" | "live" | "reconnecting" | "unauthorized".
StatusCallback = Callable[[str, str | None], None]


class ApiError(Exception):
    """The server answered, but not with what we asked for."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Unauthorized(ApiError):
    """401: the token in ~/.bridge/token does not match the running server."""


class NotFound(ApiError):
    """404: no such task."""


class ServerUnavailable(ApiError):
    """Could not reach the server at all (not running, wrong port, timed out)."""


class BridgeApi(Protocol):
    base_url: str

    async def list_tasks(self, scope: str = "all") -> list[dict[str, Any]]: ...

    async def get_task(self, task_id: str) -> dict[str, Any]: ...

    async def activity(self, task_id: str, limit: int = 200) -> dict[str, Any]: ...

    async def cancel(self, task_id: str) -> dict[str, Any]: ...

    async def ui_session(self) -> dict[str, Any]: ...

    def events(self, on_status: StatusCallback | None = None) -> AsyncIterator[tuple[str, dict[str, Any]]]: ...

    async def aclose(self) -> None: ...


class Backoff:
    """Exponential reconnect delay: initial, initial*factor, ... capped at maximum. reset() after success."""

    def __init__(self, initial: float = 0.5, factor: float = 2.0, maximum: float = 15.0) -> None:
        self.initial = initial
        self.factor = factor
        self.maximum = maximum
        self._next = initial

    def next(self) -> float:
        delay = self._next
        self._next = min(self.maximum, self._next * self.factor)
        return delay

    def reset(self) -> None:
        self._next = self.initial


def _error_detail(exc: BaseException) -> str:
    """Short, token-free description of a failure (never the request headers)."""
    if isinstance(exc, ApiError):
        return str(exc)
    if isinstance(exc, httpx2.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx2.ConnectError):
        return "connection refused"
    if isinstance(exc, httpx2.SSEError):
        return "bad event stream"
    return type(exc).__name__


class HttpBridgeApi:
    """Bearer-authenticated client. `transport` and `sleep` are injectable for tests."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
        sse_read_timeout: float = 45.0,  # the server pings every 15 s
        backoff: Backoff | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx2.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=httpx2.Timeout(timeout),
            transport=transport,
            trust_env=False,  # loopback only: never route the bearer token through a proxy
            follow_redirects=False,
        )
        self._sse_timeout = httpx2.Timeout(timeout, read=sse_read_timeout)
        self._backoff = backoff or Backoff()
        self._sleep = sleep

    def set_token(self, token: str) -> None:
        """Use a new bearer token from the next request on (after a rotation)."""
        self._http.headers["Authorization"] = f"Bearer {token}"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx2.TransportError as exc:
            raise ServerUnavailable(f"Bridge server not reachable at {self.base_url} ({_error_detail(exc)})") from None
        if resp.status_code == 401:
            raise Unauthorized("unauthorized: the token does not match the running server", 401)
        if resp.status_code == 404:
            raise NotFound("not found", 404)
        if resp.status_code >= 400:
            detail = ""
            try:
                err = resp.json()
                detail = str(err.get("detail") or err.get("error") or "") if isinstance(err, dict) else ""
            except ValueError:
                pass
            raise ApiError(f"server returned HTTP {resp.status_code}" + (f": {detail}" if detail else ""),
                           resp.status_code)  # fmt: skip
        try:
            body = resp.json()
        except ValueError:
            raise ApiError("server returned invalid JSON", resp.status_code) from None
        if not isinstance(body, dict):
            raise ApiError("server returned an unexpected JSON shape", resp.status_code)
        return body

    async def list_tasks(self, scope: str = "all") -> list[dict[str, Any]]:
        body = await self._request("GET", "/api/tasks", params={"scope": scope})
        tasks = body.get("tasks")
        return [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/tasks/{_path_id(task_id)}")

    async def activity(self, task_id: str, limit: int = 200) -> dict[str, Any]:
        return await self._request("GET", f"/api/tasks/{_path_id(task_id)}/activity", params={"limit": limit})

    async def cancel(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/tasks/{_path_id(task_id)}/cancel")

    async def state_update(
        self, task_id: str, *, to: str = "done", reason: str | None = None, commit: bool = False
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"to": to, "commit": commit}
        if reason is not None:
            body["reason"] = reason
        return await self._request("POST", f"/api/tasks/{_path_id(task_id)}/state-update", json=body)

    async def ui_session(self) -> dict[str, Any]:
        return await self._request("POST", "/api/ui-session")

    async def events(self, on_status: StatusCallback | None = None) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield (event, data) from /api/events forever, reconnecting with exponential backoff.

        Each reconnect is followed by a `snapshot` event, which the caller should treat as truth.
        `ping` events are yielded too (cheap liveness signal); unparseable events are skipped.
        """

        def status(s: str, detail: str | None = None) -> None:
            if on_status is not None:
                on_status(s, detail)

        status("connecting")
        while True:
            detail = "stream closed"
            unauthorized = False
            try:
                async with self._http.stream(
                    "GET", "/api/events", headers={"Accept": "text/event-stream"}, timeout=self._sse_timeout
                ) as resp:
                    if resp.status_code == 401:
                        raise Unauthorized("unauthorized", 401)
                    if resp.status_code != 200:
                        raise ApiError(f"HTTP {resp.status_code}", resp.status_code)
                    async for sse in httpx2.EventSource(resp):
                        try:
                            data = json.loads(sse.data) if sse.data else {}
                        except ValueError:
                            continue
                        if not isinstance(data, dict):
                            continue
                        if sse.event == "snapshot":
                            self._backoff.reset()
                            status("live")
                        yield sse.event, data
            except Unauthorized:
                unauthorized = True
            except (httpx2.HTTPError, httpx2.StreamError, ApiError) as exc:
                detail = _error_detail(exc)
            delay = self._backoff.next()
            if unauthorized:
                status("unauthorized", f"the token does not match the running server; retrying in {delay:g}s")
            else:
                status("reconnecting", f"{detail}; retrying in {delay:g}s")
            await self._sleep(delay)


def _path_id(task_id: str) -> str:
    """Task ids are `t-<hex>`; refuse anything that could change the request path."""
    if not task_id or any(c in task_id for c in "/?#%\\") or task_id in {".", ".."}:
        raise NotFound("not found", 404)
    return task_id
