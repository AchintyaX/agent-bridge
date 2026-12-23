"""Shared data types. Every other module imports from here; keep it dependency-free."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class Harness(StrEnum):
    CLAUDE = "claude-code"
    CURSOR = "cursor"
    PI = "pi"
    CODEX = "codex"


class TaskState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    VERIFYING = "verifying"
    MERGING = "merging"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_USER = "needs_user"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset(
    {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.NEEDS_USER}
)


class ErrorKind(StrEnum):
    # needs_user: a person must act first
    HARNESS_AUTH = "harness_auth"  # CLI not logged in
    QUOTA = "quota"  # plan usage limit reached
    PERMISSION_MODE_UNAVAILABLE = "permission_mode_unavailable"  # Claude not in auto mode (M5)
    WORKER_BLOCKED = "worker_blocked"  # worker wrote BLOCKED / called report_issue(blocking)
    MERGE_CONFLICT = "merge_conflict"  # rebase/merge refused after one retry (M11/M12)
    # failed: the work was tried and did not pass
    STALLED = "stalled"  # wall-clock limit hit (M7)
    CRASHED = "crashed"  # non-zero exit / no result, unknown cause (M9)
    SETUP_FAILED = "setup_failed"  # worktree / sandbox / config could not be prepared (M2/M3)
    VERIFICATION_FAILED = "verification_failed"  # Bridge's own verification failed (M10)
    MARKED_FAILED = "marked_failed"  # the user ended it as failed (`bridge state-update --to failed`)


NEEDS_USER_KINDS = frozenset(
    {
        ErrorKind.HARNESS_AUTH,
        ErrorKind.QUOTA,
        ErrorKind.PERMISSION_MODE_UNAVAILABLE,
        ErrorKind.WORKER_BLOCKED,
        ErrorKind.MERGE_CONFLICT,
    }
)


@dataclass
class ErrorInfo:
    """Structured error attached to a failed / needs_user task. Relayed to the caller verbatim."""

    kind: ErrorKind
    message: str
    source: str = "bridge"  # "preflight" | "adapter" | "worker" | "bridge"
    harness: Harness | None = None
    user_action: str | None = None
    detail: str = ""
    retryable_after_user_action: bool = False

    @property
    def needs_user(self) -> bool:
        return self.kind in NEEDS_USER_KINDS

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["kind"] = str(self.kind)
        d["harness"] = str(self.harness) if self.harness else None
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ErrorInfo:
        return cls(
            kind=ErrorKind(d["kind"]),
            message=d["message"],
            source=d.get("source", "bridge"),
            harness=Harness(d["harness"]) if d.get("harness") else None,
            user_action=d.get("user_action"),
            detail=d.get("detail", ""),
            retryable_after_user_action=d.get("retryable_after_user_action", False),
        )


@dataclass
class TaskSpec:
    """What the caller submits. See AGENTS.md "Task spec"."""

    harness: Harness
    description: str
    success_criteria: list[str]
    verification: list[str]  # shell commands, run in the worktree; all must exit 0
    repo_path: str
    base_branch: str | None = None  # None = where the user left off (snapshot)
    target_branch: str = "main"
    docs_path: str | None = None  # None = ~/.bridge/tasks/<id>/
    model: str | None = None  # None = the CLI's own default
    timeout_s: int | None = None  # None = config default (30 min)

    def validate(self) -> list[str]:
        """M1. Returns human-readable problems; empty list means valid.

        Checks only the spec itself and the filesystem; git-level checks
        (is repo_path a git repo, does base_branch exist) live in gitflow.
        """
        problems: list[str] = []
        if not isinstance(self.harness, Harness):
            problems.append(f"harness must be one of {[h.value for h in Harness]}")
        if not self.description or not self.description.strip():
            problems.append("description is empty")
        if not self.success_criteria or not any(c.strip() for c in self.success_criteria):
            problems.append("success_criteria is empty")
        if not self.verification or not any(v.strip() for v in self.verification):
            problems.append("verification is empty (give at least one command)")
        for name in ("repo_path", "docs_path"):
            value = getattr(self, name)
            if value is not None and not Path(value).is_absolute():
                problems.append(f"{name} must be an absolute path")
        if self.repo_path and Path(self.repo_path).is_absolute() and not Path(self.repo_path).is_dir():
            problems.append("repo_path does not exist")
        if not self.target_branch or not self.target_branch.strip():
            problems.append("target_branch is empty")
        if self.timeout_s is not None and self.timeout_s <= 0:
            problems.append("timeout_s must be positive")
        return problems

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["harness"] = str(self.harness)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TaskSpec:
        """Lenient parse from MCP/JSON input. Raises ValueError for an unknown harness."""

        def as_list(v: Any) -> list[str]:
            if v is None:
                return []
            if isinstance(v, str):
                return [v]
            return [str(x) for x in v]

        return cls(
            harness=Harness(d["harness"]),
            description=str(d.get("description", "")),
            success_criteria=as_list(d.get("success_criteria")),
            verification=as_list(d.get("verification")),
            repo_path=str(d.get("repo_path", "")),
            base_branch=d.get("base_branch") or None,
            target_branch=d.get("target_branch") or "main",
            docs_path=d.get("docs_path") or None,
            model=d.get("model") or None,
            timeout_s=_optional_int(d.get("timeout_s")),
        )


def _optional_int(v: Any) -> int | None:
    """None/"" -> None (use the default); anything else -> int, so 0 or a negative value reaches
    validate() and is rejected there instead of silently becoming the default."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    return int(v)


