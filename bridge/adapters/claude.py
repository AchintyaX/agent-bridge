"""Claude Code adapter (`claude -p ... --output-format stream-json`). Implements base.Adapter."""

from __future__ import annotations

import json
import re
from typing import Any

from bridge.adapters.base import LaunchSpec
from bridge.models import ErrorInfo, ErrorKind, Harness, WorkerEvent

_AUTH_RE = re.compile(
    r"not logged in|/login|invalid api key|oauth token|authentication[_ ]failed", re.IGNORECASE
)
_QUOTA_RE = re.compile(
    r"usage limit|rate[ _-]?limit|limit reached|5-hour|weekly limit|quota|\b429\b"
    r"|credit balance is too low",
    re.IGNORECASE,
)
# Tool ids are globally unique, so one map is safe even if the adapter is shared across tasks.
_MAX_PENDING_TOOLS = 4096


class ClaudeAdapter:
    harness = Harness.CLAUDE

    def __init__(self, binary: str = "claude") -> None:
        self.binary = binary
        self._tool_names: dict[str, str] = {}  # tool_use id -> tool name, until its result arrives

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        # The prompt goes straight after -p: --add-dir is variadic and would swallow a trailing prompt.
        argv = [
            self.binary,
            "-p",
            launch.prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            "--add-dir",
            str(launch.docs_path),
        ]
        if launch.settings_path is not None:
            argv += ["--settings", str(launch.settings_path)]
        if launch.model:
            argv += ["--model", launch.model]
        if launch.resume_session:
            argv += ["--resume", launch.resume_session]
        return argv

    def parse_line(self, line: str) -> list[WorkerEvent]:
        obj = _load(line)
        if obj is None:
            return []
        try:
            events = self._parse(obj)
        except (AttributeError, TypeError, KeyError, ValueError):
            events = []
        return events or [WorkerEvent("other", obj)]

    def _parse(self, obj: dict[str, Any]) -> list[WorkerEvent]:
        kind = obj.get("type")
        if kind == "system" and obj.get("subtype") == "init":
            servers = [
                {"name": s.get("name"), "status": s.get("status")}
                for s in obj.get("mcp_servers") or []
                if isinstance(s, dict)
            ]
            return [
                WorkerEvent(
                    "init",
                    {
                        "session_id": obj.get("session_id"),
                        "permission_mode": obj.get("permissionMode"),
                        "model": obj.get("model"),
                        "mcp_servers": servers,
                    },
                )
            ]
        if kind == "assistant":
            events: list[WorkerEvent] = []
            for item in _content(obj):
                if item.get("type") == "text" and item.get("text"):
                    events.append(WorkerEvent("text", {"text": item["text"]}))
                elif item.get("type") == "tool_use":
                    tool_id = str(item.get("id", ""))
                    name = str(item.get("name", ""))
                    self._remember(tool_id, name)
                    args = item.get("input")
                    events.append(
                        WorkerEvent(
                            "tool_started",
                            {"id": tool_id, "name": name, "args": args if isinstance(args, dict) else {}},
                        )
                    )
            return events
        if kind == "user":
            events = []
            for item in _content(obj):
                if item.get("type") == "tool_result":
                    tool_id = str(item.get("tool_use_id", ""))
                    name = self._tool_names.pop(tool_id, "")
                    ok = not bool(item.get("is_error", False))
                    events.append(WorkerEvent("tool_completed", {"id": tool_id, "name": name, "ok": ok}))
            return events
        if kind == "result":
            text = obj.get("result")
            if not isinstance(text, str) or not text:
                errors = obj.get("errors")
                text = "\n".join(map(str, errors)) if isinstance(errors, list) else ""
            return [
                WorkerEvent(
                    "result",
                    {
                        "text": text,
                        "is_error": bool(obj.get("is_error", False)),
                        "session_id": obj.get("session_id"),
                        "subtype": obj.get("subtype"),
                    },
                )
            ]
        return []

    def _remember(self, tool_id: str, name: str) -> None:
        if len(self._tool_names) >= _MAX_PENDING_TOOLS:
            self._tool_names.pop(next(iter(self._tool_names)))
        self._tool_names[tool_id] = name

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        if event.kind != "init":
            return None
        mode = event.data.get("permission_mode")
        if mode == "auto":
            return None
        return ErrorInfo(
            kind=ErrorKind.PERMISSION_MODE_UNAVAILABLE,
            source="adapter",
            harness=self.harness,
            message=f"Claude Code started in {mode!r} permission mode instead of auto mode.",
            user_action=(
                "Make auto mode available to Claude Code: check that your admin has not disabled it "
                "(permissions.disableAutoMode in managed settings) and that the task's model supports "
                "auto mode (or leave `model` unset), then resubmit the task."
            ),
            detail=f"init.permissionMode = {mode!r}",
            retryable_after_user_action=True,
        )

    def classify_exit(
        self, returncode: int, saw_result: bool, stderr_tail: str, *, result_is_error: bool = False
    ) -> ErrorInfo | None:
        if returncode == 0 and saw_result and not result_is_error:
            return None
        if _AUTH_RE.search(stderr_tail):
            return ErrorInfo(
                kind=ErrorKind.HARNESS_AUTH,
                source="adapter",
                harness=self.harness,
                message="Claude Code is not logged in.",
                user_action="Run `claude` in a terminal and use /login, then resubmit the task.",
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        if _QUOTA_RE.search(stderr_tail):
            return ErrorInfo(
                kind=ErrorKind.QUOTA,
                source="adapter",
                harness=self.harness,
                message="Claude Code hit a usage limit.",
                user_action="Wait for your Claude usage limit to reset (or raise it), then resubmit the task.",
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        return ErrorInfo(
            kind=ErrorKind.CRASHED,
            source="adapter",
            harness=self.harness,
            message=_crash_message("Claude Code", returncode, saw_result=saw_result),
            detail=stderr_tail,
        )


def _load(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _content(obj: dict[str, Any]) -> list[dict[str, Any]]:
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def _crash_message(cli: str, returncode: int, *, saw_result: bool = False) -> str:
    if returncode < 0:
        return f"{cli} was killed by signal {-returncode}."
    if returncode != 0:
        return f"{cli} exited with code {returncode}."
    if saw_result:
        return f"{cli} exited with code 0 but reported an error result."
    return f"{cli} exited without a result event."
