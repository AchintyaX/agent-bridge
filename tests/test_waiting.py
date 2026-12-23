"""`bridge wait`: the real app and TaskService (temp BRIDGE_HOME) on a free port, followed through
the real event stream with the real HTTP client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_api import TOKEN, _free_port, add_task, env

from bridge import cli, waiting
from bridge.models import ErrorInfo, ErrorKind, TaskState
from bridge.tui.client import ApiError, HttpBridgeApi, ServerUnavailable

__all__ = ["env"]  # pytest fixture used below


def _api(env: SimpleNamespace, token: str = TOKEN) -> HttpBridgeApi:
    return HttpBridgeApi(env.base, token)


async def _wait(env: SimpleNamespace, task_id: str, **kw) -> waiting.Outcome:
    api = _api(env, kw.pop("token", TOKEN))
    try:
        return await waiting.wait(api, task_id, **kw)
    finally:
        await api.aclose()


def _save(env: SimpleNamespace, task_id: str, **changes) -> None:
    live = env.service.get(task_id)
    for k, v in changes.items():
        setattr(live, k, v)
    env.service._save(live)


async def _later(delay: float, fn, *args, **kw) -> None:
    await asyncio.sleep(delay)
    fn(*args, **kw)


async def test_already_finished_returns_at_once(env: SimpleNamespace) -> None:
    add_task(env, "t-done", TaskState.SUCCEEDED)
    _save(env, "t-done", merged_commit="abcdef1234567890",
          verification_report=[{"command": "pytest", "exit_code": 0, "output": "ok", "timed_out": False}])  # fmt: skip
    out = await asyncio.wait_for(_wait(env, "t-done"), 5)
    assert out.code == waiting.EXIT_SUCCEEDED
    assert out.line.startswith("Task t-done succeeded in ") and "merged into main at abcdef1234" in out.line
    assert "Checks: 1/1 passed." in out.line
    assert out.task is not None and out.task["state"] == "succeeded" and "spec" not in out.task


async def test_running_then_failed(env: SimpleNamespace) -> None:
    add_task(env, "t-f")
    report = [
        {"command": "pytest -q", "exit_code": 0, "output": "ok", "timed_out": False},
        {"command": "ruff check .", "exit_code": 1, "output": "E501", "timed_out": False},
    ]
    err = ErrorInfo(kind=ErrorKind.VERIFICATION_FAILED, message="1 of 2 checks failed")
    waiter = asyncio.create_task(_wait(env, "t-f"))
    await asyncio.sleep(0.5)
    assert not waiter.done()
    _save(env, "t-f", state=TaskState.FAILED, verification_report=report, error=err, branch="bridge/t-f")
    out = await asyncio.wait_for(waiter, 10)
    assert out.code == waiting.EXIT_FAILED
    assert "failed after" in out.line and "(verification_failed)." in out.line
    assert "Checks: 1/2 passed (failed: `ruff check .`)." in out.line
    assert "branch bridge/t-f" in out.line and "Nothing was merged" in out.line
    assert len(out.line) <= waiting.MAX_LINE


def test_failed_line_keeps_the_useful_parts_when_fields_are_long() -> None:
    from test_views import _task

    long_cmd = "python3 tool.py --help > /tmp/h.txt && for f in " + "--flag " * 60 + "; do grep -q $f; done"
    report = [{"command": long_cmd, "exit_code": 1, "output": "x", "timed_out": False}] + [
        {"command": f"check-{i}", "exit_code": 1, "output": "x", "timed_out": False} for i in range(4)
    ]
    err = ErrorInfo(kind=ErrorKind.VERIFICATION_FAILED, message="Verification failed: " + long_cmd)
    task = _task(state=TaskState.FAILED, verification_report=report, error=err, updated_at=1543.0)
    line = waiting.final_line(task, {})
    assert len(line) <= waiting.MAX_LINE
    assert "Checks: 0/5 passed (failed: `python3 tool.py" in line and "and 2 more)" in line
    assert "Its work is kept on branch bridge/t-1. Nothing was merged. Use get_task for details." in line
    crash = _task(state=TaskState.FAILED, error=ErrorInfo(kind=ErrorKind.CRASHED, message="exit 1: " + "x" * 500))
    line = waiting.final_line(crash, {})
    assert "(crashed): exit 1: x" in line and line.endswith("Use get_task for details.")


def test_succeeded_without_commits_says_nothing_was_merged() -> None:
    from test_views import _task

    task = _task(state=TaskState.SUCCEEDED, merged_commit=None, warnings=["the worker made no commits"])
    line = waiting.final_line(task, {})
    assert "no commits, so nothing was merged into main" in line and " at ." not in line


def test_needs_user_sentence_is_never_clipped_or_respaced() -> None:
    from test_views import _task

    action = "Run these in a terminal:\n    agent logout\n    agent login\n" + "then wait. " * 120
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Not logged in.", user_action=action)
    task = _task(state=TaskState.NEEDS_USER, error=err)
    line = waiting.final_line(task, {})
    assert line.endswith(action.strip()) and "\n    agent login" in line


def test_needs_user_line_is_the_sentence_alone() -> None:
    from test_views import _task

    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Not logged in.", user_action="agent login")
    task = _task(state=TaskState.NEEDS_USER, error=err)
    assert waiting.final_line(task, {}).endswith("Tell the user: agent login")  # built when the API omits it


async def test_server_errors_while_finishing_are_7(env: SimpleNamespace, monkeypatch) -> None:
    add_task(env, "t-e", TaskState.SUCCEEDED)
    api = _api(env)
    calls = {"n": 0}
    real = api.get_task

    async def flaky(task_id: str):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ApiError("server returned HTTP 500", 500)
        return await real(task_id)

    monkeypatch.setattr(api, "get_task", flaky)
    try:
        out = await waiting.wait(api, "t-e")
    finally:
        await api.aclose()
    assert out.code == waiting.EXIT_UNREACHABLE and "HTTP 500" in out.line


async def test_task_outside_the_stream_window_is_polled(env: SimpleNamespace, monkeypatch) -> None:
    add_task(env, "t-old")
    api = _api(env)

    async def no_rows(on_status):
        on_status("live", None)
        yield "snapshot", {"tasks": []}  # the stream covers only the newest 200 tasks
        await asyncio.sleep(60)

    monkeypatch.setattr(api, "events", no_rows)
    later = asyncio.create_task(_later(0.3, _save, env, "t-old", state=TaskState.CANCELLED))
    try:
        out = await asyncio.wait_for(waiting.wait(api, "t-old", poll_s=0.1), 10)
    finally:
        await api.aclose()
        await later
    assert out.code == waiting.EXIT_CANCELLED


async def test_needs_user_line_opens_with_the_sentence(env: SimpleNamespace) -> None:
    add_task(env, "t-n")
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Cursor CLI is not logged in.", user_action="agent login")
    later = asyncio.create_task(_later(0.3, _save, env, "t-n", state=TaskState.NEEDS_USER, error=err))
    out = await asyncio.wait_for(_wait(env, "t-n"), 10)
    await later
    assert out.code == waiting.EXIT_NEEDS_USER
    assert out.line.startswith("Task t-n needs the user") and out.line.endswith("Tell the user: agent login")


async def test_cancelled(env: SimpleNamespace) -> None:
    add_task(env, "t-c")
    waiter = asyncio.create_task(_wait(env, "t-c"))
    await asyncio.sleep(0.3)
    await env.http.post("/api/tasks/t-c/cancel", headers={"Authorization": f"Bearer {TOKEN}"})
    out = await asyncio.wait_for(waiter, 10)
    assert out.code == waiting.EXIT_CANCELLED and "was cancelled" in out.line


async def test_milestone_and_re_arm(env: SimpleNamespace) -> None:
    task = add_task(env, "t-m", changelog="## 2026-12-22T10:00:00Z — Started\n")
    changelog = Path(task.docs_path) / "CHANGELOG.md"
    waiter = asyncio.create_task(_wait(env, "t-m", until="milestone"))
    await asyncio.sleep(0.4)
    assert not waiter.done()  # the entry that was already there doesn't count
    changelog.write_text(changelog.read_text() + "## 2026-12-22T10:05:00Z — Tests written\n")
    out = await asyncio.wait_for(waiter, 10)
    assert out.code == waiting.EXIT_MILESTONE
    assert "new CHANGELOG entry “Tests written”" in out.line
    assert out.line.endswith("bridge wait t-m --until milestone --after 2")
    # Re-armed with --after 2: only the next entry (or the end) wakes it.
    waiter = asyncio.create_task(_wait(env, "t-m", until="milestone", after=2))
    await asyncio.sleep(0.4)
    assert not waiter.done()
    _save(env, "t-m", state=TaskState.SUCCEEDED, merged_commit="abc")
    assert (await asyncio.wait_for(waiter, 10)).code == waiting.EXIT_SUCCEEDED


async def test_terminal_mode_ignores_entries(env: SimpleNamespace) -> None:
    task = add_task(env, "t-t")
    out_task = asyncio.create_task(_wait(env, "t-t", timeout_s=1.5))
    await asyncio.sleep(0.3)
    (Path(task.docs_path) / "CHANGELOG.md").write_text("## 2026-12-22T10:05:00Z — Progress\n")
    out = await asyncio.wait_for(out_task, 10)
    assert out.code == waiting.EXIT_TIMEOUT
    assert "Stopped waiting after 1s: task t-t is still running (latest: CHANGELOG entry “Progress”)" in out.line
    assert out.line.endswith("bridge wait t-t") and "To keep waiting: /" in out.line  # full path
    assert out.task is not None and out.task["task_id"] == "t-t"  # the same status shape as on exit 0


async def test_unknown_task_and_wrong_token(env: SimpleNamespace) -> None:
    assert (await _wait(env, "t-nope")).code == waiting.EXIT_UNKNOWN_TASK
    add_task(env, "t-x")
    out = await _wait(env, "t-x", token="wrong")
    assert out.code == waiting.EXIT_UNREACHABLE and "refused the token" in out.line


async def test_server_down() -> None:
    api = HttpBridgeApi(f"http://127.0.0.1:{_free_port()}", TOKEN)
    try:
        out = await waiting.wait(api, "t-1")
    finally:
        await api.aclose()
    assert out.code == waiting.EXIT_UNREACHABLE and "bridge doctor" in out.line


def _lost_stream(api: HttpBridgeApi, monkeypatch, down_calls: int | None) -> None:
    """The stream drops; then get_task fails `down_calls` times (None: forever) before answering."""
    real = api.get_task
    calls = {"n": 0}

    async def events(on_status):
        on_status("connecting", None)
        on_status("reconnecting", "connection refused")
        yield "ping", {}  # pragma: no cover - never reached

    async def get_task(task_id: str):
        calls["n"] += 1
        if calls["n"] > 1 and (down_calls is None or calls["n"] <= 1 + down_calls):
            raise ServerUnavailable("Bridge server not reachable at http://127.0.0.1:1 (refused)")
        return await real(task_id)

    monkeypatch.setattr(api, "events", events)
    monkeypatch.setattr(api, "get_task", get_task)


async def test_server_lost_mid_wait(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    add_task(env, "t-l")
    api = _api(env)
    _lost_stream(api, monkeypatch, down_calls=None)
    try:
        out = await asyncio.wait_for(waiting.wait(api, "t-l", poll_s=0.02, down_limit_s=0.1), 10)
    finally:
        await api.aclose()
    assert out.code == waiting.EXIT_UNREACHABLE and "Lost the Bridge server" in out.line


async def test_server_back_after_a_short_outage(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream drops and three polls fail (a restart); the next poll sees the task failed."""
    add_task(env, "t-o")
    api = _api(env)
    _lost_stream(api, monkeypatch, down_calls=3)
    err = ErrorInfo(kind=ErrorKind.CRASHED, message="the server restarted")
    later = asyncio.create_task(_later(0.01, _save, env, "t-o", state=TaskState.FAILED, error=err))
    try:
        out = await asyncio.wait_for(waiting.wait(api, "t-o", poll_s=0.05, down_limit_s=5), 10)
    finally:
        await api.aclose()
        await later
    assert out.code == waiting.EXIT_FAILED and "the server restarted" in out.line


