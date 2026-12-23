"""Dashboard extras outside the HTTP API proper: the change signal in TaskService, submit_task's
dashboard_url, and the `bridge tui` / `bridge open` commands."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import types
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from bridge import cli, config, paths
from bridge.config import Config
from bridge.models import Harness, Task, TaskSpec, TaskState
from bridge.runner import TaskService
from bridge.server import build_app
from bridge.store import TaskStore

TOKEN = "test-bearer-token-cli"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start(app: Any, port: int) -> tuple[uvicorn.Server, asyncio.Task]:
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    for _ in range(250):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    assert srv.started, "uvicorn did not start"
    return srv, task


def _spec() -> TaskSpec:
    return TaskSpec(
        harness=Harness.CURSOR, description="x", success_criteria=["y"], verification=["true"], repo_path="/tmp"
    )


async def test_changed_event_fires_on_save(bridge_home: Path) -> None:
    service = TaskService(TaskStore(paths.db_file()), Config())
    task = Task(id="t-1", spec=_spec())
    service._store.create(task)
    first = service.changed()
    assert not first.is_set()
    task.state = TaskState.RUNNING
    service._save(task)
    assert first.is_set()
    second = service.changed()
    assert second is not first and not second.is_set()
    await service.cancel("t-1")
    assert second.is_set()


class _SubmitOnly:
    def is_worker_token(self, token: str | None) -> bool:
        return False

    def is_active_worker_token(self, token: str | None) -> bool:
        return False

    async def submit(self, spec: TaskSpec, *, caller_token: str | None = None) -> Task:
        return Task(id="t-77", spec=spec, worker_token="tok-secret")

    def docs_since(self, task_id: str, seen: dict[str, int]) -> tuple[list, dict[str, int]]:
        return [], {"DECISIONS.md": 0, "CHANGELOG.md": 0}

    async def shutdown(self) -> None:
        pass


async def test_submit_task_returns_dashboard_url() -> None:
    port = _free_port()
    app = build_app(_SubmitOnly(), token=TOKEN, port=port)  # type: ignore[arg-type]
    srv, serve_task = await _start(app, port)
    try:
        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            transport = streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)
            async with Client(transport, mode="legacy") as c:  # type: ignore[arg-type]
                result = await c.call_tool(
                    "submit_task",
                    {
                        "harness": "cursor",
                        "description": "d",
                        "success_criteria": ["s"],
                        "verification": ["true"],
                        "repo_path": "/tmp",
                    },
                )
        body = json.loads(result.content[0].text)
        assert body["task_id"] == "t-77"
        assert body["dashboard_url"] == f"http://127.0.0.1:{port}/ui/#/tasks/t-77"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(serve_task, 10)


# ---------------------------------------------------------------- bridge tui


@pytest.fixture
def local_config(bridge_home: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"port": 7878}
    monkeypatch.setattr(config, "load_config", lambda path=None: Config(port=state["port"]))
    (bridge_home / "token").write_text(TOKEN + "\n")
    return state


def test_tui_calls_run(local_config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    fake = types.ModuleType("bridge.tui")
    fake.run = lambda **kw: calls.append(kw) or 5  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bridge.tui", fake)
    assert cli.main(["tui"]) == 5
    assert cli.main(["tui", "--all"]) == 5
    assert calls == [
        {"base_url": "http://127.0.0.1:7878", "token": TOKEN, "show_all": False},
        {"base_url": "http://127.0.0.1:7878", "token": TOKEN, "show_all": True},
    ]


def test_tui_import_failure_is_explained(local_config: dict[str, Any], monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "bridge.tui", None)  # makes the import raise ImportError
    assert cli.main(["tui"]) == 1
    err = capsys.readouterr().err
    assert "terminal dashboard isn't available" in err and "textual" in err


def test_tui_without_token(bridge_home: Path, monkeypatch, capsys) -> None:
    fake = types.ModuleType("bridge.tui")
    fake.run = lambda **kw: 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bridge.tui", fake)
    assert cli.main(["tui"]) == 1
    assert "bridge setup" in capsys.readouterr().err


# ---------------------------------------------------------------- bridge open


async def test_open_signs_in_and_opens_browser(local_config: dict[str, Any], monkeypatch, capsys) -> None:
    port = local_config["port"] = _free_port()
    service = TaskService(TaskStore(paths.db_file()), Config())
    app = build_app(service, token=TOKEN, port=port)
    opened: list[str] = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url) or True)
    srv, serve_task = await _start(app, port)
    try:
        assert await asyncio.to_thread(cli.main, ["open", "t-abc"]) == 0
        assert await asyncio.to_thread(cli.main, ["open"]) == 0
        assert opened[0].startswith(f"http://127.0.0.1:{port}/ui/login?code=")
        assert opened[0].endswith("#/tasks/t-abc")
        assert "#" not in opened[1]
        assert opened[0] in capsys.readouterr().out
        async with httpx2.AsyncClient() as http:
            r = await http.get(opened[0].split("#")[0])
        assert r.status_code == 303 and f"bridge_session_{port}=" in r.headers["set-cookie"]
    finally:
        srv.should_exit = True
        await asyncio.wait_for(serve_task, 10)


def test_open_server_down(local_config: dict[str, Any], monkeypatch, capsys) -> None:
    local_config["port"] = _free_port()  # nothing listens there
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: pytest.fail("must not open a browser"))
    assert cli.main(["open"]) == 1
    err = capsys.readouterr().err
    assert "Can't reach the Bridge server" in err and "bridge doctor" in err


def test_open_without_token(bridge_home: Path, capsys) -> None:
    assert cli.main(["open"]) == 1
    assert "bridge setup" in capsys.readouterr().err


# ---------------------------------------------------------------- proxies never see the token


@pytest.fixture
def dead_proxy(monkeypatch: pytest.MonkeyPatch) -> str:
    """Point every proxy variable at a port where nothing listens."""
    proxy = f"http://127.0.0.1:{_free_port()}"
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, proxy)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return proxy


def test_local_opener_has_no_proxy(dead_proxy: str) -> None:
    import urllib.request

    # The default opener installs a ProxyHandler built from the environment; ProxyHandler({}) has no
    # proxy_open methods, so nothing proxy-related is left in the chain.
    assert any(isinstance(h, urllib.request.ProxyHandler) for h in urllib.request.build_opener().handlers)
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in cli.local_opener().handlers)


async def test_open_and_doctor_bypass_proxy(local_config: dict[str, Any], dead_proxy: str, monkeypatch) -> None:
    from bridge import doctor

    port = local_config["port"] = _free_port()
    service = TaskService(TaskStore(paths.db_file()), Config())
    app = build_app(service, token=TOKEN, port=port)
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: True)
    srv, serve_task = await _start(app, port)
    try:
        assert await asyncio.to_thread(cli.main, ["open"]) == 0
        status = await asyncio.to_thread(
            doctor._http_get, f"http://127.0.0.1:{port}/api/tasks", {"Authorization": f"Bearer {TOKEN}"}
        )
        assert status == 200
    finally:
        srv.should_exit = True
        await asyncio.wait_for(serve_task, 10)


# ---------------------------------------------------------------- store query used by the dashboards


def test_store_list_terminal_and_limit(bridge_home: Path) -> None:
    store = TaskStore(paths.db_file())
    for i, state in enumerate([TaskState.SUCCEEDED, TaskState.RUNNING, TaskState.FAILED, TaskState.QUEUED]):
        store.create(Task(id=f"t-{i}", spec=_spec(), state=state, created_at=1000.0 + i))
    assert [t.id for t in store.list()] == ["t-3", "t-2", "t-1", "t-0"]
    assert [t.id for t in store.list(limit=2)] == ["t-3", "t-2"]
    assert [t.id for t in store.list(terminal=False)] == ["t-3", "t-1"]
    assert [t.id for t in store.list(terminal=True, limit=1)] == ["t-2"]
    assert [t.id for t in store.list(TaskState.RUNNING, terminal=False)] == ["t-1"]
