"""Dashboard HTTP API tests: the real app and a real TaskService on a temp BRIDGE_HOME, served by
uvicorn on a free port, driven with httpx2. Tasks are written straight to the store."""

from __future__ import annotations

import asyncio
import json
import signal
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import uvicorn

from bridge import api, config, paths
from bridge.config import Config
from bridge.models import ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState
from bridge.runner import TaskService
from bridge.server import ExitAwareServer, build_app
from bridge.store import TaskStore

TOKEN = "test-bearer-token-api"
WORKER = "tok-worker-secret-api"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start(app: Any, port: int, server_cls: Any = uvicorn.Server, **kw: Any) -> tuple[Any, asyncio.Task]:
    srv = server_cls(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"), **kw)
    task = asyncio.create_task(srv.serve())
    for _ in range(250):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    assert srv.started, "uvicorn did not start"
    return srv, task


@pytest.fixture
async def env(bridge_home: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    monkeypatch.setattr(api.Dashboard, "POLL_S", 0.1)
    store = TaskStore(paths.db_file())
    service = TaskService(store, Config())
    port = _free_port()
    app = build_app(service, token=TOKEN, port=port)
    srv, task = await _start(app, port)
    base = f"http://127.0.0.1:{port}"
    try:
        async with httpx2.AsyncClient(base_url=base, timeout=10) as http:
            yield SimpleNamespace(
                service=service, store=store, app=app, dash=app.state.dashboard, port=port, base=base, http=http,
                home=bridge_home,
            )
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)


def add_task(
    env: SimpleNamespace,
    tid: str,
    state: TaskState = TaskState.RUNNING,
    *,
    description: str = "Add a flag\nmore detail",
    age_s: float = 10.0,
    harness: Harness = Harness.CLAUDE,
    changelog: str = "",
    decisions: str = "",
    error: ErrorInfo | None = None,
    worker_token: str | None = None,
) -> Task:
    docs = env.home / "tasks" / tid
    docs.mkdir(parents=True, exist_ok=True)
    if changelog:
        (docs / "CHANGELOG.md").write_text(changelog)
    if decisions:
        (docs / "DECISIONS.md").write_text(decisions)
    spec = TaskSpec(
        harness=harness,
        description=description,
        success_criteria=["tests pass"],
        verification=["true"],
        repo_path="/tmp/some-repo",
    )
    task = Task(
        id=tid,
        spec=spec,
        state=state,
        worker_token=worker_token or f"tok-{tid}-secret",
        created_at=time.time() - age_s,
        docs_path=str(docs),
        error=error,
    )
    env.store.create(task)
    return task


async def session_cookie(env: SimpleNamespace) -> str:
    r = await env.http.post("/api/ui-session", headers=BEARER)
    assert r.status_code == 200
    login = r.json()["login_url"]
    r = await env.http.get(login)
    assert r.status_code == 303
    return r.cookies[env.dash.cookie_name]


# ---------------------------------------------------------------- auth


async def test_no_auth_is_json_401_without_challenge(env: SimpleNamespace) -> None:
    for path in ("/api/tasks", "/api/events", "/api/tasks/t-x"):
        r = await env.http.get(path)
        assert r.status_code == 401
        assert r.json() == {"error": "unauthorized"}
        assert "www-authenticate" not in r.headers
    r = await env.http.get("/api/tasks", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


async def test_bearer_ok_and_api_headers(env: SimpleNamespace) -> None:
    r = await env.http.get("/api/tasks", headers=BEARER)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_unknown_api_path_is_json_404(env: SimpleNamespace) -> None:
    r = await env.http.get("/api/nope", headers=BEARER)
    assert r.status_code == 404 and r.json() == {"error": "not_found"}
    assert (await env.http.get("/api/nope")).status_code == 401


async def test_cookie_ok_on_api_but_never_on_mcp(env: SimpleNamespace) -> None:
    cookie = await session_cookie(env)
    headers = {"Cookie": f"{env.dash.cookie_name}={cookie}"}
    assert (await env.http.get("/api/tasks", headers=headers)).status_code == 200
    r = await env.http.post("/mcp", json={}, headers=headers)
    assert r.status_code == 401
    bad = {"Cookie": f"{env.dash.cookie_name}=forged"}
    assert (await env.http.get("/api/tasks", headers=bad)).status_code == 401


async def test_worker_token_gets_403(env: SimpleNamespace) -> None:
    add_task(env, "t-w", worker_token=WORKER)
    r = await env.http.get("/api/tasks", headers={**BEARER, "X-Bridge-Task": WORKER})
    assert r.status_code == 403 and r.json()["error"] == "forbidden"
    for placeholder in ("${BRIDGE_TASK_TOKEN}", "human", "not-a-worker"):
        r = await env.http.get("/api/tasks", headers={**BEARER, "X-Bridge-Task": placeholder})
        assert r.status_code == 200, placeholder


async def test_non_ascii_worker_header_is_refused_not_a_crash(env: SimpleNamespace) -> None:
    """compare_digest raises on non-ASCII str: the header must not turn into a 500."""
    task = add_task(env, "t-live", worker_token=WORKER)
    env.service._live[task.id] = env.service.get(task.id)  # the lookup walks live tasks first
    header = [(b"X-Bridge-Task", "é".encode())]
    r = await env.http.post("/mcp", json={}, headers=header)
    assert r.status_code == 401
    r = await env.http.get("/api/tasks", headers=[*BEARER.items(), *header])
    assert r.status_code == 200  # not a worker token: the bearer decides
    assert not env.service.is_active_worker_token("é") and not env.service.is_worker_token("é")


@pytest.mark.parametrize("host", ["evil.example", "evil.example:7878", "127.0.0.1.evil.com", "127.0.0.1@evil.com"])
async def test_non_loopback_host_refused(env: SimpleNamespace, host: str) -> None:
    for path in ("/api/tasks", "/ui/", "/ui/login?code=x", "/ui/static/app.js"):
        r = await env.http.get(path, headers={**BEARER, "Host": host})
        assert r.status_code == 403, (path, host)


@pytest.mark.parametrize("host", ["localhost", "localhost:9", "[::1]:7878", "127.0.0.1"])
async def test_loopback_host_variants_allowed(env: SimpleNamespace, host: str) -> None:
    r = await env.http.get("/api/tasks", headers={**BEARER, "Host": host})
    assert r.status_code == 200


async def test_foreign_origin_refused(env: SimpleNamespace) -> None:
    r = await env.http.get("/api/tasks", headers={**BEARER, "Origin": "http://evil.example"})
    assert r.status_code == 403


async def test_cookie_post_needs_csrf_header_and_same_origin(env: SimpleNamespace) -> None:
    add_task(env, "t-c")
    cookie = {"Cookie": f"{env.dash.cookie_name}={await session_cookie(env)}"}
    origin = {"Origin": f"http://127.0.0.1:{env.port}"}
    csrf = {"X-Bridge-Csrf": "1"}
    refused = [
        {},
        csrf,
        origin,
        {**csrf, "Origin": f"http://127.0.0.1:{env.port + 1}"},  # another local server
        {**csrf, "Origin": "http://evil.example"},
        {"X-Bridge-Csrf": "0", **origin},
    ]
    for extra in refused:
        r = await env.http.post("/api/tasks/t-c/cancel", headers={**cookie, **extra})
        assert r.status_code == 403, extra
    assert env.service.get("t-c").state == TaskState.RUNNING
    r = await env.http.post("/api/tasks/t-c/cancel", headers={**cookie, **csrf, "Origin": f"http://localhost:{env.port}"})
    assert r.status_code == 200 and r.json()["task"]["state"] == "cancelled"


async def test_bearer_post_needs_no_csrf(env: SimpleNamespace) -> None:
    add_task(env, "t-b")
    r = await env.http.post("/api/tasks/t-b/cancel", headers=BEARER)
    assert r.status_code == 200


async def test_ui_session_refused_with_cookie(env: SimpleNamespace) -> None:
    cookie = await session_cookie(env)
    headers = {
        "Cookie": f"{env.dash.cookie_name}={cookie}",
        "X-Bridge-Csrf": "1",
        "Origin": f"http://127.0.0.1:{env.port}",
    }
    r = await env.http.post("/api/ui-session", headers=headers)
    assert r.status_code == 403


async def test_ui_session_and_login(env: SimpleNamespace) -> None:
    r = await env.http.post("/api/ui-session", headers=BEARER)
    body = r.json()
    assert body["expires_in"] == 60 and body["code"]
    assert body["login_url"] == f"http://127.0.0.1:{env.port}/ui/login?code={body['code']}"
    r = await env.http.get(body["login_url"])
    assert r.status_code == 303 and r.headers["location"] == "/ui/"
    set_cookie = r.headers["set-cookie"]
    lowered = set_cookie.lower()
    assert env.dash.cookie_name == f"bridge_session_{env.port}"
    assert set_cookie.startswith(f"bridge_session_{env.port}=")
    assert "httponly" in lowered and "samesite=strict" in lowered and "path=/" in lowered
    assert "content-security-policy" in r.headers
    # single use
    again = await env.http.get(body["login_url"])
    assert again.status_code == 403
    assert "bridge open" in again.text and again.headers["content-type"].startswith("text/html")
    assert (await env.http.get("/ui/login")).status_code == 403
    assert (await env.http.get("/ui/login?code=made-up")).status_code == 403


async def test_login_code_expires_after_60s(env: SimpleNamespace) -> None:
    now = [1000.0]
    env.dash.sessions.clock = lambda: now[0]
    login = (await env.http.post("/api/ui-session", headers=BEARER)).json()["login_url"]
    now[0] += 61
    assert (await env.http.get(login)).status_code == 403


async def test_session_expires_after_12h(env: SimpleNamespace) -> None:
    now = [1000.0]
    env.dash.sessions.clock = lambda: now[0]
    headers = {"Cookie": f"{env.dash.cookie_name}={await session_cookie(env)}"}
    now[0] += 12 * 3600 - 5
    assert (await env.http.get("/api/tasks", headers=headers)).status_code == 200
    now[0] += 10
    assert (await env.http.get("/api/tasks", headers=headers)).status_code == 401


# ---------------------------------------------------------------- endpoints


CHANGELOG = (
    "# Changelog\n\n"
    "## 2026-12-22T10:00:00Z — Started\nread the code\n\n"
    "## 2026-12-22T10:05:00Z — Added the flag\nsee cli.py\n"
)
DECISIONS = "## 2026-12-22T10:02:00Z — Use argparse\nalready used\n"


async def test_list_tasks_shape_order_and_scope(env: SimpleNamespace) -> None:
    add_task(env, "t-old", TaskState.SUCCEEDED, age_s=100)
    err = ErrorInfo(ErrorKind.QUOTA, "hit the limit", user_action="wait")
    add_task(env, "t-nu", TaskState.NEEDS_USER, age_s=50, error=err)
    add_task(env, "t-new", TaskState.RUNNING, age_s=5, changelog=CHANGELOG, decisions=DECISIONS,
             description="\n  First   line of the spec " + "x" * 200 + "\nsecond")
    r = await env.http.get("/api/tasks", headers=BEARER)
    body = r.json()
    assert body["server_time"].endswith("Z")
    assert [t["id"] for t in body["tasks"]] == ["t-new", "t-nu", "t-old"]
    new = body["tasks"][0]
    assert set(new) == {
        "id", "state", "terminal", "harness", "title", "repo_path", "repo_name", "target_branch", "model",
        "created_at", "updated_at", "age_s", "entries", "last_entry", "error", "merged_commit",
    }
    assert new["state"] == "running" and new["terminal"] is False and new["harness"] == "claude-code"
    assert new["title"].startswith("First line of the spec x") and len(new["title"]) == 100
    assert new["repo_path"] == "/tmp/some-repo" and new["repo_name"] == "some-repo"
    assert new["target_branch"] == "main" and new["model"] is None
    assert new["created_at"].endswith("Z") and 4 < new["age_s"] < 60
    assert new["entries"] == 3
    assert new["last_entry"] == {
        "file": "CHANGELOG.md", "timestamp": "2026-12-22T10:05:00Z", "title": "Added the flag", "blocked": False,
    }
    assert new["error"] is None and new["merged_commit"] is None
    nu = body["tasks"][1]
    assert nu["terminal"] is True and nu["entries"] == 0 and nu["last_entry"] is None
    assert nu["error"] == {"kind": "quota", "message": "hit the limit", "user_action": "wait"}
    active = (await env.http.get("/api/tasks?scope=active", headers=BEARER)).json()
    assert [t["id"] for t in active["tasks"]] == ["t-new"]
    bad = await env.http.get("/api/tasks?scope=bogus", headers=BEARER)
    assert bad.status_code == 400 and bad.json()["error"] == "bad_request"


async def test_list_caps_at_200(env: SimpleNamespace) -> None:
    for i in range(205):
        add_task(env, f"t-{i:04d}", TaskState.SUCCEEDED, age_s=1000 - i)
    tasks = (await env.http.get("/api/tasks", headers=BEARER)).json()["tasks"]
    assert len(tasks) == 200 and tasks[0]["id"] == "t-0204"


async def test_task_detail(env: SimpleNamespace) -> None:
    err = ErrorInfo(ErrorKind.WORKER_BLOCKED, "needs a login", user_action="run `agent login`")
    blocked = CHANGELOG + "\n## 2026-12-22T10:06:00Z — BLOCKED — no access\nask for it\n"
    add_task(env, "t-d", TaskState.NEEDS_USER, changelog=blocked, decisions=DECISIONS, error=err,
             description=f"uses {TOKEN} somewhere")
    r = await env.http.get("/api/tasks/t-d", headers=BEARER)
    body = r.json()
    assert set(body) == {"task", "summary", "entries", "needs_user_sentence"}
    assert body["task"]["id"] == "t-d" and body["task"]["spec"]["harness"] == "claude-code"
    assert "worker_token" not in body["task"]
    assert body["summary"]["id"] == "t-d" and body["summary"]["entries"] == 4
    assert [e["title"] for e in body["entries"]] == ["Started", "Use argparse", "Added the flag", "BLOCKED — no access"]
    assert body["entries"][0] == {
        "file": "CHANGELOG.md", "timestamp": "2026-12-22T10:00:00Z", "title": "Started", "body": "read the code",
        "blocked": False,
    }
    assert body["entries"][-1]["blocked"] is True and body["summary"]["last_entry"]["blocked"] is True
    assert body["needs_user_sentence"].startswith("Task t-d needs the user: needs a login.")
    assert TOKEN not in r.text and "tok-t-d-secret" not in r.text
    missing = await env.http.get("/api/tasks/t-404", headers=BEARER)
    assert missing.status_code == 404 and missing.json() == {"error": "not_found"}
    running = add_task(env, "t-r")
    assert (await env.http.get(f"/api/tasks/{running.id}", headers=BEARER)).json()["needs_user_sentence"] is None


def _claude_log(worker_token: str) -> list[dict[str, Any]]:
    return [
        {"type": "system", "subtype": "init", "session_id": "s1", "permissionMode": "auto", "model": "opus"},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": f"Looking   around.\nMy token is {worker_token} and {TOKEN}."},
        ]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "pytest -q", "timeout": 5}},
        ]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": True}]}},
        {"type": "rate_limit_event", "info": {}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "y" * 500}]}},
        {"type": "result", "subtype": "success", "result": "All done", "is_error": False, "session_id": "s1"},
    ]


