"""Cursor Agent CLI adapter (`agent -p ... --output-format stream-json`). Implements base.Adapter."""

from __future__ import annotations

import json
import re
from typing import Any

from bridge.adapters.base import LaunchSpec
from bridge.models import ErrorInfo, ErrorKind, Harness, WorkerEvent

_AUTH_RE = re.compile(r"authentication required|agent login|not logged in", re.IGNORECASE)
_QUOTA_RE = re.compile(
    r"usage limit|rate[ _-]?limit|limit reached|5-hour|weekly limit|quota|\b429\b", re.IGNORECASE
)
# Keys of a tool_call object that are metadata, not the tool itself.
_TOOL_META_KEYS = frozenset({"hookAdditionalContexts", "toolCallId", "startedAtMs", "completedAtMs"})


class CursorAdapter:
    harness = Harness.CURSOR

    def __init__(self, binary: str = "agent") -> None:
        self.binary = binary

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        # Never --force/--yolo: they can't be combined with --auto-review.
        argv = [
            self.binary,
            "-p",
            launch.prompt,
            "--output-format",
            "stream-json",
            "--auto-review",
            "--trust",
            "--approve-mcps",
            "--workspace",
            str(launch.worktree),
        ]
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
        subtype = obj.get("subtype")
        if kind == "system" and subtype == "init":
            return [
                WorkerEvent(
                    "init",
                    {
                        "session_id": obj.get("session_id") or obj.get("chatId"),
                        "permission_mode": obj.get("permissionMode"),
                        "model": obj.get("model"),
                        "mcp_servers": [],  # Cursor's init does not list MCP servers
                    },
                )
            ]
        if kind == "assistant":
            message = obj.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            items = content if isinstance(content, list) else []
            return [
                WorkerEvent("text", {"text": c["text"]})
                for c in items
                if isinstance(c, dict) and c.get("type") == "text" and c.get("text")
            ]
        if kind == "tool_call" and subtype in ("started", "completed"):
            tool_call = obj.get("tool_call")
            if not isinstance(tool_call, dict):
                return []
            name, body = _tool(tool_call)
            call_id = str(obj.get("call_id") or tool_call.get("toolCallId") or "")
            if subtype == "started":
                args = body.get("args")
                return [
                    WorkerEvent(
                        "tool_started",
                        {"id": call_id, "name": name, "args": args if isinstance(args, dict) else {}},
                    )
                ]
            return [WorkerEvent("tool_completed", {"id": call_id, "name": name, "ok": _tool_ok(body)})]
        if kind == "result":
            text = obj.get("result")
            return [
                WorkerEvent(
                    "result",
                    {
                        "text": text if isinstance(text, str) else "",
                        "is_error": bool(obj.get("is_error", False)),
                        "session_id": obj.get("session_id") or obj.get("chatId"),
                        "subtype": subtype,
                    },
                )
            ]
        return []

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        # Cursor's init always reports permissionMode "default"; auto-review isn't visible in the stream.
        return None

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
                message="Cursor CLI is not logged in.",
                user_action="Run `agent login` in a terminal, then resubmit the task.",
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        if _QUOTA_RE.search(stderr_tail):
            return ErrorInfo(
                kind=ErrorKind.QUOTA,
                source="adapter",
                harness=self.harness,
                message="Cursor hit a usage limit.",
                user_action="Wait for your Cursor usage limit to reset (or raise it), then resubmit the task.",
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        if returncode < 0:
            message = f"Cursor CLI was killed by signal {-returncode}."
        elif returncode != 0:
            message = f"Cursor CLI exited with code {returncode}."
        elif saw_result:
            message = "Cursor CLI exited with code 0 but reported an error result."
        else:
            message = "Cursor CLI exited without a result event."
        return ErrorInfo(
            kind=ErrorKind.CRASHED, source="adapter", harness=self.harness, message=message, detail=stderr_tail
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


def _tool(tool_call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The tool is the one non-metadata key, e.g. {"shellToolCall": {"args": ..., "result": ...}}."""
    for key, value in tool_call.items():
        if key not in _TOOL_META_KEYS and isinstance(value, dict):
            return key, value
    return "", {}


def _tool_ok(body: dict[str, Any]) -> bool:
    """True for a `success` result that isn't an MCP error or a failing shell command.

    A call the allowlist rejects completes with `rejected`; one auto-review rejects never completes.
    """
    result = body.get("result")
    success = result.get("success") if isinstance(result, dict) else None
    if not isinstance(success, dict):
        return False
    if success.get("isError"):
        return False
    exit_code = success.get("exitCode")
    return exit_code in (None, 0)
