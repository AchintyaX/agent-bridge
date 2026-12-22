"""SQLite persistence for tasks (~/.bridge/bridge.db). Thread-safe; one connection per call is fine."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from bridge.models import ErrorInfo, Harness, Task, TaskSpec, TaskState

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    worker_token TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_worker_token ON tasks (worker_token);
CREATE INDEX IF NOT EXISTS tasks_created_at ON tasks (created_at);
"""


def new_task_id() -> str:
    """Short, unique, path-safe id, e.g. "t-3f9a1c2e"."""
    return "t-" + secrets.token_hex(4)


def new_worker_token() -> str:
    """Random per-task secret (secrets.token_urlsafe)."""
    return secrets.token_urlsafe(32)


def _task_to_json(task: Task) -> str:
    """Full private serialization (unlike Task.to_dict, includes worker_token, pid, base_ref)."""
    d: dict[str, Any] = {
        "id": task.id,
        "spec": task.spec.to_dict(),
        "state": str(task.state),
        "worker_token": task.worker_token,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "docs_path": task.docs_path,
        "worktree_path": task.worktree_path,
        "branch": task.branch,
        "base_ref": task.base_ref,
        "base_commit": task.base_commit,
        "session_id": task.session_id,
        "pid": task.pid,
        "resumes": task.resumes,
        "error": task.error.to_dict() if task.error else None,
        "verification_report": task.verification_report,
        "warnings": task.warnings,
        "merged_commit": task.merged_commit,
    }
    return json.dumps(d)


def _task_from_json(raw: str) -> Task:
    d = json.loads(raw)
    # Build TaskSpec directly (TaskSpec.from_dict is lenient and would normalize values).
    spec_d = dict(d["spec"])
    spec_d["harness"] = Harness(spec_d["harness"])
    d["spec"] = TaskSpec(**spec_d)
    d["state"] = TaskState(d["state"])
    d["error"] = ErrorInfo.from_dict(d["error"]) if d.get("error") else None
    return Task(**d)


class TaskStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """A fresh connection per call; commits on success, rolls back on error, always closes."""
        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            with conn:
                yield conn

    def create(self, task: Task) -> None:
        try:
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO tasks (id, state, worker_token, created_at, updated_at, data)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (task.id, str(task.state), task.worker_token, task.created_at,
                     task.updated_at, _task_to_json(task)),
                )
        except sqlite3.IntegrityError as e:
            raise ValueError(f"task {task.id} already exists") from e

    def get(self, task_id: str) -> Task | None:
        with self._conn() as conn:
            row = conn.execute("SELECT data FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_from_json(row[0]) if row else None

    def update(self, task: Task) -> None:
        """Persist all fields; bumps updated_at."""
        task.updated_at = max(time.time(), task.updated_at + 1e-6)
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE tasks SET state = ?, worker_token = ?, created_at = ?, updated_at = ?,"
                " data = ? WHERE id = ?",
                (str(task.state), task.worker_token, task.created_at, task.updated_at,
                 _task_to_json(task), task.id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"no task {task.id}")

    def list(
        self, state: TaskState | None = None, *, terminal: bool | None = None, limit: int | None = None
    ) -> list[Task]:
        """Newest first. terminal=True/False keeps only finished / unfinished tasks; limit caps the count."""
        sql = "SELECT data FROM tasks"
        where: list[str] = []
        args: list[Any] = []
        if state is not None:
            where.append("state = ?")
            args.append(str(state))
        if terminal is not None:
            wanted = [str(s) for s in TaskState if s.terminal is terminal]
            where.append(f"state IN ({', '.join('?' * len(wanted))})")
            args.extend(wanted)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [_task_from_json(r[0]) for r in rows]

    def find_by_worker_token(self, token: str) -> Task | None:
        if not token:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT data FROM tasks WHERE worker_token = ?", (token,)
            ).fetchone()
        return _task_from_json(row[0]) if row else None
