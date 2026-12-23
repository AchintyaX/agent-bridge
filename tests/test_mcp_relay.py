"""`bridge mcp` (bridge.mcp_relay): unit tests of the relay against a mock transport, and
end-to-end runs of the real relay process, started by the real MCP stdio client, against the
real app (a fake TaskService behind it) in both protocol generations."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp_types import PROTOCOL_VERSION_META_KEY
from test_server import MODES, TOKEN, WORKER, FakeService, _free_port, _spec, _text, base_url, service

from bridge import mcp_relay
from bridge.models import Task, TaskState

__all__ = ["base_url", "service"]  # pytest fixtures used below

URL = "http://127.0.0.1:7878/mcp"


# ---------------------------------------------------------------- unit: headers and responses


class Recorder:
    """A mock HTTP server: records each request, answers from a queue of responses."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.requests: list[httpx2.Request] = []
        self.responses = list(responses)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0) if self.responses else httpx2.Response(202)


def _relay(rec: Recorder, *, token: list[str | None], worker: str | None = None) -> tuple[mcp_relay.Relay, list]:
    out: list[dict[str, Any]] = []
    relay = mcp_relay.Relay(
        URL, token=lambda: token[0], worker_token=worker, write=out.append, transport=httpx2.MockTransport(rec)
    )
    return relay, out


def _json(body: Any, **headers: str) -> httpx2.Response:
    return httpx2.Response(200, json=body, headers=headers)


async def test_modern_request_copies_version_and_reads_token_each_time() -> None:
    req = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        "params": {"_meta": {PROTOCOL_VERSION_META_KEY: "2026-07-28"}},
    }  # fmt: skip
    rec = Recorder(_json({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}), _json({"jsonrpc": "2.0", "id": 1}))
    token: list[str | None] = ["first"]
    relay, out = _relay(rec, token=token)
    await relay.handle(req)
    token[0] = "rotated"  # `bridge setup --rotate-token` while the harness runs
    await relay.handle(req)
    await relay.close()
    first, second = rec.requests
    assert first.headers["mcp-protocol-version"] == "2026-07-28"
    assert first.headers["authorization"] == "Bearer first"
    assert second.headers["authorization"] == "Bearer rotated"
    assert "x-bridge-task" not in first.headers and "mcp-session-id" not in first.headers
    assert json.loads(first.content) == req
    assert out[0] == {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}


async def test_legacy_handshake_session_and_version_are_remembered() -> None:
    init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
    init_result = {"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2025-11-25", "capabilities": {}}}
    rec = Recorder(
        _json(init_result, **{"mcp-session-id": "sess-1"}), httpx2.Response(202), _json({}), httpx2.Response(200)
    )
    relay, out = _relay(rec, token=["tok"])
    await relay.handle(init)
    await relay.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    await relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    await relay.close()
    init_req, notif, call, delete = rec.requests
    assert "mcp-session-id" not in init_req.headers and "mcp-protocol-version" not in init_req.headers
    for r in (notif, call):
        assert r.headers["mcp-session-id"] == "sess-1"
        assert r.headers["mcp-protocol-version"] == "2025-11-25"
    assert delete.method == "DELETE" and delete.headers["mcp-session-id"] == "sess-1"
    assert out[0] == init_result  # the 202 for the notification writes nothing


async def test_worker_relay_sends_only_its_task_token() -> None:
    rec = Recorder(_json({"jsonrpc": "2.0", "id": 1, "result": {}}))
    relay, _ = _relay(rec, token=[None], worker=WORKER)  # the sandbox hid ~/.bridge/token
    await relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    await relay.close()
    (r,) = rec.requests
    assert r.headers["x-bridge-task"] == WORKER
    assert "authorization" not in r.headers


