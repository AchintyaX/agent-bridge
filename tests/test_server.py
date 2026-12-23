"""MCP server tests: a fake TaskService behind the real app, served by uvicorn on a free port,
driven by the real MCP client over Streamable HTTP in both protocol generations."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from bridge import server as server_mod
from bridge.models import DocsEntry, ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState
from bridge.runner import SubmitError
from bridge.server import build_app, worker_token_from_headers

TOKEN = "test-bearer-token"
WORKER = "tok-worker-secret"
MODES = ["auto", "legacy"]  # auto = stateless 2026-07-28 (Claude Code); legacy = 2025-11-25 handshake (Cursor)


def _spec(**kw: Any) -> TaskSpec:
    base: dict[str, Any] = dict(
        harness=Harness.CURSOR,
        description="add a test",
        success_criteria=["tests pass"],
        verification=["pytest -q"],
        repo_path="/tmp/repo",
    )
    return TaskSpec(**{**base, **kw})


class FakeService:
    """Stands in for runner.TaskService; records what the server forwards."""

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self.submits: list[tuple[TaskSpec, str | None]] = []
        self.waits: list[tuple[str, float]] = []
        self.reports: list[dict[str, Any]] = []
        self.submit_error: str | None = None
        self.docs: dict[str, list[DocsEntry]] = {}
        self.poll_docs: list[bool] = []
        self.shutdown_called = False

    def add(self, task: Task) -> Task:
        self.tasks[task.id] = task
        return task

    def is_worker_token(self, token: str | None) -> bool:
        return token == WORKER

    def is_active_worker_token(self, token: str | None) -> bool:
        return any(t.worker_token == token and not t.state.terminal for t in self.tasks.values()) if token else False

    async def submit(self, spec: TaskSpec, *, caller_token: str | None = None) -> Task:
        self.submits.append((spec, caller_token))
        if self.submit_error:
            raise SubmitError(self.submit_error)
        return self.add(Task(id=f"t-{len(self.submits)}", spec=spec, worker_token=WORKER))

    async def wait(self, task_id: str, timeout_s: float, *, poll_docs: bool = True) -> tuple[Task, list[DocsEntry]]:
        self.waits.append((task_id, timeout_s))
        self.poll_docs.append(poll_docs)
        return self.get(task_id), (self.entries(task_id)[:1] if poll_docs else [])

    def entries(self, task_id: str) -> list[DocsEntry]:
        self.get(task_id)
        return self.docs.get(task_id, [DocsEntry("CHANGELOG.md", "2026-01-01T00:00:00Z", "started", "body")])

    def wait_seen(self, task_id: str) -> dict[str, int]:
        handed_out = self.entries(task_id)[:1]  # what wait() returned
        return {n: sum(e.file == n for e in handed_out) for n in ("DECISIONS.md", "CHANGELOG.md")}

    def docs_since(self, task_id: str, seen: dict[str, int]) -> tuple[list[DocsEntry], dict[str, int]]:
        all_entries = self.entries(task_id)
        new, counts = [], {}
        for name in ("DECISIONS.md", "CHANGELOG.md"):
            mine = [e for e in all_entries if e.file == name]
            new += mine[seen.get(name, 0):]
            counts[name] = len(mine)
        return new, counts

    def get(self, task_id: str) -> Task:
        return self.tasks[task_id]

    def list(
        self, state: TaskState | None = None, *, terminal: bool | None = None, limit: int | None = None
    ) -> list[Task]:
        tasks = [
            t for t in reversed(self.tasks.values())
            if (state is None or t.state == state) and (terminal is None or t.state.terminal == terminal)
        ]
        return tasks[:limit] if limit is not None else tasks

    async def cancel(self, task_id: str) -> Task:
        task = self.get(task_id)
        task.state = TaskState.CANCELLED
        return task

    def read_docs(self, task_id: str, file: str) -> str:
        self.get(task_id)
        return f"# {file}\n"

    async def report_issue(
        self, worker_token: str, *, kind: str, message: str, user_action: str | None, blocking: bool
    ) -> dict[str, Any]:
        self.reports.append(dict(token=worker_token, kind=kind, message=message, blocking=blocking))
        return {"ok": True, "task_id": "t-1", "worker_token": worker_token}

    async def shutdown(self) -> None:
        self.shutdown_called = True


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> FakeService:
    monkeypatch.setattr(
        server_mod,
        "needs_user_sentence",
        lambda t: f"Task {t.id} needs the user: {t.error.message if t.error else ''}",
    )
    return FakeService()


@pytest.fixture
async def base_url(service: FakeService) -> AsyncIterator[str]:
    port = _free_port()
    config = uvicorn.Config(
        build_app(service, token=TOKEN), host="127.0.0.1", port=port, log_level="warning"
    )
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve())
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    assert srv.started, "uvicorn did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
    assert service.shutdown_called  # lifespan calls service.shutdown()


@asynccontextmanager
async def mcp_client(base_url: str, mode: str, worker: str | None = None) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    headers["X-Bridge-Task"] = worker if worker is not None else "${BRIDGE_TASK_TOKEN}"
    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=90)) as http:
        transport = streamable_http_client(f"{base_url}/mcp", http_client=http)
        async with Client(transport, mode=mode) as client:  # type: ignore[arg-type]
            yield client


def _text(result: Any) -> str:
    return result.content[0].text


# ---------------------------------------------------------------- HTTP guard


async def test_health_needs_no_auth(base_url: str) -> None:
    async with httpx2.AsyncClient() as http:
        r = await http.get(f"{base_url}/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["version"] and r.json()["build"]


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"Basic {TOKEN}"])
async def test_mcp_requires_bearer_token(base_url: str, auth: str | None) -> None:
    headers = {"Authorization": auth} if auth else {}
    async with httpx2.AsyncClient() as http:
        r = await http.post(f"{base_url}/mcp", json={}, headers=headers)
    assert r.status_code == 401


async def test_bad_token_gets_json_401_without_oauth_hint(base_url: str) -> None:
    async with httpx2.AsyncClient() as http:
        r = await http.post(f"{base_url}/mcp", json={}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert "www-authenticate" not in r.headers  # a Bearer challenge can start OAuth discovery
    body = r.json()
    assert "invalid Bridge token" in body["error"] and "bridge setup" in body["error"]


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "[::1]", "localhost", "LOCALHOST"])
def test_loopback_hosts_allowed(host: str) -> None:
    server_mod.check_loopback_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "example.com", ""])
def test_non_loopback_host_refused(host: str) -> None:
    with pytest.raises(SystemExit, match="loopback only"):
        server_mod.check_loopback_host(host)


def test_serve_refuses_non_loopback_before_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge.config import Config

    monkeypatch.setattr(server_mod.paths, "token_file", lambda: (_ for _ in ()).throw(AssertionError("too far")))
    with pytest.raises(SystemExit, match="loopback only"):
        server_mod.serve(Config(host="0.0.0.0"))


@pytest.mark.parametrize("origin", ["http://evil.example", "https://127.0.0.1:7878", "http://127.0.0.1.evil.com"])
async def test_mcp_rejects_foreign_origin(base_url: str, origin: str) -> None:
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": origin}
    async with httpx2.AsyncClient() as http:
        r = await http.post(f"{base_url}/mcp", json={}, headers=headers)
    assert r.status_code == 403


@pytest.mark.parametrize("mode", MODES)
async def test_local_origin_allowed(base_url: str, mode: str) -> None:
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": "http://localhost:7878"}
    async with httpx2.AsyncClient(headers=headers) as http:
        async with Client(streamable_http_client(f"{base_url}/mcp", http_client=http), mode=mode) as c:  # type: ignore[arg-type]
            assert (await c.list_tools()).tools


def test_worker_header_placeholders_mean_human() -> None:
    for value in ["", "  ", "human", "${BRIDGE_TASK_TOKEN}", "${env:BRIDGE_TASK_TOKEN}", "${BRIDGE_TASK_TOKEN:-}"]:
        assert worker_token_from_headers({"x-bridge-task": value}) is None
    assert worker_token_from_headers({}) is None
    assert worker_token_from_headers({"x-bridge-task": "abc"}) == "abc"


# ---------------------------------------------------------------- tools


@pytest.mark.parametrize("mode", MODES)
async def test_tool_list(base_url: str, mode: str) -> None:
    async with mcp_client(base_url, mode) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert c.protocol_version == {"auto": "2026-07-28", "legacy": "2025-11-25"}[mode]
    assert set(tools) == {
        "submit_task", "wait_task", "get_task", "list_tasks", "cancel_task", "read_task_docs", "report_issue",
    }
    assert all(t.description for t in tools.values())
    schema = tools["submit_task"].input_schema
    assert {"harness", "description", "success_criteria", "verification", "repo_path"} <= set(schema["required"])


SUBMIT_ARGS = dict(
    harness="cursor",
    description="add a test",
    success_criteria=["tests pass"],
    verification=["pytest -q"],
    repo_path="/tmp/repo",
)


@pytest.mark.parametrize("mode", MODES)
async def test_submit_forwards_worker_header(base_url: str, service: FakeService, mode: str) -> None:
    async with mcp_client(base_url, mode, worker=WORKER) as c:
        await c.call_tool("submit_task", SUBMIT_ARGS)
    async with mcp_client(base_url, mode) as c:  # placeholder header -> human
        result = await c.call_tool("submit_task", {**SUBMIT_ARGS, "target_branch": "dev", "timeout_s": 60})
    assert [tok for _, tok in service.submits] == [WORKER, None]
    spec = service.submits[1][0]
    assert spec.harness == Harness.CURSOR and spec.target_branch == "dev" and spec.timeout_s == 60
    assert not result.is_error
    body = json.loads(_text(result))
    assert body["task_id"] == "t-2" and body["state"] == "queued" and "wait_task" in body["next"]
    assert WORKER not in _text(result)


@pytest.mark.parametrize("mode", MODES)
async def test_submit_error_is_tool_error(base_url: str, service: FakeService, mode: str) -> None:
    service.submit_error = "verification is empty (give at least one command)"
    async with mcp_client(base_url, mode) as c:
        result = await c.call_tool("submit_task", SUBMIT_ARGS)
    assert result.is_error
    assert "verification is empty" in _text(result)


async def test_wait_task_caps_timeout(base_url: str, service: FakeService) -> None:
    service.add(Task(id="t-9", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    async with mcp_client(base_url, "auto") as c:
        result = await c.call_tool("wait_task", {"task_id": "t-9", "timeout_s": 600})
        await c.call_tool("wait_task", {"task_id": "t-9"})
    assert service.waits == [("t-9", 50.0), ("t-9", 45.0)]
    body = json.loads(_text(result))
    assert body["state"] == "running"
    assert body["new_entries"] == ["CHANGELOG 2026-01-01T00:00:00Z — started"]
    assert "wait_task" in body["next"] and body["cursor"] in body["next"]
    assert WORKER not in _text(result)


@pytest.mark.parametrize("mode", MODES)
async def test_needs_user_sentence_first(base_url: str, service: FakeService, mode: str) -> None:
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Cursor CLI is not logged in.", user_action="agent login")
    service.add(Task(id="t-7", spec=_spec(), state=TaskState.NEEDS_USER, error=err, worker_token=WORKER))
    async with mcp_client(base_url, mode) as c:
        for tool in ("get_task", "wait_task"):
            text = _text(await c.call_tool(tool, {"task_id": "t-7"}))
            assert text.startswith("Task t-7 needs the user: Cursor CLI is not logged in.")
            body = json.loads(text.split("\n\n", 1)[1])
            assert body["state"] == "needs_user" and body["error"]["kind"] == "harness_auth"
            assert WORKER not in text


@pytest.mark.parametrize("mode", MODES)
async def test_report_issue_rejected_for_humans(base_url: str, service: FakeService, mode: str) -> None:
    args = {"kind": "mcp_auth", "message": "needs login", "blocking": True}
    for header in ("${env:BRIDGE_TASK_TOKEN}", "", "not-a-worker"):
        async with mcp_client(base_url, mode, worker=header) as c:
            result = await c.call_tool("report_issue", args)
        assert result.is_error and "only for worker" in _text(result)
    assert service.reports == []
    async with mcp_client(base_url, mode, worker=WORKER) as c:
        result = await c.call_tool("report_issue", args)
    assert not result.is_error
    assert service.reports[0]["token"] == WORKER
    assert WORKER not in _text(result)


async def test_other_tools(base_url: str, service: FakeService) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    async with mcp_client(base_url, "legacy") as c:
        listed = json.loads(_text(await c.call_tool("list_tasks", {"state": "running"})))
        assert [t["id"] for t in listed["tasks"]] == ["t-1"]
        docs = await c.call_tool("read_task_docs", {"task_id": "t-1", "file": "changelog.md"})
        assert _text(docs) == "# CHANGELOG\n"
        bad = await c.call_tool("read_task_docs", {"task_id": "t-1", "file": "README"})
        assert bad.is_error
        missing = await c.call_tool("get_task", {"task_id": "t-404"})
        assert missing.is_error and "Unknown task: t-404" in _text(missing)
        cancelled = json.loads(_text(await c.call_tool("cancel_task", {"task_id": "t-1"})))
        assert cancelled["state"] == "cancelled"


@pytest.mark.parametrize("mode", MODES)
async def test_worker_reads_only_its_own_task(base_url: str, service: FakeService, mode: str) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    service.add(Task(id="t-2", spec=_spec(), state=TaskState.RUNNING, worker_token="tok-other-worker"))
    async with mcp_client(base_url, mode, worker=WORKER) as c:
        assert not (await c.call_tool("get_task", {"task_id": "t-1"})).is_error
        assert not (await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})).is_error
        assert not (await c.call_tool("read_task_docs", {"task_id": "t-1", "file": "CHANGELOG"})).is_error
        for tool, args in [
            ("get_task", {"task_id": "t-2"}),
            ("get_task", {"task_id": "t-404"}),
            ("wait_task", {"task_id": "t-2", "timeout_s": 0}),
            ("read_task_docs", {"task_id": "t-2", "file": "DECISIONS"}),
        ]:
            result = await c.call_tool(tool, args)
            assert result.is_error and "not yours" in _text(result), (tool, args)
        refused = [("list_tasks", {}), ("cancel_task", {"task_id": "t-1"}), ("cancel_task", {"task_id": "t-2"})]
        for tool, args in refused:
            result = await c.call_tool(tool, args)
            assert result.is_error and "refused for workers" in _text(result), tool
    assert [w for w, _ in service.waits] == ["t-1"]
    assert service.tasks["t-1"].state == service.tasks["t-2"].state == TaskState.RUNNING
    async with mcp_client(base_url, mode) as c:  # a person may read and cancel any task
        assert not (await c.call_tool("get_task", {"task_id": "t-2"})).is_error
        listed = json.loads(_text(await c.call_tool("list_tasks", {})))
        assert {t["id"] for t in listed["tasks"]} == {"t-1", "t-2"}
        assert not (await c.call_tool("cancel_task", {"task_id": "t-2"})).is_error
    assert service.tasks["t-2"].state == TaskState.CANCELLED


# ---------------------------------------------------------------- worker-only auth, token rotation


@asynccontextmanager
async def raw_client(base_url: str, mode: str, headers: dict[str, str]) -> AsyncIterator[Client]:
    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=90)) as http:
        transport = streamable_http_client(f"{base_url}/mcp", http_client=http)
        async with Client(transport, mode=mode) as client:  # type: ignore[arg-type]
            yield client


@pytest.mark.parametrize("mode", MODES)
async def test_worker_token_alone_gets_worker_scope(base_url: str, service: FakeService, mode: str) -> None:
    """Workers can't read the bearer token: their own task token is enough to connect, and gives
    only the worker's rights."""
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    service.add(Task(id="t-2", spec=_spec(), state=TaskState.RUNNING, worker_token="tok-other-worker"))
    async with raw_client(base_url, mode, {"X-Bridge-Task": WORKER}) as c:
        assert not (await c.call_tool("get_task", {"task_id": "t-1"})).is_error
        ok = await c.call_tool("report_issue", {"kind": "access", "message": "m", "blocking": False})
        assert not ok.is_error
        assert "not yours" in _text(await c.call_tool("get_task", {"task_id": "t-2"}))
        for tool, args in [("list_tasks", {}), ("cancel_task", {"task_id": "t-2"})]:
            assert "refused for workers" in _text(await c.call_tool(tool, args)), tool
        await c.call_tool(
            "submit_task",
            {"harness": "cursor", "description": "d", "success_criteria": ["c"], "verification": ["true"],
             "repo_path": "/tmp/repo"},
        )
        # Forwarded as a worker's call, which the runner refuses (FakeService only records it).
        assert service.submits[-1][1] == WORKER
    assert service.reports and service.reports[0]["token"] == WORKER


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Bridge-Task": "tok-not-a-task"},  # unknown worker token
        {"X-Bridge-Task": "${BRIDGE_TASK_TOKEN}"},  # unexpanded template: a person without a token
        {"X-Bridge-Task": ""},
        {"Authorization": "Bearer wrong", "X-Bridge-Task": "nope"},
    ],
)
async def test_no_bearer_and_no_valid_worker_token_is_401(base_url: str, headers: dict[str, str]) -> None:
    async with httpx2.AsyncClient() as http:
        r = await http.post(f"{base_url}/mcp", json={}, headers=headers)
    assert r.status_code == 401