@dataclass
class Task:
    """A task plus everything Bridge tracks about it. Persisted by store.TaskStore."""

    id: str
    spec: TaskSpec
    state: TaskState = TaskState.QUEUED
    worker_token: str = ""  # per-task secret; the worker sends it as X-Bridge-Task (M6)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    docs_path: str = ""  # resolved docs folder
    worktree_path: str = ""
    branch: str = ""  # bridge/<id>
    base_ref: str = ""  # refs/bridge/base/<id>
    base_commit: str = ""  # sha the worktree started from (snapshot or branch tip)
    session_id: str | None = None  # harness session/chat id, for resume
    pid: int | None = None
    resumes: int = 0  # how many times Bridge resumed the worker (rebase retries)
    error: ErrorInfo | None = None
    verification_report: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)  # report_issue(blocking=False)
    merged_commit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Public view (MCP results, dashboards). Never includes worker_token."""
        return {
            "id": self.id,
            "spec": self.spec.to_dict(),
            "state": str(self.state),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "docs_path": self.docs_path,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "base_commit": self.base_commit,
            "session_id": self.session_id,
            "resumes": self.resumes,
            "error": self.error.to_dict() if self.error else None,
            "verification_report": self.verification_report,
            "warnings": self.warnings,
            "merged_commit": self.merged_commit,
        }


@dataclass
class WorkerEvent:
    """One parsed line of a worker's stream-json output, in Bridge's common shape.

    kind:
      "init"           data: {"session_id", "permission_mode", "model", "mcp_servers": [...]}
      "text"           data: {"text"}
      "tool_started"   data: {"id", "name", "args"}
      "tool_completed" data: {"id", "name", "ok": bool, optional "error": why it failed}
      "result"         data: {"text", "is_error": bool, "session_id"}
      "notice"         data: {"text"}  (worth showing, e.g. a provider retry; changes nothing)
      "other"          data: raw object
    """

    kind: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class DocsEntry:
    """One `## <ISO-8601> — <title>` entry from DECISIONS.md or CHANGELOG.md."""

    file: str  # "DECISIONS.md" | "CHANGELOG.md"
    timestamp: str
    title: str
    body: str

    @property
    def blocked(self) -> bool:
        return self.file == "CHANGELOG.md" and self.title.strip().upper().startswith("BLOCKED")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