async def test_activity_claude(env: SimpleNamespace) -> None:
    task = add_task(env, "t-a")
    log = paths.task_log_file(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(o) for o in _claude_log(task.worker_token)]
    log.write_text("\n".join(lines) + "\nnot json\n{\"type\": \"assist")  # junk and a partial last line
    r = await env.http.get("/api/tasks/t-a/activity", headers=BEARER)
    body = r.json()
    assert body["truncated"] is False
    kinds = [e["kind"] for e in body["events"]]
    assert kinds == ["init", "text", "tool_started", "tool_completed", "text", "result"]
    ev = body["events"]
    assert ev[0]["summary"] == "model opus, permission mode auto"
    assert ev[1]["summary"] == "Looking around. My token is *** and ***."
    assert ev[2]["summary"] == "Bash pytest -q"
    assert ev[3]["summary"] == "Bash failed"
    assert len(ev[4]["summary"]) == 300 and ev[4]["summary"].endswith("…")
    assert ev[5] == {"kind": "result", "error": False, "summary": "All done"}
    assert task.worker_token not in r.text and TOKEN not in r.text
    limited = (await env.http.get("/api/tasks/t-a/activity?limit=2", headers=BEARER)).json()
    assert limited["truncated"] is True and [e["kind"] for e in limited["events"]] == ["text", "result"]
    assert (await env.http.get("/api/tasks/t-a/activity?limit=x", headers=BEARER)).status_code == 400
    assert (await env.http.get("/api/tasks/t-404/activity", headers=BEARER)).status_code == 404