@pytest.mark.parametrize(
    "state", [TaskState.SUCCEEDED, TaskState.FAILED, TaskState.NEEDS_USER, TaskState.CANCELLED]
)
async def test_finished_tasks_worker_token_alone_is_401(base_url: str, service: FakeService, state) -> None:
    """A finished task's token no longer opens /mcp: a lingering child process can't keep reading."""
    service.add(Task(id="t-1", spec=_spec(), state=state, worker_token=WORKER))
    async with httpx2.AsyncClient() as http:
        r = await http.post(f"{base_url}/mcp", json={}, headers={"X-Bridge-Task": WORKER})
    assert r.status_code == 401


def test_runner_active_worker_token(bridge_home) -> None:
    from bridge import paths
    from bridge.config import Config
    from bridge.runner import TaskService
    from bridge.store import TaskStore

    svc = TaskService(TaskStore(paths.db_file()), Config())
    svc._store.create(Task(id="t-a", spec=_spec(), state=TaskState.RUNNING, worker_token="tok-a"))
    svc._store.create(Task(id="t-b", spec=_spec(), state=TaskState.SUCCEEDED, worker_token="tok-b"))
    assert svc.is_active_worker_token("tok-a") and svc.is_worker_token("tok-a")
    assert not svc.is_active_worker_token("tok-b") and svc.is_worker_token("tok-b")
    assert not svc.is_active_worker_token("tok-zzz") and not svc.is_active_worker_token(None)


