"""What the MCP tools return about a task, at three levels of detail.

- status (wait_task's default): what a waiting agent needs: state, how long, error, warnings, a
  verification summary with only the failing checks, the titles of new docs entries, a cursor.
  No task spec: the caller wrote it.
- report (get_task's default): status plus where things are (repo, branch, worktree, docs), the
  full error and the full verification report. Still no spec.
- full: everything, including the spec (Task.to_dict()).

The cursor lets a caller ask "what changed since my last call?" without the server keeping
state per caller: it encodes the task state, the docs entries seen per file and the number of
warnings. Pass it back as `since`; an unchanged task then gets a one-line answer.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Literal

from bridge.docswatch import DOCS_FILES
from bridge.models import DocsEntry, Task, TaskState

View = Literal["status", "report", "full"]
VIEWS: tuple[View, ...] = ("status", "report", "full")
OUTPUT_TAIL = 1500  # characters of a failing check's output in the status view
DETAIL_TAIL = 600  # characters of an error's detail (stderr tail) in the status view
# v2:<task id>:<state>:<DECISIONS>:<CHANGELOG>:<warnings>:<fingerprint>; v1 had no task id or fingerprint
_CURSOR_PREFIX = "v2"


# ---------------------------------------------------------------- cursor


def fingerprint(task: Task) -> str:
    """8 hex chars that change when anything the status view shows changes without a state
    change: the error, the verification report, the merged commit, the branch."""
    shown = [task.error.to_dict() if task.error else None, task.verification_report, task.merged_commit, task.branch]
    return hashlib.sha256(json.dumps(shown, sort_keys=True, default=str).encode()).hexdigest()[:8]


def make_cursor(task: Task, counts: dict[str, int]) -> str:
    parts = [_CURSOR_PREFIX, task.id, str(task.state), *(str(counts.get(name, 0)) for name in DOCS_FILES)]
    return ":".join([*parts, str(len(task.warnings)), fingerprint(task)])


def parse_cursor(cursor: str) -> tuple[str | None, str, dict[str, int], int, str | None]:
    """(task id, state, docs entries seen per file, warnings seen, fingerprint); the task id and
    fingerprint are None for a v1 cursor. ValueError if it isn't one of ours."""
    parts = cursor.strip().split(":")
    task_id: str | None = None
    fp: str | None = None
    if parts and parts[0] == _CURSOR_PREFIX and len(parts) == 5 + len(DOCS_FILES) and parts[1] and parts[-1]:
        task_id = parts.pop(1)
        fp = parts.pop()
    elif not (parts and parts[0] == "v1" and len(parts) == 3 + len(DOCS_FILES)):
        raise ValueError("since must be the `cursor` value from a previous Bridge reply")
    state = parts[1]
    TaskState(state)  # ValueError if unknown
    counts = {name: int(n) for name, n in zip(DOCS_FILES, parts[2 : 2 + len(DOCS_FILES)], strict=True)}
    warnings = int(parts[-1])
    if warnings < 0 or any(n < 0 for n in counts.values()):
        raise ValueError("since must be the `cursor` value from a previous Bridge reply")
    return task_id, state, counts, warnings, fp


# ---------------------------------------------------------------- pieces


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "…" + text[-limit:]