async def test_activity_cursor_and_missing_log(env: SimpleNamespace) -> None:
    task = add_task(env, "t-cu", harness=Harness.CURSOR)
    assert (await env.http.get("/api/tasks/t-cu/activity", headers=BEARER)).json() == {
        "events": [], "truncated": False,
    }
    log = paths.task_log_file(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "tool_call", "subtype": "started", "call_id": "c1",
         "tool_call": {"shellToolCall": {"args": {"command": "ls -la"}}}},
        {"type": "tool_call", "subtype": "completed", "call_id": "c1",
         "tool_call": {"shellToolCall": {"args": {"command": "ls -la"}, "result": {"success": {"exitCode": 0}}}}},
        {"type": "thinking", "subtype": "delta", "text": "hmm"},
        {"type": "result", "subtype": "error", "result": "", "is_error": True},
    ]
    log.write_text("".join(json.dumps(o) + "\n" for o in lines))
    events = (await env.http.get("/api/tasks/t-cu/activity", headers=BEARER)).json()["events"]
    assert events == [
        {"kind": "tool_started", "summary": "shell ls -la"},  # its successful completion folds in
        {"kind": "result", "error": True, "summary": "error"},
    ]


async def test_state_update(env: SimpleNamespace) -> None:
    add_task(env, "t-x")
    add_task(env, "t-y")
    add_task(env, "t-done", TaskState.SUCCEEDED)
    url = "/api/tasks/{}/state-update"
    r = await env.http.post(url.format("t-x"), headers=BEARER, json={"to": "failed", "reason": "API down"})
    assert r.status_code == 200 and r.json()["task"]["state"] == "failed" and "worker_token" not in r.json()["task"]
    assert env.store.get("t-x").error.message == "API down"
    assert "— Finished by state-update" in (env.home / "tasks" / "t-x" / "CHANGELOG.md").read_text()
    # refused, nothing changed: an ended task; done with no worker run in this server; failed with no reason
    for tid, body in (("t-done", {"to": "cancelled"}), ("t-y", {}), ("t-y", {"to": "failed"})):
        r = await env.http.post(url.format(tid), headers=BEARER, json=body)
        assert r.status_code == 409 and r.json()["error"] == "refused" and r.json()["detail"], (tid, body)
    assert env.store.get("t-y").state == TaskState.RUNNING and env.store.get("t-y").warnings == []
    for bad in ({"to": "merged"}, {"commit": "yes"}, {"reason": 3}, ["done"]):
        r = await env.http.post(url.format("t-y"), headers=BEARER, json=bad)
        assert r.status_code == 400 and r.json()["error"] == "bad_request", bad
    r = await env.http.post(url.format("t-y"), headers=BEARER, content=b"not json")
    assert r.status_code == 400
    assert (await env.http.post(url.format("t-404"), headers=BEARER, json={})).status_code == 404
    assert (await env.http.post(url.format("t-y"), json={"to": "cancelled"})).status_code == 401


