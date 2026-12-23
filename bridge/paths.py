"""Filesystem locations Bridge uses. Everything lives under one home folder.

Set ``BRIDGE_HOME`` to move it (tests do this). Default: ``~/.bridge``.
"""

from __future__ import annotations

import os
from pathlib import Path


def bridge_home() -> Path:
    return Path(os.environ.get("BRIDGE_HOME", Path.home() / ".bridge")).expanduser()


def config_file() -> Path:
    return bridge_home() / "config.toml"


def token_file() -> Path:
    return bridge_home() / "token"


def db_file() -> Path:
    return bridge_home() / "bridge.db"


def secret_files() -> list[Path]:
    """Files no worker may read: the bearer token, and the task database (with SQLite's side
    files), which holds every task's worker token. The worker sandbox denies them."""
    db = db_file()
    return [token_file(), db, *(db.with_name(db.name + s) for s in ("-wal", "-shm", "-journal"))]


def tasks_dir() -> Path:
    return bridge_home() / "tasks"


def worktrees_dir() -> Path:
    return bridge_home() / "worktrees"


def task_dir(task_id: str) -> Path:
    """Default docs folder for a task (worker-writable)."""
    return tasks_dir() / task_id


def run_dir() -> Path:
    return bridge_home() / "run"


def task_runtime_dir(task_id: str) -> Path:
    """Per-task files Bridge generates: sandbox profile, Claude settings, Cursor config dir, logs.

    Kept OUTSIDE the docs folder on purpose: the worker can write its docs folder, and it must
    not be able to edit its own sandbox profile or settings.
    """
    return run_dir() / task_id


def task_log_file(task_id: str) -> Path:
    """Raw worker stream output (debugging only)."""
    return task_runtime_dir(task_id) / "worker.jsonl"