def duration(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s" if m < 10 else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _elapsed(task: Task, now: float | None = None) -> str:
    end = task.updated_at if task.state.terminal else (now if now is not None else time.time())
    return duration(end - task.created_at)


def entry_line(entry: DocsEntry) -> str:
    return f"{entry.file.removesuffix('.md')} {entry.timestamp} — {entry.title}"


def verification_summary(report: list[dict[str, Any]]) -> dict[str, Any] | None:
    """{"passed": n, "total": m} plus, only when some failed, the failing checks with the tail of
    their output. None before Bridge has verified anything."""
    if not report:
        return None
    failed = [r for r in report if r.get("exit_code") != 0 or r.get("timed_out")]
    out: dict[str, Any] = {"passed": len(report) - len(failed), "total": len(report)}
    if failed:
        out["failed"] = [
            {
                "command": r.get("command"),
                "exit_code": r.get("exit_code"),
                **({"timed_out": True} if r.get("timed_out") else {}),
                "output_tail": _tail(str(r.get("output") or ""), OUTPUT_TAIL),
            }
            for r in failed
        ]
    return out


def _error(task: Task, *, full: bool) -> dict[str, Any] | None:
    if task.error is None:
        return None
    d = task.error.to_dict()
    detail = d.get("detail")
    if not full and detail:
        d["detail"] = _tail(str(detail), DETAIL_TAIL)
    return {k: v for k, v in d.items() if v not in (None, "")}


def _next_hint(task: Task, cursor: str) -> str | None:
    if task.state.terminal:
        return None
    return (
        f"Task is {task.state}. Call wait_task(task_id={task.id!r}, since={cursor!r}) to keep "
        "waiting: each call returns when the task finishes, or after at most 50 seconds."
    )


# ---------------------------------------------------------------- views


def task_view(
    task: Task,
    view: View = "status",
    *,
    entries: list[DocsEntry] | None = None,
    counts: dict[str, int] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The task at the given level of detail. `entries`: new docs entries to include (titles in
    status and report, whole entries in full). `counts`: docs entries seen per file, for the
    cursor (omit to leave the cursor out)."""
    if view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    cursor = make_cursor(task, counts) if counts is not None else None

    if view == "full":
        d = {"task_id": task.id, **task.to_dict()}  # `task_id` as in the other views (and `id` as stored)
        if entries is not None:
            d["new_docs_entries"] = [e.to_dict() for e in entries]
    else:
        d = {
            "task_id": task.id,
            "state": str(task.state),
            "harness": str(task.spec.harness),
            "elapsed": _elapsed(task, now),
            "target_branch": task.spec.target_branch,
        }
        if view == "report":
            d.update(
                description=task.spec.description,
                repo_path=task.spec.repo_path,
                branch=task.branch,
                worktree_path=task.worktree_path,
                docs_path=task.docs_path,
                base_commit=task.base_commit,
                model=task.spec.model,
                resumes=task.resumes,
                created_at=task.created_at,
                updated_at=task.updated_at,
            )
        elif task.state in (TaskState.FAILED, TaskState.NEEDS_USER, TaskState.CANCELLED) and task.branch:
            d["branch"] = task.branch  # the work is kept there
        if (err := _error(task, full=view == "report")) is not None:
            d["error"] = err
        if task.warnings:
            d["warnings"] = task.warnings
        if view == "report" and task.verification_report:
            d["verification_report"] = task.verification_report
        elif (summary := verification_summary(task.verification_report)) is not None:
            d["verification"] = summary
        if task.merged_commit:
            d["merged_commit"] = task.merged_commit
        if entries:
            d["new_entries"] = [entry_line(e) for e in entries]
        d = {k: v for k, v in d.items() if v is not None}

    if cursor is not None:
        d["cursor"] = cursor
        if (hint := _next_hint(task, cursor)) is not None:
            d["next"] = hint
    return d


def unchanged_line(task: Task, cursor: str, now: float | None = None) -> str:
    """The whole reply when nothing changed since the caller's cursor."""
    return (
        f"No change: task {task.id} is still {task.state} ({_elapsed(task, now)}). "
        f"Call wait_task(task_id={task.id!r}, since={cursor!r}) to keep waiting."
    )


def list_row(task: Task, now: float | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": task.id,
        "state": str(task.state),
        "harness": str(task.spec.harness),
        "elapsed": _elapsed(task, now),
        "description": _tail_start(task.spec.description, 100),
    }
    if task.error is not None:
        row["error"] = f"{task.error.kind}: {task.error.message}"
    return row


def _tail_start(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"