async def test_cancel(env: SimpleNamespace) -> None:
    add_task(env, "t-x")
    add_task(env, "t-done", TaskState.SUCCEEDED)
    r = await env.http.post("/api/tasks/t-x/cancel", headers=BEARER)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"task"} and body["task"]["state"] == "cancelled" and "worker_token" not in body["task"]
    assert env.store.get("t-x").state == TaskState.CANCELLED
    done = (await env.http.post("/api/tasks/t-done/cancel", headers=BEARER)).json()
    assert done["task"]["state"] == "succeeded"
    missing = await env.http.post("/api/tasks/t-404/cancel", headers=BEARER)
    assert missing.status_code == 404 and missing.json() == {"error": "not_found"}
    assert (await env.http.get("/api/tasks/t-x/cancel", headers=BEARER)).status_code in (404, 405)


# ---------------------------------------------------------------- SSE


async def _events(lines: AsyncIterator[str], n: int, timeout: float = 10.0) -> list[tuple[str, Any]]:
    """Read n SSE events (skipping pings unless asked), bounded by a timeout."""
    out: list[tuple[str, Any]] = []
    event, data = None, None
    async with asyncio.timeout(timeout):
        async for line in lines:
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
            elif line == "" and event is not None:
                out.append((event, data))
                event, data = None, None
                if len(out) >= n:
                    break
    return out