async def test_stale_bearer_with_valid_worker_token_is_a_worker(base_url: str, service: FakeService) -> None:
    """A worker started before a token rotation still sends the old bearer token: its own task
    token keeps it working, as a worker."""
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    headers = {"Authorization": "Bearer old-rotated-token", "X-Bridge-Task": WORKER}
    async with raw_client(base_url, "auto", headers) as c:
        assert not (await c.call_tool("get_task", {"task_id": "t-1"})).is_error
        assert "refused for workers" in _text(await c.call_tool("list_tasks", {}))


def test_token_source_rereads_a_changed_file(tmp_path) -> None:
    f = tmp_path / "token"
    f.write_text("first\n")
    src = server_mod.TokenSource("first", f)
    assert src() == "first"
    f.write_text("second-token\n")
    assert src() == "second-token"
    f.write_text("")  # emptied by mistake: keep the last good token
    assert src() == "second-token"
    f.unlink()
    assert src() == "second-token"
    assert server_mod.TokenSource("fixed")() == "fixed"
    with pytest.raises(ValueError):
        server_mod.TokenSource("")


def test_token_source_retries_after_a_failed_read(tmp_path, monkeypatch) -> None:
    """A read that fails between stat() and read_text() must not make the new file look seen."""
    f = tmp_path / "token"
    f.write_text("first\n")
    src = server_mod.TokenSource("first", f)
    f.write_text("second\n")
    real_read = type(f).read_text
    monkeypatch.setattr(type(f), "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError()))
    assert src() == "first"
    monkeypatch.setattr(type(f), "read_text", real_read)
    assert src() == "second"


def test_token_source_built_after_a_rotation_reads_the_file(tmp_path) -> None:
    """serve() reads the token, then builds the source: a rotation in between must not stick."""
    f = tmp_path / "token"
    f.write_text("new-token\n")  # rotated after serve() read "old-token"
    assert server_mod.TokenSource("old-token", f)() == "new-token"


def test_token_source_sees_a_same_size_same_mtime_swap(tmp_path) -> None:
    f = tmp_path / "token"
    f.write_text("aaaa\n")
    src = server_mod.TokenSource("aaaa", f)
    st = f.stat()
    tmp = tmp_path / ".token.tmp-1"
    tmp.write_text("bbbb\n")
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))  # same size and mtime: only the inode differs
    os.replace(tmp, f)
    assert src() == "bbbb"


