"""bridge.views: the status / report / full task views, the cursor and list rows."""

from __future__ import annotations

import json

import pytest

from bridge import views
from bridge.models import DocsEntry, ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState

LONG = "x" * 5000


def _task(**kw) -> Task:
    spec = TaskSpec(
        harness=Harness.CURSOR,
        description="Build the thing. " + "Lots of context. " * 200,
        success_criteria=["tests pass"] * 5,
        verification=["pytest -q", "ruff check ."],
        repo_path="/repo",
        target_branch="main",
    )
    base = dict(id="t-1", spec=spec, state=TaskState.RUNNING, worker_token="tok-w", created_at=1000.0,
                updated_at=1000.0, branch="bridge/t-1", worktree_path="/wt", docs_path="/docs")  # fmt: skip
    return Task(**{**base, **kw})


COUNTS = {"DECISIONS.md": 1, "CHANGELOG.md": 2}


def test_status_is_compact_and_has_no_spec():
    t = _task()
    d = views.task_view(t, "status", counts=COUNTS, now=1000.0 + 754)
    assert d == {
        "task_id": "t-1", "state": "running", "harness": "cursor", "elapsed": "12m",
        "target_branch": "main", "cursor": views.make_cursor(t, COUNTS), "next": d["next"],
    }  # fmt: skip
    assert f"since={views.make_cursor(t, COUNTS)!r}" in d["next"]
    full_size = len(json.dumps(views.task_view(t, "full")))
    assert len(json.dumps(d)) < 400 < full_size


def test_status_of_a_failed_task_shows_only_failing_checks():
    report = [
        {"command": "pytest -q", "exit_code": 0, "output": LONG, "duration_s": 3, "timed_out": False},
        {"command": "ruff check .", "exit_code": 1, "output": "E501\n" + LONG, "duration_s": 1, "timed_out": False},
        {"command": "slow", "exit_code": None, "output": "", "duration_s": 600, "timed_out": True},
    ]
    err = ErrorInfo(kind=ErrorKind.VERIFICATION_FAILED, message="2 of 3 checks failed", detail="d" * 2000)
    t = _task(state=TaskState.FAILED, verification_report=report, error=err, updated_at=1300.0)
    d = views.task_view(t, "status")
    assert d["verification"]["passed"] == 1 and d["verification"]["total"] == 3
    failed = d["verification"]["failed"]
    assert [f["command"] for f in failed] == ["ruff check .", "slow"]
    assert len(failed[0]["output_tail"]) == views.OUTPUT_TAIL + 1 and failed[0]["output_tail"].startswith("…")
    assert failed[1]["timed_out"] is True
    assert "verification_report" not in d and "spec" not in d
    assert len(d["error"]["detail"]) == views.DETAIL_TAIL + 1
    assert d["branch"] == "bridge/t-1"  # the work is kept there
    assert d["elapsed"] == "5m00s"  # a finished task's run time doesn't keep growing
    assert "next" not in d and "cursor" not in d  # no counts given: no cursor


def test_status_of_a_passed_task_is_a_count():
    report = [{"command": "pytest", "exit_code": 0, "output": LONG, "duration_s": 1, "timed_out": False}]
    t = _task(state=TaskState.SUCCEEDED, verification_report=report, merged_commit="abc123")
    d = views.task_view(t, "status")
    assert d["verification"] == {"passed": 1, "total": 1}
    assert d["merged_commit"] == "abc123" and "branch" not in d


def test_report_has_paths_and_full_verification_but_no_spec():
    report = [{"command": "pytest", "exit_code": 0, "output": "ok", "duration_s": 1, "timed_out": False}]
    err = ErrorInfo(kind=ErrorKind.CRASHED, message="m", detail=LONG)
    t = _task(state=TaskState.FAILED, verification_report=report, error=err)
    d = views.task_view(t, "report")
    for key in ("repo_path", "branch", "worktree_path", "docs_path", "description", "resumes"):
        assert key in d
    assert d["verification_report"] == report and "verification" not in d
    assert d["error"]["detail"] == LONG  # the report keeps the whole detail
    assert "spec" not in d and "success_criteria" not in d


def test_full_is_the_whole_task_with_entries():
    entry = DocsEntry("CHANGELOG.md", "2026-01-01T00:00:00Z", "started", "body text")
    d = views.task_view(_task(), "full", entries=[entry], counts=COUNTS)
    assert d["spec"]["description"].startswith("Build the thing.")
    assert d["new_docs_entries"] == [entry.to_dict()]
    assert d["cursor"].startswith("v2:t-1:running:1:2:0:") and len(d["cursor"].rsplit(":", 1)[1]) == 8
    assert d["task_id"] == d["id"] == "t-1"  # same key as the other views
    assert "worker_token" not in d


def test_entries_are_titles_in_status():
    entries = [
        DocsEntry("DECISIONS.md", "2026-01-01T00:00:00Z", "Use sqlite", "long body " * 100),
        DocsEntry("CHANGELOG.md", "2026-01-01T00:01:00Z", "BLOCKED — needs a login", "body"),
    ]
    d = views.task_view(_task(), "status", entries=entries)
    assert d["new_entries"] == [
        "DECISIONS 2026-01-01T00:00:00Z — Use sqlite",
        "CHANGELOG 2026-01-01T00:01:00Z — BLOCKED — needs a login",
    ]


def test_bad_view():
    with pytest.raises(ValueError):
        views.task_view(_task(), "everything")  # type: ignore[arg-type]


def test_cursor_round_trip_and_junk():
    t = _task(warnings=["a", "b"])
    cursor = views.make_cursor(t, COUNTS)
    assert views.parse_cursor(cursor) == ("t-1", "running", COUNTS, 2, views.fingerprint(t))
    assert views.parse_cursor("v1:running:1:2:0") == (None, "running", COUNTS, 0, None)  # from before task ids
    for junk in ("", "abc", "v1:running:1:2", "v2:running:1:2:0", "v1:dancing:1:2:0", "v1:running:a:2:0",
                 "v1:running:-1:2:0", "v2::running:1:2:0:abcd1234", "v2:t-1:running:1:2:0", "v2:t-1:running:1:2:0:",
                 "v3:t-1:running:1:2:0:abcd1234"):  # fmt: skip
        with pytest.raises(ValueError):
            views.parse_cursor(junk)


def test_unchanged_line_is_short():
    line = views.unchanged_line(_task(), "v2:t-1:running:1:2:0", now=1065.0)
    assert line.startswith("No change: task t-1 is still running (1m05s).")
    assert "since='v2:t-1:running:1:2:0'" in line and len(line) < 200


@pytest.mark.parametrize(("seconds", "text"), [(5, "5s"), (65, "1m05s"), (754, "12m"), (3600 * 2 + 60 * 7, "2h07m")])
def test_duration(seconds, text):
    assert views.duration(seconds) == text


def test_list_row():
    err = ErrorInfo(kind=ErrorKind.MERGE_CONFLICT, message="target moved", detail=LONG)
    row = views.list_row(_task(state=TaskState.NEEDS_USER, error=err, updated_at=1060.0))
    assert row == {
        "id": "t-1", "state": "needs_user", "harness": "cursor", "elapsed": "1m00s",
        "description": row["description"], "error": "merge_conflict: target moved",
    }  # fmt: skip
    assert len(row["description"]) == 100 and row["description"].endswith("…")