async def test_sse_snapshot_then_task_events(env: SimpleNamespace) -> None:
    task = add_task(env, "t-s", TaskState.QUEUED, changelog="")
    add_task(env, "t-fin", TaskState.SUCCEEDED, age_s=99)
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        lines = r.aiter_lines()
        [(name, snap)] = await _events(lines, 1)
        assert name == "snapshot"
        assert [t["id"] for t in snap["tasks"]] == ["t-s", "t-fin"]
        assert snap["tasks"][0]["state"] == "queued"

        # a state change saved by the runner
        live = env.service.get(task.id)
        live.state = TaskState.RUNNING
        env.service._save(live)
        [(name, summary)] = await _events(lines, 1)
        assert name == "task" and summary["id"] == "t-s" and summary["state"] == "running"

        # a new docs entry, picked up by the poll (no save)
        (Path(task.docs_path) / "CHANGELOG.md").write_text("## 2026-12-22T11:00:00Z — Milestone\nbody\n")
        [(name, summary)] = await _events(lines, 1)
        assert name == "task" and summary["entries"] == 1 and summary["last_entry"]["title"] == "Milestone"

        # a cancel through the API, and a brand-new task
        await env.http.post("/api/tasks/t-s/cancel", headers=BEARER)
        [(name, summary)] = await _events(lines, 1)
        assert name == "task" and summary["state"] == "cancelled" and summary["terminal"] is True
        add_task(env, "t-later")
        env.service._notify_change()  # what submit() does after storing a new task
        [(name, summary)] = await _events(lines, 1)
        assert name == "task" and summary["id"] == "t-later"


async def test_sse_ping(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api.Dashboard, "PING_S", 0.2)
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r:
        got = await _events(r.aiter_lines(), 2, timeout=5)
    assert got == [("snapshot", {"tasks": [], "server_time": got[0][1]["server_time"]}), ("ping", {})]