async def test_rotated_token_takes_effect_without_restart(tmp_path, service: FakeService) -> None:
    f = tmp_path / "token"
    f.write_text("before\n")
    port = _free_port()
    app = build_app(service, token=server_mod.TokenSource("before", f))
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    try:
        base = f"http://127.0.0.1:{port}"
        async with httpx2.AsyncClient() as http:
            async def status(tok: str) -> tuple[int, int]:
                mcp = await http.post(f"{base}/mcp", json={}, headers={"Authorization": f"Bearer {tok}"})
                api = await http.get(f"{base}/api/tasks", headers={"Authorization": f"Bearer {tok}"})
                return mcp.status_code, api.status_code

            assert 401 not in await status("before")
            f.write_text("after-rotation\n")
            assert await status("before") == (401, 401)
            assert 401 not in await status("after-rotation")
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)


# ---------------------------------------------------------------- compact views and the since cursor


@pytest.mark.parametrize("mode", MODES)
async def test_since_cursor_makes_an_unchanged_task_one_line(base_url: str, service: FakeService, mode: str) -> None:
    service.add(Task(id="t-1", spec=_spec(description="long " * 500), state=TaskState.RUNNING, worker_token=WORKER))
    async with mcp_client(base_url, mode) as c:
        first = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})))
        assert "spec" not in first and first["new_entries"] == ["CHANGELOG 2026-01-01T00:00:00Z — started"]
        cursor = first["cursor"]
        same = _text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor}))
        assert same.startswith("No change: task t-1 is still running") and cursor in same
        # A new entry arrives: only it is reported, with a new cursor.
        service.docs["t-1"] = [
            DocsEntry("CHANGELOG.md", "2026-01-01T00:00:00Z", "started", "body"),
            DocsEntry("DECISIONS.md", "2026-01-01T00:02:00Z", "Use sqlite", "why " * 300),
        ]
        moved = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor})))
        assert moved["new_entries"] == ["DECISIONS 2026-01-01T00:02:00Z — Use sqlite"]
        assert moved["cursor"] != cursor
        # The state changes: the status comes back even with no new entry.
        service.tasks["t-1"].state = TaskState.SUCCEEDED
        service.tasks["t-1"].merged_commit = "abc"
        done = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "since": moved["cursor"]})))
        assert done["state"] == "succeeded" and done["merged_commit"] == "abc" and "next" not in done
        bad = await c.call_tool("wait_task", {"task_id": "t-1", "since": "nonsense"})
        assert bad.is_error and "cursor" in _text(bad)
    assert len(service.waits) == 4  # every valid call long-polls; a bad cursor is refused first