async def test_sse_response_messages_are_each_written() -> None:
    body = (
        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
        ": ping\n\n"
        'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
    )
    rec = Recorder(httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"}))
    relay, out = _relay(rec, token=["tok"])
    await relay.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call"})
    await relay.close()
    assert [m.get("method") or m.get("id") for m in out] == ["notifications/progress", 7]


@pytest.mark.parametrize(
    ("status", "body", "expect"),
    [
        (401, {"error": "invalid Bridge token"}, "bridge setup"),
        (404, {"error": "session"}, "server restarted"),
        (500, {"error": "boom"}, "HTTP 500: boom"),
        (307, {"error": "moved"}, "HTTP 307"),  # not followed, but still answered
        (400, {"jsonrpc": "2.0", "error": {"code": -32602, "message": "missing _meta"}}, "HTTP 400: missing _meta"),
    ],
)
async def test_http_errors_answer_the_request(status: int, body: dict[str, str], expect: str) -> None:
    rec = Recorder(httpx2.Response(status, json=body))
    relay, out = _relay(rec, token=["s3cret-bearer"])
    await relay.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    await relay.close()
    (msg,) = out
    assert msg["id"] == 3 and msg["error"]["code"] == mcp_relay.RELAY_ERROR
    assert expect in msg["error"]["message"]
    assert "s3cret-bearer" not in msg["error"]["message"]


async def test_unreachable_server_answers_with_a_fix() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    out: list[dict[str, Any]] = []
    relay = mcp_relay.Relay(URL, token=lambda: "tok", worker_token=None, write=out.append,
                            transport=httpx2.MockTransport(refuse))  # fmt: skip
    await relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    await relay.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})  # no answer owed
    await relay.close()
    (msg,) = out
    assert "Can't reach the Bridge server" in msg["error"]["message"] and "bridge doctor" in msg["error"]["message"]


async def test_cancelled_notification_cancels_the_request() -> None:
    started = asyncio.Event()

    async def slow(request: httpx2.Request) -> httpx2.Response:
        if json.loads(request.content).get("id") == 9:
            started.set()
            await asyncio.sleep(30)
        return httpx2.Response(202)

    class Slow(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            return await slow(request)

    out: list[dict[str, Any]] = []
    relay = mcp_relay.Relay(URL, token=lambda: "tok", worker_token=None, write=out.append, transport=Slow())
    call = relay.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call"})
    await asyncio.wait_for(started.wait(), 5)
    relay.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 5)
    await relay.close()
    assert out == []


async def test_close_waits_for_notifications_and_reused_ids_stay_tracked() -> None:
    release = asyncio.Event()
    seen: list[Any] = []

    class Gate(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            body = json.loads(request.content)
            seen.append(body.get("id", body.get("method")))
            if body.get("id") == 1 and len(seen) == 1:
                await release.wait()  # the first request with id 1 finishes late
            return httpx2.Response(202)

    out: list[dict[str, Any]] = []
    relay = mcp_relay.Relay(URL, token=lambda: "tok", worker_token=None, write=out.append, transport=Gate())
    first = relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    note = relay.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    await asyncio.sleep(0.05)
    assert note in relay.pending or note.done()  # notifications are tracked too
    second = relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})  # id reused
    await asyncio.sleep(0.05)
    release.set()
    await first
    assert relay._inflight.get(1) is second or second.done()  # the late finisher didn't drop it
    await relay.close()
    assert relay.pending == [] and first.done() and second.done() and note.done()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("  ", None), ("${env:BRIDGE_TASK_TOKEN}", None), ("${BRIDGE_TASK_TOKEN:-}", None),
     ("tok-w", "tok-w")],
)
def test_worker_token_from_env(value: str | None, expected: str | None) -> None:
    env = {} if value is None else {"BRIDGE_TASK_TOKEN": value}
    assert mcp_relay.worker_token_from_env(env) == expected