async def test_sse_raw_framing(env: SimpleNamespace) -> None:
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r:
        async with asyncio.timeout(5):
            chunk = b""
            async for part in r.aiter_bytes():
                chunk += part
                if b"\n\n" in chunk:
                    break
    assert chunk.startswith(b"event: snapshot\ndata: {")
    assert chunk.endswith(b"}\n\n")


async def test_sse_ends_when_dashboard_stops(env: SimpleNamespace) -> None:
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r:
        lines = r.aiter_lines()
        await _events(lines, 1)
        env.dash.stop()
        async with asyncio.timeout(5):
            rest = [line async for line in lines]
    assert rest == []


async def test_sse_client_disconnect_frees_the_stream(env: SimpleNamespace) -> None:
    for _ in range(3):
        async with env.http.stream("GET", "/api/events", headers=BEARER) as r:
            await _events(r.aiter_lines(), 1)
    # the env fixture's shutdown would hang (and fail its 10 s wait) if a stream were still open


async def test_exit_signal_ends_open_streams_and_shutdown_is_prompt(
    bridge_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # sse-starlette (used by the MCP SDK) patches uvicorn.Server.handle_exit to set a process-wide
    # flag that ends every later SSE response; have it restored after this test.
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit", AppStatus.should_exit)
    service = TaskService(TaskStore(paths.db_file()), Config())
    port = _free_port()
    app = build_app(service, token=TOKEN, port=port)
    srv, serve_task = await _start(app, port, ExitAwareServer, on_exit=app.state.dashboard.stop)
    try:
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as http:
            async with http.stream("GET", "/api/events", headers=BEARER) as r:
                lines = r.aiter_lines()
                await _events(lines, 1)
                srv.handle_exit(signal.SIGTERM, None)
                srv._captured_signals.clear()  # don't let uvicorn re-raise SIGTERM at pytest
                async with asyncio.timeout(5):
                    assert [line async for line in lines] == []
        await asyncio.wait_for(serve_task, 5)
    finally:
        if not serve_task.done():
            srv.should_exit = True
            await asyncio.wait_for(serve_task, 10)


# ---------------------------------------------------------------- web GUI files


@pytest.fixture
def web_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!DOCTYPE html><title>Bridge</title>")
    (web / "app.js").write_text("console.log('hi')")
    (web / "style.css").write_text("body{}")
    (web / "img").mkdir()
    (web / "img" / "logo.svg").write_text("<svg/>")
    (web / ".hidden").write_text("nope")
    (tmp_path / "secret.txt").write_text("SECRET")
    (web / "link.txt").symlink_to(tmp_path / "secret.txt")
    monkeypatch.setattr(api, "WEB_DIR", web)
    return web


def _assert_ui_headers(r: httpx2.Response) -> None:
    assert r.headers["content-security-policy"] == api.UI_HEADERS["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


async def test_root_redirects_to_ui(env: SimpleNamespace) -> None:
    r = await env.http.get("/")
    assert r.status_code == 307 and r.headers["location"] == "/ui/"
    r = await env.http.get("/ui")
    assert r.status_code == 307 and r.headers["location"] == "/ui/"


async def test_ui_serves_files_without_auth(env: SimpleNamespace, web_dir: Path) -> None:
    r = await env.http.get("/ui/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "<title>Bridge</title>" in r.text
    _assert_ui_headers(r)
    js = await env.http.get("/ui/static/app.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    _assert_ui_headers(js)
    css = await env.http.get("/ui/static/style.css")
    assert css.headers["content-type"].startswith("text/css")
    svg = await env.http.get("/ui/static/img/logo.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")


@pytest.mark.parametrize(
    "path",
    [
        "/ui/static/%2e%2e/secret.txt",
        "/ui/static/..%2fsecret.txt",
        "/ui/static/img/%2e%2e/%2e%2e/secret.txt",
        "/ui/static/.hidden",
        "/ui/static/link.txt",
        "/ui/static/",
        "/ui/static/img",
        "/ui/static/nope.js",
        "/ui/static/%5c..%5csecret.txt",
    ],
)
async def test_static_traversal_and_listing_refused(env: SimpleNamespace, web_dir: Path, path: str) -> None:
    r = await env.http.get(path)
    assert r.status_code == 404, path
    assert "SECRET" not in r.text
    _assert_ui_headers(r)


async def test_ui_without_index_is_503(env: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "WEB_DIR", tmp_path / "no-web")
    r = await env.http.get("/ui/")
    assert r.status_code == 503 and "web dashboard" in r.text
    _assert_ui_headers(r)
    assert (await env.http.get("/ui/static/app.js")).status_code == 404


# ---------------------------------------------------------------- units


def test_sessions_unit() -> None:
    now = [0.0]
    s = api.Sessions(clock=lambda: now[0])
    code = s.new_code()
    session = s.redeem(code)
    assert session and s.valid(session)
    assert s.redeem(code) is None and s.redeem(None) is None and s.redeem("") is None
    assert not s.valid(None) and not s.valid("x")
    for _ in range(api.Sessions.MAX_CODES + 10):
        s.new_code()
    assert len(s._codes) <= api.Sessions.MAX_CODES


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("127.0.0.1:7878", True), ("localhost", True), ("[::1]:1", True), ("LOCALHOST:7878", True),
        ("", False), ("::1", False), ("evil.com", False), ("127.0.0.1:x", False), ("a@127.0.0.1", False),
        ("127.0.0.1/x", False), ("0.0.0.0:7878", False),
    ],
)
def test_is_loopback_host(host: str, ok: bool) -> None:
    assert api.is_loopback_host(host) is ok


def test_local_base_url() -> None:
    assert config.local_base_url("127.0.0.1", 7878) == "http://127.0.0.1:7878"
    assert config.local_base_url("::1", 9) == "http://[::1]:9"
    assert config.local_base_url("[::1]", 9) == "http://[::1]:9"


# ---------------------------------------------------------------- review follow-ups


async def test_tokens_redacted_before_clipping(env: SimpleNamespace) -> None:
    """A token straddling a cut point must not leak its first part."""
    tok = "tok-straddle-" + "s" * 30
    title_pad = "t" * (api.TITLE_MAX - 10)  # the token starts 10 chars before the 100-char cut
    task = add_task(env, "t-tr", description=title_pad + tok + " tail", worker_token=tok)
    log = paths.task_log_file(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    text_pad = "x" * (api.SUMMARY_MAX - 10)  # ... and 10 chars before the 300-char cut
    args_pad = "c" * 190  # ... and 10 chars before the 200-char tool-args cut
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text_pad + tok}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text_pad + TOKEN}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": args_pad + tok}},
        ]}},
    ]
    log.write_text("".join(json.dumps(o) + "\n" for o in lines))
    leaks = [tok[:8], TOKEN[:8]]
    r = await env.http.get("/api/tasks/t-tr/activity", headers=BEARER)
    summaries = [e["summary"] for e in r.json()["events"]]
    assert summaries[0] == text_pad + "***" and summaries[1] == text_pad + "***"
    assert summaries[2] == "Bash " + args_pad + "***"
    listing = await env.http.get("/api/tasks", headers=BEARER)
    detail = await env.http.get("/api/tasks/t-tr", headers=BEARER)
    for resp in (r, listing, detail):
        assert not any(leak in resp.text for leak in leaks), resp.url
    title = (await env.http.get("/api/tasks", headers=BEARER)).json()["tasks"][0]["title"]
    assert title == title_pad + "*** tail"