async def test_since_on_a_finished_task_returns_the_full_status(base_url: str, service: FakeService) -> None:
    """Passing a finished task's own cursor back must not say "keep waiting"."""
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Cursor CLI is not logged in.", user_action="agent login")
    service.add(Task(id="t-n", spec=_spec(), state=TaskState.NEEDS_USER, worker_token=WORKER, error=err))
    service.add(Task(id="t-s", spec=_spec(), state=TaskState.SUCCEEDED, worker_token="tok-s", merged_commit="abc"))
    async with mcp_client(base_url, "auto") as c:
        for tid in ("t-n", "t-s"):
            first = _text(await c.call_tool("wait_task", {"task_id": tid, "timeout_s": 0}))
            cursor = json.loads(first[first.index("{"):])["cursor"]
            again = _text(await c.call_tool("wait_task", {"task_id": tid, "timeout_s": 0, "since": cursor}))
            assert not again.startswith("No change"), tid
        assert again.startswith("{") and '"merged_commit": "abc"' in again
        needs = _text(await c.call_tool("wait_task", {"task_id": "t-n", "since": "v1:needs_user:0:1:0"}))
        assert needs.startswith("Task t-n needs the user") and "agent login" in needs


async def test_cursor_of_another_task_is_refused(base_url: str, service: FakeService) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    async with mcp_client(base_url, "auto") as c:
        bad = await c.call_tool("wait_task", {"task_id": "t-1", "since": "v2:t-2:running:0:1:0:abcd1234"})
        assert bad.is_error and "cursor for task t-2, not t-1" in _text(bad)
        old = await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": "v1:running:0:1:0"})
        assert not old.is_error  # a v1 cursor (no task id) still works


