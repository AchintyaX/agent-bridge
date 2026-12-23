"""`bridge state-update`: the command against the real app and TaskService (temp BRIDGE_HOME) on a
free port. How the server finishes a stuck task (stop, commit, rebase, verify, merge) is tested
against the runner in test_runner.py."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_api import TOKEN, add_task, env

from bridge import cli, waiting
from bridge.models import TaskState

__all__ = ["env"]  # pytest fixture used below


@pytest.fixture
def local(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_local_api", lambda: (env.base, TOKEN))
    return env


async def _cli(*argv: str) -> int:
    return await asyncio.to_thread(cli.main, ["state-update", *argv])


async def test_to_failed_ends_the_task_and_prints_its_line(local: SimpleNamespace, capsys) -> None:
    add_task(local, "t-x")
    assert await _cli("t-x", "--to", "failed", "--reason", "the API it needs is down") == waiting.EXIT_FAILED
    out = capsys.readouterr().out
    assert "t-x" in out and "the API it needs is down" in out
    assert local.store.get("t-x").state is TaskState.FAILED


async def test_to_cancelled(local: SimpleNamespace, capsys) -> None:
    add_task(local, "t-x")
    assert await _cli("t-x", "--to", "cancelled", "--json") == waiting.EXIT_CANCELLED
    body = json.loads(capsys.readouterr().out)
    assert body["exit_code"] == 4 and body["status"]["state"] == "cancelled"


async def test_done_follows_the_task_through_verification(local: SimpleNamespace, monkeypatch, capsys) -> None:
    add_task(local, "t-x")
    calls = []

    async def state_update(task_id, *, to, reason, commit):
        calls.append((task_id, to, reason, commit))
        task = local.service.get(task_id)
        task.state = TaskState.VERIFYING
        local.service._save(task)

        async def later() -> None:
            await asyncio.sleep(0.3)
            task.state, task.merged_commit = TaskState.SUCCEEDED, "abc1234def"
            local.service._save(task)

        local.service._spawn(later())
        return task

    monkeypatch.setattr(local.service, "state_update", state_update)
    assert await _cli("t-x", "--commit") == waiting.EXIT_SUCCEEDED
    captured = capsys.readouterr()
    assert calls == [("t-x", "done", None, True)]
    assert "verifying its committed work" in captured.err and "abc1234" in captured.out


async def test_refusals_change_nothing_and_exit_2(local: SimpleNamespace, capsys) -> None:
    add_task(local, "t-x")  # running, but no worker of this server's to take over
    add_task(local, "t-done", TaskState.SUCCEEDED)
    assert await _cli("t-x") == waiting.EXIT_USAGE
    assert capsys.readouterr().out.startswith("Nothing changed. Task t-x is running, so there's no stuck worker")
    assert await _cli("t-done", "--to", "cancelled") == waiting.EXIT_USAGE
    assert "has already ended (succeeded)" in capsys.readouterr().out
    assert local.store.get("t-x").state is TaskState.RUNNING and local.store.get("t-done").state is TaskState.SUCCEEDED
    assert await _cli("t-nope") == waiting.EXIT_UNKNOWN_TASK


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (["--to", "failed"], "needs --reason"),
        (["--reason", "x"], "--reason goes with --to failed"),
        (["--to", "cancelled", "--commit"], "--commit only makes sense"),
    ],
)
def test_bad_combinations_are_usage_errors(monkeypatch, capsys, argv, says) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    assert cli.main(["state-update", "t-1", *argv]) == waiting.EXIT_USAGE
    assert says in capsys.readouterr().err


def test_refused_inside_a_worker(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BRIDGE_TASK_TOKEN", "tok-w")
    assert cli.main(["state-update", "t-1"]) == waiting.EXIT_USAGE
    assert "workers can't use it" in capsys.readouterr().err


def test_without_a_server(bridge_home, monkeypatch, capsys) -> None:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    monkeypatch.setattr(cli, "_local_api", lambda: ("http://127.0.0.1:9", TOKEN))
    assert cli.main(["state-update", "t-1"]) == waiting.EXIT_UNREACHABLE
    assert "bridge doctor" in capsys.readouterr().out