async def test_activity_drops_text_repeated_as_result(env: SimpleNamespace) -> None:
    task = add_task(env, "t-dup")
    log = paths.task_log_file(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Working"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Finished:  all good"}]}},
        {"type": "result", "subtype": "success", "result": "Finished: all good", "is_error": False},
    ]
    log.write_text("".join(json.dumps(o) + "\n" for o in lines))
    events = (await env.http.get("/api/tasks/t-dup/activity", headers=BEARER)).json()["events"]
    assert events == [
        {"kind": "text", "summary": "Working"},
        {"kind": "result", "error": False, "summary": "Finished: all good"},
    ]


async def test_root_is_guarded_like_ui(env: SimpleNamespace) -> None:
    r = await env.http.get("/", headers={"Host": "evil.example"})
    assert r.status_code == 403
    r = await env.http.get("/")
    assert r.status_code == 307
    _assert_ui_headers(r)


async def test_login_url_uses_configured_host_and_port(env: SimpleNamespace) -> None:
    r = await env.http.post("/api/ui-session", headers={**BEARER, "Host": f"localhost:{env.port}"})
    assert r.json()["login_url"].startswith(f"http://127.0.0.1:{env.port}/ui/login?code=")


def test_sessions_use_wall_clock() -> None:
    assert api.Sessions().clock is time.time


async def test_one_shared_poller_and_cleanup(env: SimpleNamespace) -> None:
    task = add_task(env, "t-sh", TaskState.QUEUED)
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r1:
        l1 = r1.aiter_lines()
        await _events(l1, 1)
        poller = env.dash._poller
        async with env.http.stream("GET", "/api/events", headers=BEARER) as r2:
            l2 = r2.aiter_lines()
            [(_, snap)] = await _events(l2, 1)
            assert [t["id"] for t in snap["tasks"]] == ["t-sh"]
            assert env.dash._poller is poller and len(env.dash._subscribers) == 2
            live = env.service.get(task.id)
            live.state = TaskState.RUNNING
            env.service._save(live)
            for lines in (l1, l2):
                [(name, summary)] = await _events(lines, 1)
                assert name == "task" and summary["state"] == "running"
    for _ in range(100):
        if not env.dash._open:
            break
        await asyncio.sleep(0.02)
    assert not env.dash._open and not env.dash._subscribers and env.dash._poller is None
    assert poller.done()