async def test_cursor_without_since_matches_what_was_sent(base_url: str, service: FakeService) -> None:
    """An entry written between the wait and the count must not be marked seen."""
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    service.docs["t-1"] = [
        DocsEntry("CHANGELOG.md", "2026-01-01T00:00:00Z", "started", "b"),
        DocsEntry("CHANGELOG.md", "2026-01-01T00:01:00Z", "raced in", "b"),  # FakeService.wait hands out 1
    ]
    async with mcp_client(base_url, "auto") as c:
        first = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})))
        assert first["new_entries"] == ["CHANGELOG 2026-01-01T00:00:00Z — started"]
        nxt = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "since": first["cursor"]})))
        assert nxt["new_entries"] == ["CHANGELOG 2026-01-01T00:01:00Z — raced in"]


async def test_since_does_not_consume_the_shared_entries(base_url: str, service: FakeService) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER))
    async with mcp_client(base_url, "auto") as c:
        await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": "v1:running:0:0:0"})
        await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})
    # With a cursor the entries come from docs_since; the shared "since your last call" watcher
    # is left alone for callers without one.
    assert service.poll_docs == [False, True]


async def test_since_reports_warning_and_report_changes(base_url: str, service: FakeService) -> None:
    """Same state, same docs: a new warning or a new verification report still comes back."""
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.VERIFYING, worker_token=WORKER))
    async with mcp_client(base_url, "auto") as c:
        cursor = json.loads(_text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0})))["cursor"]
        service.tasks["t-1"].warnings = ["the worker made no commits"]
        out = _text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor}))
        assert not out.startswith("No change") and "no commits" in out
        cursor = json.loads(out)["cursor"]
        passed = {"command": "pytest", "exit_code": 0, "output": "", "timed_out": False}
        service.tasks["t-1"].verification_report = [passed]
        out = _text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor}))
        assert not out.startswith("No change") and '"passed": 1' in out
        cursor = json.loads(out)["cursor"]
        same = _text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor}))
        assert same.startswith("No change")
        report = _text(await c.call_tool("wait_task", {"task_id": "t-1", "timeout_s": 0, "since": cursor,
                                                       "view": "report"}))  # fmt: skip
        assert report.startswith("{")  # only the status view collapses to one line


