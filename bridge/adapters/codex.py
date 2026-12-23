"""OpenAI Codex CLI adapter (`codex exec --json`). Implements base.Adapter.

`codex exec --json` prints one JSON object per line ("thread events"):

    {"type": "thread.started", "thread_id": "..."}
    {"type": "turn.started"}
    {"type": "item.started" | "item.updated" | "item.completed", "item": {"id", "type", ...}}
    {"type": "turn.completed", "usage": {...}}
    {"type": "turn.failed", "error": {"message"}}
    {"type": "error", "message"}

Item types: agent_message (text), reasoning (text), command_execution (command, aggregated_output,
exit_code, status), file_change (changes [{path, kind}], status), mcp_tool_call (server, tool,
arguments, result, error, status), web_search (query), todo_list (items), error (message).

The stream has no result event of its own: `turn.completed` / `turn.failed` end the run, so the
adapter keeps the last agent message per run (``for_run()``) and reports it as the result text.
A top-level `error` event is not fatal by itself (Codex sends one per stream retry, e.g.
"Reconnecting... 1/5"): it is shown as a notice, and kept so a later failure can be classified.

The flags and event names change between releases: check `codex exec --help` on the installed
version before you code against them.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from bridge.adapters.base import LaunchSpec
from bridge.models import ErrorInfo, ErrorKind, Harness, WorkerEvent

_AUTH_RE = re.compile(
    r"not logged in|codex login|log ?in again|401 unauthorized|\b401\b|invalid[_ ]api[_ ]key"
    r"|incorrect api key|refresh token|token (?:has )?expired|authentication",
    re.IGNORECASE,
)
_QUOTA_RE = re.compile(
    r"usage limit|rate[ _-]?limit|limit reached|quota|\b429\b|too many requests|insufficient_quota",
    re.IGNORECASE,
)
_MAX_ERRORS = 20  # stream errors kept per run, for classify_exit
_OUTPUT_TAIL = 300  # chars of a failed command's output shown as its reason


class CodexAdapter:
    harness = Harness.CODEX

    def __init__(self, binary: str = "codex") -> None:
        self.binary = binary
        self._last_message = ""
        self._thread_id: str | None = None
        self._errors: list[str] = []
        self._started: set[str] = set()  # item ids already reported as tool_started

    def for_run(self) -> CodexAdapter:
        """A fresh copy for one worker process: the result text is per run."""
        fresh = copy.copy(self)
        fresh._last_message = ""
        fresh._thread_id = None
        fresh._errors = []
        fresh._started = set()
        return fresh

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        """`codex exec` with Codex's own sandbox off: the worker already runs inside Bridge's
        sandbox-exec profile, and Seatbelt can't be applied twice (a nested sandbox-exec fails),
        so Codex's workspace-write mode would break every command. Approvals are off because
        nobody is there to answer them. CODEX_HOME (worker_env) points at Bridge's per-task folder,
        whose config.toml says the same, so a profile in the user's config can't change it.

        The prompt is the last argument, after `--`, so a prompt that starts with `-` stays text."""
        argv = [
            self.binary,
            "exec",
            "--json",
            "--sandbox",
            "danger-full-access",
            "-c",
            'approval_policy="never"',
            "--skip-git-repo-check",
            "--cd",
            str(launch.worktree),
        ]
        # No --add-dir for docs_path: with Codex's sandbox off it changes nothing; Bridge's
        # profile is what lets the worker write there.
        if launch.model:
            argv += ["--model", launch.model]
        if launch.resume_session:
            argv += ["resume", launch.resume_session]
        return [*argv, "--", launch.prompt]

    def log_line(self, line: str) -> str | None:
        """Drop `item.updated` lines (todo-list and output progress); keep everything else."""
        obj = _load(line)
        if obj is not None and obj.get("type") == "item.updated":
            return None
        return line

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
        if kind == "thread.started":
            thread_id = obj.get("thread_id")
            self._thread_id = str(thread_id) if thread_id else None
            return [
                WorkerEvent(
                    "init",
                    {"session_id": self._thread_id, "permission_mode": None, "model": None, "mcp_servers": []},
                )
            ]
        if kind in ("item.started", "item.completed"):
            item = obj.get("item")
            if not isinstance(item, dict):
                return []
            return self._item(item, completed=kind == "item.completed")
        if kind == "turn.completed":
            return [self._result(self._last_message, is_error=False, subtype="success")]
        if kind == "turn.failed":
            error = obj.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            text = str(message or "") or "\n".join(self._errors) or "the turn failed"
            return [self._result(text, is_error=True, subtype="error")]
        if kind == "error":
            message = str(obj.get("message") or "")
            if message:
                self._remember_error(message)
                return [WorkerEvent("notice", {"text": message})]
        return []

    def _item(self, item: dict[str, Any], *, completed: bool) -> list[WorkerEvent]:
        item_type = item.get("type") or item.get("item_type")
        item_id = str(item.get("id", ""))
        if item_type == "agent_message":
            text = item.get("text")
            if completed and isinstance(text, str) and text:
                self._last_message = text
                return [WorkerEvent("text", {"text": text})]
            return []
        if item_type == "error":
            message = str(item.get("message") or "")
            if completed and message:
                self._remember_error(message)
                return [WorkerEvent("notice", {"text": message})]
            return []
        tool = _tool(item_type, item)
        if tool is None:
            return []  # reasoning, todo_list, unknown types
        name, args = tool
        events: list[WorkerEvent] = []
        if item_id not in self._started:
            # file_change and web_search often arrive only as item.completed.
            self._started.add(item_id)
            events.append(WorkerEvent("tool_started", {"id": item_id, "name": name, "args": args}))
        if completed:
            self._started.discard(item_id)
            ok, why = _tool_outcome(item_type, item)
            data: dict[str, Any] = {"id": item_id, "name": name, "ok": ok}
            if why:
                data["error"] = why
            events.append(WorkerEvent("tool_completed", data))
        return events

    def _result(self, text: str, *, is_error: bool, subtype: str) -> WorkerEvent:
        return WorkerEvent(
            "result", {"text": text, "is_error": is_error, "session_id": self._thread_id, "subtype": subtype}
        )

    def _remember_error(self, message: str) -> None:
        if len(self._errors) >= _MAX_ERRORS:
            self._errors.pop(0)
        self._errors.append(message)

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        # Codex reports no permission mode in its stream; argv and the per-task config set it.
        return None

    def classify_exit(
        self, returncode: int, saw_result: bool, stderr_tail: str, *, result_is_error: bool = False
    ) -> ErrorInfo | None:
        if returncode == 0 and saw_result and not result_is_error:
            return None
        text = "\n".join([stderr_tail, *self._errors])
        if _AUTH_RE.search(text):
            return ErrorInfo(
                kind=ErrorKind.HARNESS_AUTH,
                source="adapter",
                harness=self.harness,
                message="Codex CLI is not logged in.",
                user_action="Run `codex login` in a terminal, then resubmit the task.",
                detail=text.strip(),
                retryable_after_user_action=True,
            )
        if _QUOTA_RE.search(text):
            return ErrorInfo(
                kind=ErrorKind.QUOTA,
                source="adapter",
                harness=self.harness,
                message="Codex hit a usage limit.",
                user_action="Wait for your Codex/OpenAI usage limit to reset (or raise it), then resubmit the task.",
                detail=text.strip(),
                retryable_after_user_action=True,
            )
        if returncode < 0:
            message = f"Codex CLI was killed by signal {-returncode}."
        elif returncode != 0:
            message = f"Codex CLI exited with code {returncode}."
        elif saw_result:
            message = "Codex CLI exited with code 0 but the turn failed."
        else:
            message = "Codex CLI exited without finishing its turn."
        return ErrorInfo(
            kind=ErrorKind.CRASHED, source="adapter", harness=self.harness, message=message, detail=text.strip()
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


def _tool(item_type: Any, item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(name, args) for an item that is a tool call, else None. MCP tools are named like Claude's
    (`mcp__<server>__<tool>`) so the dashboards and the deny vocabulary read the same."""
    if item_type == "command_execution":
        return "shell", {"command": str(item.get("command") or "")}
    if item_type == "file_change":
        changes = item.get("changes")
        files = [str(c.get("path")) for c in changes if isinstance(c, dict)] if isinstance(changes, list) else []
        return "apply_patch", {"path": ", ".join(files)} if files else {}
    if item_type == "mcp_tool_call":
        args = item.get("arguments")
        return f"mcp__{item.get('server') or ''}__{item.get('tool') or ''}", args if isinstance(args, dict) else {}
    if item_type == "web_search":
        return "web_search", {"query": str(item.get("query") or "")}
    return None


def _tool_outcome(item_type: Any, item: dict[str, Any]) -> tuple[bool, str]:
    """(ok, why it failed) for a completed tool item."""
    status = item.get("status")
    if item_type == "command_execution":
        exit_code = item.get("exit_code")
        if status == "completed" and exit_code in (0, None):
            return True, ""
        output = str(item.get("aggregated_output") or "").strip()
        why = f"exit code {exit_code}" if exit_code not in (None, 0) else str(status or "failed")
        return False, f"{why}: {output[-_OUTPUT_TAIL:]}" if output else why
    if item_type == "mcp_tool_call":
        error = item.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else error
            return False, str(message)
        result = item.get("result")
        if isinstance(result, dict) and result.get("is_error", result.get("isError")):
            return False, "the tool returned an error"
        return status in ("completed", None), "" if status in ("completed", None) else str(status)
    ok = status in ("completed", None)
    return ok, "" if ok else str(status)