async def test_stream_cap(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "MAX_STREAMS", 2)
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r1:
        l1 = r1.aiter_lines()  # keep a reference: a collected iterator closes the response
        await _events(l1, 1)
        async with env.http.stream("GET", "/api/events", headers=BEARER) as r2:
            l2 = r2.aiter_lines()
            await _events(l2, 1)
            assert len(env.dash._open) == 2
            r3 = await env.http.get("/api/events", headers=BEARER)
            assert r3.status_code == 503 and r3.json()["error"] == "too_many_streams"
    for _ in range(100):
        if not env.dash._open:
            break
        await asyncio.sleep(0.02)
    async with env.http.stream("GET", "/api/events", headers=BEARER) as r4:
        assert r4.status_code == 200


async def test_list_queries_only_the_newest_200(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    original = env.service.list

    def spy(*args: Any, **kw: Any) -> list[Task]:
        calls.append(kw)
        return original(*args, **kw)

    monkeypatch.setattr(env.service, "list", spy)
    add_task(env, "t-1")
    await env.http.get("/api/tasks", headers=BEARER)
    await env.http.get("/api/tasks?scope=active", headers=BEARER)
    assert calls == [{"terminal": None, "limit": 200}, {"terminal": False, "limit": 200}]


async def test_exit_signal_releases_pending_wait_task(bridge_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On the exit signal a wait_task blocked on a running task returns its current state as a
    normal result, instead of being cut off by the graceful-shutdown timeout."""
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit", AppStatus.should_exit)
    store = TaskStore(paths.db_file())
    service = TaskService(store, Config())
    port = _free_port()
    app = build_app(service, token=TOKEN, port=port)
    srv, serve_task = await _start(app, port, ExitAwareServer, on_exit=app.state.dashboard.stop)
    spec = TaskSpec(harness=Harness.CURSOR, description="d", success_criteria=["s"], verification=["true"],
                    repo_path="/tmp")
    store.create(Task(id="t-wait", spec=spec, state=TaskState.RUNNING, worker_token="tok-wait-secret"))
    try:
        headers = {**BEARER, "X-Bridge-Task": "${BRIDGE_TASK_TOKEN}"}
        async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=60)) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as c:
                call = asyncio.create_task(c.call_tool("wait_task", {"task_id": "t-wait", "timeout_s": 40}))
                await asyncio.sleep(0.5)
                assert not call.done()
                loop = asyncio.get_running_loop()
                t0 = loop.time()
                srv.handle_exit(signal.SIGTERM, None)
                srv._captured_signals.clear()  # don't let uvicorn re-raise SIGTERM at pytest
                result = await asyncio.wait_for(call, 5)
                assert loop.time() - t0 < 2
        assert not result.is_error
        body = json.loads(result.content[0].text)
        assert body["task_id"] == "t-wait" and body["state"] == "running"
        await asyncio.wait_for(serve_task, 10)
    finally:
        if not serve_task.done():
            srv.should_exit = True
            await asyncio.wait_for(serve_task, 10)


async def test_activity_pi_shows_what_matters(env: SimpleNamespace) -> None:
    """A Pi log as the runner writes it (through PiAdapter.log_line): the guard notice, tool calls,
    failed calls with the guard's reason, and the result. Successful completions fold away."""
    from bridge.adapters.pi import PiAdapter

    task = add_task(env, "t-pi", harness=Harness.PI)
    log = paths.task_log_file(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    adapter = PiAdapter()
    raw = (Path(__file__).parent / "fixtures" / "pi_guard_block.jsonl").read_text().splitlines()
    log.write_text("".join(f"{kept}\n" for line in raw if (kept := adapter.log_line(line)) is not None))
    events = (await env.http.get("/api/tasks/t-pi/activity", headers=BEARER)).json()["events"]
    kinds = [e["kind"] for e in events]
    assert kinds[:2] == ["init", "notice"] and kinds[-1] == "result"
    assert events[1]["summary"].startswith("Bridge guard active (policy 385fd1b0a5ab")
    failed = [e["summary"] for e in events if e["kind"] == "tool_completed"]
    assert any(s.startswith("bash failed: Bridge: git push is not allowed") for s in failed)
    assert all("failed" in s for s in failed)  # successes don't get a line of their own
    assert sum(k == "tool_started" for k in kinds) > len(failed)