@pytest.mark.parametrize("mode", MODES)
async def test_get_task_views(base_url: str, service: FakeService, mode: str) -> None:
    service.add(Task(id="t-1", spec=_spec(), state=TaskState.RUNNING, worker_token=WORKER, branch="bridge/t-1"))
    async with mcp_client(base_url, mode) as c:
        report = json.loads(_text(await c.call_tool("get_task", {"task_id": "t-1"})))
        assert report["repo_path"] == "/tmp/repo" and report["branch"] == "bridge/t-1" and "spec" not in report
        status = json.loads(_text(await c.call_tool("get_task", {"task_id": "t-1", "view": "status"})))
        assert "repo_path" not in status and status["state"] == "running"
        full = json.loads(_text(await c.call_tool("get_task", {"task_id": "t-1", "view": "full"})))
        assert full["spec"]["description"] == "add a test" and "worker_token" not in full
        bad = await c.call_tool("get_task", {"task_id": "t-1", "view": "everything"})
        assert bad.is_error


async def test_submit_returns_a_cursor(base_url: str, service: FakeService) -> None:
    async with mcp_client(base_url, "auto") as c:
        body = json.loads(_text(await c.call_tool("submit_task", {
            "harness": "cursor", "description": "d", "success_criteria": ["c"], "verification": ["true"],
            "repo_path": "/tmp/repo",
        })))  # fmt: skip
    # entries already in the docs folder count as seen
    assert body["cursor"].startswith(f"v2:{body['task_id']}:queued:0:1:0:")
    assert f"since={body['cursor']!r}" in body["next"]
    assert body["wait_command"].endswith(f"bridge wait {body['task_id']}")  # absolute path to the CLI
    assert "background" in body["next"]