# ---------------------------------------------------------------- the command


def test_cli_refuses_inside_a_worker(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("BRIDGE_TASK_TOKEN", "tok-w")
    assert cli.main(["wait", "t-1"]) == waiting.EXIT_USAGE
    assert "workers can't use it" in capsys.readouterr().err


def test_cli_without_token(bridge_home: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    assert cli.main(["wait", "t-1"]) == waiting.EXIT_UNREACHABLE
    assert "bridge doctor" in capsys.readouterr().out


def test_cli_unreadable_token_is_7_not_1(bridge_home: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """A sandboxed shell can't read ~/.bridge/token: that's "unreachable", never "the task failed"."""
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    tok = bridge_home / "token"
    tok.write_text("secret\n")
    tok.chmod(0)
    try:
        assert cli.main(["wait", "t-1"]) == waiting.EXIT_UNREACHABLE
    finally:
        tok.chmod(0o600)
    assert "wait_task" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv", [["--timeout", "-5"], ["--timeout", "nan"], ["--until", "milestone", "--after", "-1"]]
)
def test_cli_bad_numbers_are_usage_errors(monkeypatch: pytest.MonkeyPatch, capsys, argv) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    assert cli.main(["wait", "t-1", *argv]) == waiting.EXIT_USAGE
    assert "bridge wait:" in capsys.readouterr().err


def test_cli_unexpected_error_is_not_exit_1(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_local_api", lambda: (_ for _ in ()).throw(ValueError("bad config.toml")))
    assert cli.main(["wait", "t-1"]) == waiting.EXIT_UNREACHABLE
    assert "bad config.toml" in capsys.readouterr().out


async def test_token_rotation_is_picked_up_mid_wait(env: SimpleNamespace) -> None:
    """The client starts with a token the server no longer takes (rotated since): it re-reads the
    token and carries on with the same wait, stream included."""
    add_task(env, "t-r", changelog="## 2026-12-22T10:00:00Z — Started\n")
    api = _api(env, token="old-rotated-token")
    waiter = asyncio.create_task(waiting.wait(api, "t-r", until="milestone", reload_token=lambda: TOKEN))
    try:
        await asyncio.sleep(0.5)
        assert not waiter.done()  # following the stream with the new token
        _save(env, "t-r", state=TaskState.SUCCEEDED, merged_commit="abc")
        out = await asyncio.wait_for(waiter, 10)
    finally:
        await api.aclose()
    assert out.code == waiting.EXIT_SUCCEEDED


async def test_refused_token_without_a_new_one_is_7(env: SimpleNamespace) -> None:
    add_task(env, "t-r2")
    api = _api(env, token="old-rotated-token")
    try:
        out = await waiting.wait(api, "t-r2", reload_token=lambda: "old-rotated-token")
    finally:
        await api.aclose()
    assert out.code == waiting.EXIT_UNREACHABLE and "refused the token" in out.line


async def test_stream_at_its_limit_falls_back_to_polling(env: SimpleNamespace, monkeypatch) -> None:
    """With MAX_STREAMS open, /api/events answers 503: the task API still works, so poll."""
    add_task(env, "t-503")
    api = _api(env)

    async def full(on_status):
        on_status("connecting", None)
        on_status("reconnecting", "HTTP 503; retrying in 0.5s")
        yield "ping", {}  # pragma: no cover - never reached

    monkeypatch.setattr(api, "events", full)
    later = asyncio.create_task(_later(0.3, _save, env, "t-503", state=TaskState.SUCCEEDED, merged_commit="abc"))
    try:
        out = await asyncio.wait_for(waiting.wait(api, "t-503", poll_s=0.1), 10)
    finally:
        await api.aclose()
        await later
    assert out.code == waiting.EXIT_SUCCEEDED


async def test_milestone_reports_every_entry_that_arrived_together(env: SimpleNamespace) -> None:
    task = add_task(env, "t-b", changelog="## 2026-12-22T10:00:00Z — Started\n")
    waiter = asyncio.create_task(_wait(env, "t-b", until="milestone"))
    await asyncio.sleep(0.4)
    (Path(task.docs_path) / "DECISIONS.md").write_text("## 2026-12-22T10:04:00Z — Use SQLite\n")
    (Path(task.docs_path) / "CHANGELOG.md").write_text(
        "## 2026-12-22T10:00:00Z — Started\n## 2026-12-22T10:05:00Z — Tests written\n"
    )
    out = await asyncio.wait_for(waiter, 10)
    assert out.code == waiting.EXIT_MILESTONE
    assert "2 new entries" in out.line and "“Use SQLite”" in out.line and "“Tests written”" in out.line
    assert out.line.endswith("--until milestone --after 3") and len(out.line) <= waiting.MAX_LINE


async def test_cli_json_output(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    add_task(env, "t-j", TaskState.CANCELLED)
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_local_api", lambda: (env.base, TOKEN))
    code = await asyncio.to_thread(cli.main, ["wait", "t-j", "--json"])
    assert code == waiting.EXIT_CANCELLED
    body = json.loads(capsys.readouterr().out)
    assert body["task_id"] == "t-j" and body["exit_code"] == 4 and body["status"]["state"] == "cancelled"


async def test_cli_json_on_unknown_task_and_refused_token(env: SimpleNamespace, monkeypatch, capsys) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_local_api", lambda: (env.base, TOKEN))
    assert await asyncio.to_thread(cli.main, ["wait", "t-nope", "--json"]) == waiting.EXIT_UNKNOWN_TASK
    body = json.loads(capsys.readouterr().out)
    assert body["exit_code"] == 8 and body["status"] is None and "no task t-nope" in body["summary"]
    add_task(env, "t-x")
    monkeypatch.setattr(cli, "_local_api", lambda: (env.base, "wrong"))
    assert await asyncio.to_thread(cli.main, ["wait", "t-x", "--json"]) == waiting.EXIT_UNREACHABLE
    body = json.loads(capsys.readouterr().out)
    assert body["exit_code"] == 7 and body["status"] is None


def test_cli_usage_error_is_2(capsys) -> None:
    assert cli.main(["wait"]) == 2
    assert cli.main(["wait", "t-1", "--until", "forever"]) == 2
