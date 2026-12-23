"""`bridge status`: what's running, what just finished, and which running task looks stuck.

Read-only and local: it reads the task store, each task's docs files and the timestamp of its
worker log, so it works even when the server is down (when you most need to know what was
running). It never changes a task.

A running task looks stuck when neither the worker's output log nor its docs files have changed
for STUCK_S, or when its CHANGELOG ends in a BLOCKED entry that hasn't stopped it.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bridge import paths
from bridge.docswatch import DOCS_FILES, DocsWatcher
from bridge.models import Task, TaskState

STUCK_S = 600.0
DEFAULT_SINCE_S = 600.0
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> float:
    """'90s', '10m', '2h', '1d' or plain seconds -> seconds. ValueError otherwise."""
    t = text.strip().lower()
    unit = _UNITS.get(t[-1:]) if t else None
    number = t[:-1] if unit else t
    value = float(number) * (unit or 1)  # ValueError for junk
    if not value >= 0 or value == float("inf"):
        raise ValueError(f"not a duration: {text!r}")
    return value


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit}"
    return f"{s}s"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _short(text: str, width: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= width else line[: width - 1] + "…"


@dataclass
class Row:
    task: Task
    last_activity: float  # newest of: worker output, docs change, state change
    last_entry: str | None  # "CHANGELOG — Tests written"
    hint: str | None  # set when a running task looks stuck

    def result(self) -> str:
        t = self.task
        if t.state == TaskState.SUCCEEDED:
            if not t.merged_commit:
                return "succeeded; the worker made no commits, so nothing was merged"
            return f"merged {t.merged_commit[:10]} into {t.spec.target_branch}"
        if t.error is not None:
            return f"{t.error.kind}: {t.error.message}"
        return str(t.state)

    def to_dict(self, now: float) -> dict[str, Any]:
        t = self.task
        d: dict[str, Any] = {
            "task_id": t.id,
            "state": str(t.state),
            "harness": str(t.spec.harness),
            "description": _short(t.spec.description, 100),
            "created_at": _iso(t.created_at),
            "age": ago(now - t.created_at),
        }
        if t.state.terminal:
            d["finished_at"] = _iso(t.updated_at)
            d["result"] = self.result()
            if t.state == TaskState.NEEDS_USER and t.error and t.error.user_action:
                d["user_action"] = t.error.user_action
        else:
            d["last_activity"] = f"{ago(now - self.last_activity)} ago"
            d["last_entry"] = self.last_entry
            if self.hint:
                d["stuck"] = self.hint
        return d


def _row(task: Task, now: float) -> Row:
    stamps = [task.updated_at]
    log = _mtime(paths.task_log_file(task.id))
    if log is not None:
        stamps.append(log)
    last_entry = None
    blocked = False
    if task.docs_path:
        docs = Path(task.docs_path)
        stamps += [m for m in (_mtime(docs / name) for name in DOCS_FILES) if m is not None]
        entries = DocsWatcher(docs).all_entries()
        if entries:
            e = entries[-1]
            last_entry = f"{e.file.removesuffix('.md')} — {e.title}"
        changelog = [e for e in entries if e.file == "CHANGELOG.md"]
        blocked = bool(changelog) and changelog[-1].blocked
    last = max(stamps)
    hint = None
    if task.state == TaskState.RUNNING:
        quiet = now - last
        if blocked:
            hint = (
                f"its last CHANGELOG entry is BLOCKED but the task is still running. Look at it with "
                f"`bridge open {task.id}`; end it with `bridge state-update {task.id} --to failed --reason '...'`."
            )
        elif quiet > STUCK_S:
            hint = (
                f"no worker output or progress entry for {ago(quiet)}; it may be stuck. Look at it with "
                f"`bridge open {task.id}`. If its work is done: `bridge state-update {task.id}` (verifies, then "
                "merges only if every check passes)."
            )
    return Row(task, last, last_entry, hint)


def collect(tasks: list[Task], *, now: float, since_s: float, show_all: bool) -> tuple[list[Row], list[Row]]:
    """(active rows, finished rows): every unfinished task, and the tasks that finished within
    since_s (all finished ones with show_all). Newest first, as the store lists them."""
    active = [_row(t, now) for t in tasks if not t.state.terminal]
    finished = [
        _row(t, now) for t in tasks if t.state.terminal and (show_all or now - t.updated_at <= since_s)
    ]
    return active, finished


def render(active: list[Row], finished: list[Row], *, now: float, since_s: float, show_all: bool) -> str:
    window = "ever" if show_all else f"in the last {ago(since_s)}"
    if not active and not finished:
        more = "" if show_all else " (`bridge status --all` lists every task)"
        return f"No running tasks, and none finished {window}{more}."
    out: list[str] = []
    if active:
        out.append(f"Running ({len(active)})")
        rows = [
            (r.task.id, str(r.task.spec.harness), str(r.task.state), ago(now - r.task.created_at),
             f"{ago(now - r.last_activity)} ago", _short(r.last_entry or r.task.spec.description))
            for r in active
        ]  # fmt: skip
        out += _table(("ID", "HARNESS", "STATE", "AGE", "ACTIVE", "LATEST"), rows)
        out += [f"  ! {r.task.id}: {r.hint}" for r in active if r.hint]
    else:
        out.append("No running tasks.")
    if finished:
        out.append("")
        out.append(f"Finished {window} ({len(finished)})")
        rows = [
            (r.task.id, str(r.task.spec.harness), str(r.task.state), f"{ago(now - r.task.updated_at)} ago",
             _short(r.result(), 70))
            for r in finished
        ]  # fmt: skip
        out += _table(("ID", "HARNESS", "STATE", "ENDED", "RESULT"), rows)
        out += [
            f"  → {r.task.id} needs you: {r.task.error.user_action}"
            for r in finished
            if r.task.state == TaskState.NEEDS_USER and r.task.error and r.task.error.user_action
        ]
    elif not show_all:
        out += ["", f"Nothing finished in the last {ago(since_s)}."]
    return "\n".join(out)


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header) - 1)]
    return [
        "  " + "  ".join(c.ljust(w) for c, w in zip(r[:-1], widths, strict=True)) + "  " + r[-1]
        for r in [header, *rows]
    ]


def main(*, show_all: bool, since: str | None, as_json: bool) -> int:
    from bridge.store import TaskStore

    try:
        since_s = parse_duration(since) if since is not None else DEFAULT_SINCE_S
    except ValueError:
        print(f"bridge status: --since takes a duration like 90s, 10m, 2h or 1d (got {since!r})", file=sys.stderr)
        return 2
    now = time.time()
    db = paths.db_file()
    tasks = TaskStore(db).list() if db.exists() else []
    active, finished = collect(tasks, now=now, since_s=since_s, show_all=show_all)
    if as_json:
        print(json.dumps({
            "now": _iso(now),
            "since_s": None if show_all else since_s,
            "active": [r.to_dict(now) for r in active],
            "finished": [r.to_dict(now) for r in finished],
        }, indent=2))  # fmt: skip
    else:
        print(render(active, finished, now=now, since_s=since_s, show_all=show_all))
    return 0