def test_instructions_point_at_bridge_wait() -> None:
    assert "bridge wait <task_id>" in server_mod.INSTRUCTIONS and "background" in server_mod.INSTRUCTIONS


async def test_list_tasks_active_plus_recent_finished(base_url: str, service: FakeService) -> None:
    for i in range(15):
        service.add(Task(id=f"t-done-{i}", spec=_spec(), state=TaskState.SUCCEEDED, worker_token=f"w{i}"))
    service.add(Task(id="t-live", spec=_spec(), state=TaskState.RUNNING, worker_token="w-live"))
    async with mcp_client(base_url, "auto") as c:
        rows = json.loads(_text(await c.call_tool("list_tasks", {})))["tasks"]
        assert rows[0]["id"] == "t-live" and len(rows) == 11
        assert set(rows[0]) == {"id", "state", "harness", "elapsed", "description"}
        three = json.loads(_text(await c.call_tool("list_tasks", {"limit": 3})))["tasks"]
        assert [r["id"] for r in three] == ["t-live", "t-done-14", "t-done-13", "t-done-12"]
        active = json.loads(_text(await c.call_tool("list_tasks", {"limit": 0})))["tasks"]
        assert [r["id"] for r in active] == ["t-live"]
        only = json.loads(_text(await c.call_tool("list_tasks", {"state": "succeeded", "limit": 2})))["tasks"]
        assert [r["id"] for r in only] == ["t-done-14", "t-done-13"]