async def test_run_answers_bad_json_skips_blank_lines_and_drains_at_eof(tmp_path: Path, monkeypatch) -> None:
    import io

    seen: list[Any] = []

    class Rec(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            seen.append(json.loads(request.content).get("method"))
            await asyncio.sleep(0.05)  # still in flight when stdin closes
            return httpx2.Response(202)

    real_init = mcp_relay.Relay.__init__

    def init(self, *a, **k):
        k["transport"] = Rec()
        real_init(self, *a, **k)

    monkeypatch.setattr(mcp_relay.Relay, "__init__", init)
    (tmp_path / "token").write_text("s3cret-bearer\n")
    stdin = io.StringIO('not json\n\n   \n{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    stdout = io.StringIO()
    assert await mcp_relay.run(URL, tmp_path / "token", stdin=stdin, stdout=stdout, env={}) == 0
    (line,) = stdout.getvalue().splitlines()  # one answer: the parse error; blank lines ignored
    assert json.loads(line)["error"]["code"] == -32700
    assert seen == ["notifications/initialized"]  # forwarded before the relay closed


def test_read_token(tmp_path: Path) -> None:
    f = tmp_path / "token"
    assert mcp_relay.read_token(f) is None
    f.write_text("  tok \n")
    assert mcp_relay.read_token(f) == "tok"
    f.chmod(0)
    try:
        if not os.access(f, os.R_OK):  # (root can still read it)
            assert mcp_relay.read_token(f) is None
    finally:
        f.chmod(0o600)


# ---------------------------------------------------------------- end to end: real relay process


@asynccontextmanager
async def relay_client(
    url: str, mode: str, home: Path, *, worker: str | None = None
) -> AsyncIterator[Client]:
    """The SDK's stdio client starts `bridge mcp --url <url>` the way a harness does: with only the
    default environment, plus BRIDGE_HOME (and BRIDGE_TASK_TOKEN for a worker)."""
    env = {**get_default_environment(), "BRIDGE_HOME": str(home)}
    if worker is not None:
        env["BRIDGE_TASK_TOKEN"] = worker
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "import sys; from bridge.cli import main; sys.exit(main())", "mcp", "--url", url],
        env=env,
    )
    async with Client(stdio_client(params), mode=mode) as client:  # type: ignore[arg-type]
        yield client


@pytest.fixture
def person_home(tmp_path: Path) -> Path:
    home = tmp_path / "bridge-home"
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    return home


@pytest.mark.parametrize("mode", MODES)
async def test_person_through_relay(base_url: str, service: FakeService, person_home: Path, mode: str) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    async with relay_client(f"{base_url}/mcp", mode, person_home) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert {"submit_task", "wait_task", "list_tasks", "report_issue"} <= names
        listed = json.loads(_text(await c.call_tool("list_tasks", {})))
        assert [t["id"] for t in listed["tasks"]] == ["t-1"]
        waited = await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})
        assert not waited.is_error
        submitted = json.loads(_text(await c.call_tool("submit_task", {
            "harness": "cursor", "description": "d", "success_criteria": ["c"],
            "verification": ["true"], "repo_path": "/tmp/repo",
        })))  # fmt: skip
        assert submitted["task_id"] == "t-1" or submitted["task_id"].startswith("t-")
    assert service.submits[-1][1] is None  # a person's call: no worker token


@pytest.mark.parametrize("mode", MODES)
async def test_worker_through_relay_without_bearer(
    base_url: str, service: FakeService, tmp_path: Path, mode: str
) -> None:
    """Inside a worker the relay can't read the token file: the worker token alone gets in, with
    worker rights only."""
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    empty_home = tmp_path / "no-token-here"
    empty_home.mkdir()
    async with relay_client(f"{base_url}/mcp", mode, empty_home, worker=WORKER) as c:
        ok = await c.call_tool("report_issue", {"kind": "access", "message": "need a login", "blocking": False})
        assert not ok.is_error
        assert "refused for workers" in _text(await c.call_tool("list_tasks", {}))
        assert "refused for workers" in _text(await c.call_tool("cancel_task", {"task_id": "t-1"}))
    assert service.reports[0]["token"] == WORKER


def _messages(exc: BaseException) -> str:
    """Every message in an exception and the groups it is nested in (the SDK raises groups)."""
    if isinstance(exc, BaseExceptionGroup):
        return " | ".join(_messages(e) for e in exc.exceptions)
    return str(exc)


async def _connect_error(url: str, mode: str, home: Path) -> str:
    try:
        async with relay_client(url, mode, home) as c:
            await c.list_tools()
    except BaseException as e:  # noqa: BLE001 - the message is what's under test
        return _messages(e)
    pytest.fail("connected without a token")


@pytest.mark.parametrize("mode", MODES)
async def test_no_token_at_all_fails_with_a_fix(base_url: str, tmp_path: Path, mode: str) -> None:
    empty_home = tmp_path / "no-token-here"
    empty_home.mkdir()
    assert "bridge setup" in await _connect_error(f"{base_url}/mcp", mode, empty_home)


async def test_server_down_fails_with_a_fix(person_home: Path) -> None:
    url = f"http://127.0.0.1:{_free_port()}/mcp"
    assert "bridge doctor" in await _connect_error(url, "auto", person_home)
