"""`bridge status` against a real task store, docs folders and worker logs in a temp BRIDGE_HOME."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from bridge import cli, paths, status
from bridge.models import ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState
from bridge.store import TaskStore


def _add(
    tid: str,
    state: TaskState,
    *,
    age_s: float = 120,
    ended_s: float | None = None,
    quiet_s: float | None = None,
    changelog: str = "",
    desc: str = "Add a flag\nwith detail",
    **kw,
) -> Task:
    """A task created age_s ago; ended_s ago its state last changed; quiet_s ago its worker last
    wrote output (None: no log yet)."""
    now = time.time()
    docs = paths.tasks_dir() / tid
    docs.mkdir(parents=True, exist_ok=True)
    ended = now - (ended_s if ended_s is not None else age_s)
    if changelog:
        (docs / "CHANGELOG.md").write_text(changelog)
        os.utime(docs / "CHANGELOG.md", (ended, ended))
    if quiet_s is not None:
        log = paths.task_log_file(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("{}\n")
        os.utime(log, (now - quiet_s, now - quiet_s))
    spec = TaskSpec(harness=Harness.CURSOR, description=desc, success_criteria=["x"], verification=["true"],
                    repo_path="/tmp/repo")  # fmt: skip
    task = Task(id=tid, spec=spec, state=state, created_at=now - age_s, updated_at=ended, docs_path=str(docs), **kw)
    TaskStore(paths.db_file()).create(task)  # create() keeps updated_at as given
    return task


def _run(capsys, *argv: str) -> str:
    assert cli.main(["status", *argv]) == 0
    return capsys.readouterr().out


def test_no_tasks_at_all(bridge_home: Path, capsys) -> None:
    out = _run(capsys)
    assert out.startswith("No running tasks, and none finished in the last 10m") and "--all" in out


def test_running_and_recently_finished(bridge_home: Path, capsys) -> None:
    _add("t-run", TaskState.RUNNING, quiet_s=30, changelog="## 2026-12-23T10:00:00Z — Tests written\n")
    _add("t-ok", TaskState.SUCCEEDED, age_s=900, ended_s=240, merged_commit="abcdef1234567890")
    err = ErrorInfo(kind=ErrorKind.VERIFICATION_FAILED, message="1 of 3 checks failed")
    _add("t-bad", TaskState.FAILED, age_s=900, ended_s=60, error=err)
    _add("t-old", TaskState.SUCCEEDED, age_s=9000, ended_s=7200, merged_commit="0123456789")
    out = _run(capsys)
    running, finished = out.split("Finished in the last 10m")
    assert "Running (1)" in running and "t-run" in running and "30s ago" in running
    assert "CHANGELOG — Tests written" in running and "!" not in running  # active, not stuck
    assert "(2)" in finished and "merged abcdef1234 into main" in finished
    assert "verification_failed: 1 of 3 checks failed" in finished
    assert "t-old" not in out
    assert "t-old" in _run(capsys, "--since", "3h") and "t-old" in _run(capsys, "--all")


def test_quiet_running_task_is_flagged(bridge_home: Path, capsys) -> None:
    _add("t-quiet", TaskState.RUNNING, age_s=3600, ended_s=1500, quiet_s=900,
         changelog="## 2026-12-23T10:00:00Z — Started\n")  # fmt: skip
    _add("t-busy", TaskState.RUNNING, age_s=3600, ended_s=3000, quiet_s=5)  # docs old, but output fresh
    _add("t-queued", TaskState.QUEUED, age_s=3600, ended_s=3600)  # only running tasks get the hint
    out = _run(capsys)
    assert "! t-quiet: no worker output or progress entry for 15m; it may be stuck" in out
    assert "bridge open t-quiet" in out and "`bridge state-update t-quiet` (verifies, then merges only if" in out
    assert "t-busy:" not in out and "t-queued:" not in out


def test_blocked_entry_on_a_running_task_is_flagged(bridge_home: Path, capsys) -> None:
    _add("t-blk", TaskState.RUNNING, quiet_s=10, changelog="## 2026-12-23T10:00:00Z — BLOCKED — need a login\n")
    out = _run(capsys)
    assert "! t-blk: its last CHANGELOG entry is BLOCKED" in out and "state-update t-blk --to failed" in out


def test_needs_user_shows_what_to_do(bridge_home: Path, capsys) -> None:
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Cursor CLI is not logged in.", user_action="agent login")
    _add("t-nu", TaskState.NEEDS_USER, ended_s=30, error=err)
    out = _run(capsys)
    assert "harness_auth: Cursor CLI is not logged in." in out and "→ t-nu needs you: agent login" in out


def test_json(bridge_home: Path, capsys) -> None:
    _add("t-quiet", TaskState.RUNNING, age_s=3600, ended_s=1500, quiet_s=900)
    err = ErrorInfo(kind=ErrorKind.HARNESS_AUTH, message="Not logged in.", user_action="agent login")
    _add("t-nu", TaskState.NEEDS_USER, ended_s=30, error=err)
    body = json.loads(_run(capsys, "--json"))
    assert body["since_s"] == 600
    (a,) = body["active"]
    assert a["task_id"] == "t-quiet" and a["last_activity"] == "15m ago" and "may be stuck" in a["stuck"]
    (f,) = body["finished"]
    assert f["state"] == "needs_user" and f["user_action"] == "agent login" and "finished_at" in f
    assert "worker_token" not in json.dumps(body)
    assert json.loads(_run(capsys, "--json", "--all"))["since_s"] is None


@pytest.mark.parametrize(("text", "seconds"), [("90s", 90), ("10m", 600), ("2h", 7200), ("1d", 86400), ("45", 45)])
def test_parse_duration(text: str, seconds: float) -> None:
    assert status.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "m", "ten", "-5m", "inf", "nan"])
def test_bad_since_is_a_usage_error(bridge_home: Path, capsys, text: str) -> None:
    assert cli.main(["status", "--since", text]) == 2
    assert "--since takes a duration" in capsys.readouterr().err
