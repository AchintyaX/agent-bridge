"""Pi coding agent adapter (`pi --mode json ...`). Implements base.Adapter.

Pi's JSON stream (Pi 1.11, docs/json.md): a `session` header line, then session events, ending
with `agent_settled`. There is no result event, and JSON mode exits 0 even when the model fails
(Pi issue #12208), so this adapter keeps per-run state and builds the result itself:
`for_run()` returns a fresh copy for each worker process.

Guardrails: Pi has no permission system. While prod protection is on, Bridge loads its own
extension (bridge/pi/bridge-guard.ts) with ``-ne -e builtin:mcp -e <guard>`` so the guard is the
last `tool_call` handler. On `session_start` the guard appends a custom entry
``{"customType": "bridge-guard", "data": {"loaded", "policy_sha256", ...}}``, which Pi streams as
`entry_appended` before `agent_start`. check_event stops the worker at `agent_start` if that marker
is missing, says the policy didn't load, or names a different policy file than Bridge wrote.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from bridge.adapters.base import LaunchSpec
from bridge.models import ErrorInfo, ErrorKind, Harness, WorkerEvent

# Shipped with the package (Phase 2). Prod protection can't run without it.
GUARD_PATH = Path(__file__).resolve().parent.parent / "pi" / "bridge-guard.ts"
GUARD_ENTRY = "bridge-guard"
PROVIDER_STATUS_ENTRY = "bridge-provider-status"

_ERROR_STOPS = frozenset({"error", "aborted", "length"})
# Lines left out of worker.jsonl: streaming deltas, and records that repeat a message `message_end`
# (or `tool_execution_end`) carries in full. Pi keeps the complete transcript in its session file
# (the task's pi-sessions folder). Pi writes "type" first (JSON.stringify), so a prefix check is
# enough; a line that doesn't match is simply kept.
_UNLOGGED_PREFIXES = tuple(
    f'{{"type":"{t}"' for t in ("message_update", "tool_execution_update", "message_start", "turn_end")
)
_ERROR_DETAIL_MAX = 300
# "401: {...}" — Pi prefixes the provider's HTTP status onto errorMessage.
_STATUS_PREFIX_RE = re.compile(r"(?m)^\s*([1-5]\d\d):")
_AUTH_RE = re.compile(
    r"invalid api key|unauthori[sz]ed|no (?:api key|credentials)|user not found|authentication|/login|"
    r"auth login",
    re.IGNORECASE,
)
_QUOTA_RE = re.compile(
    r"rate[ _-]?limit|quota|insufficient (?:credits|balance|funds)|usage limit|limit reached|"
    r"too many requests|\b429\b|\b402\b",
    re.IGNORECASE,
)
_AUTH_STATUS = frozenset({401, 403})
_QUOTA_STATUS = frozenset({402, 429})


class PiAdapter:
    harness = Harness.PI

    def __init__(self, binary: str = "pi") -> None:
        self.binary = binary
        self._reset()

    def _reset(self) -> None:
        self.session_id: str | None = None
        self.guard_expected = False
        self.expected_policy_sha: str | None = None
        self.guard_seen = False
        self.guard_loaded = False
        self.guard_sha: str | None = None
        self.guard_error = ""
        self.provider: str | None = None
        self.model: str | None = None
        self.last_text = ""
        self.last_stop: str | None = None
        self.last_error = ""
        self.final_error = ""  # auto_retry_end with success:false
        self.compaction_error = ""
        self.provider_status: int | None = None
        self.retry_after: str | None = None
        self.settled = False

    def for_run(self) -> PiAdapter:
        fresh = copy.copy(self)
        fresh._reset()
        return fresh

    # ------------------------------------------------------------------ argv

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        if launch.config_dir is None or launch.session_dir is None:
            raise ValueError("Pi workers need a Bridge-owned config folder and session folder")
        # Bridge picks the session id; the same id resumes the session (sessions are filed by cwd,
        # and the worktree path doesn't change between runs).
        session_id = launch.resume_session or str(uuid.uuid4())
        argv = [
            self.binary,
            "--mode", "json",
            "--agent-dir", str(launch.config_dir),
            "--session-dir", str(launch.session_dir),
            "--session-id", session_id,
            # Never trust repo .pi/ (extensions, settings, mcp.json): a repo extension would run
            # in-process and could change a tool's input after the guard approved it.
            "--no-approve",
            # Drop discovered, configured and built-in extensions; bring MCP back explicitly.
            "-ne", "-e", "builtin:mcp",
        ]  # fmt: skip
        self.guard_expected = launch.policy_path is not None
        if launch.policy_path is not None:
            raw = launch.policy_path.read_bytes()
            self.expected_policy_sha = hashlib.sha256(raw).hexdigest()
            # Loaded last, so no other tool_call handler runs after it.
            argv += ["-e", str(GUARD_PATH), "--bridge-policy", str(launch.policy_path)]
        for skill_dir in launch.skill_dirs:
            argv += ["--skill", str(skill_dir)]
        if launch.model:
            argv += ["--model", launch.model]
        # "--" so a prompt starting with "-" isn't read as an option.
        argv += ["--", launch.prompt]
        return argv

    # ------------------------------------------------------------------ log

    def log_line(self, line: str) -> str | None:
        """Keep worker.jsonl to what matters (about 10% of Pi's output for a typical run)."""
        stripped = line.lstrip()
        if stripped.startswith(_UNLOGGED_PREFIXES):
            return None
        if stripped.startswith('{"type":"agent_end"'):
            obj = _load(line)  # repeats every message of the run, system prompt included
            if obj is not None:
                return json.dumps({"type": "agent_end", "willRetry": obj.get("willRetry")})
        if stripped.startswith('{"type":"message_end"'):
            obj = _load(line)
            message = obj.get("message") if obj else None
            if isinstance(message, dict) and message.get("role") == "system":
                return None  # Pi's system prompt: tool schemas and the user's skill list
        return line

    # ------------------------------------------------------------------ stream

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
        if kind == "session":
            self.session_id = _str(obj.get("id")) or self.session_id
            return [
                WorkerEvent(
                    "init",
                    {
                        "session_id": self.session_id,
                        "permission_mode": GUARD_ENTRY if self.guard_expected else "none (prod protection off)",
                        "model": None,
                        "mcp_servers": [],
                    },
                )
            ]
        if kind == "entry_appended":
            return self._entry(obj.get("entry"))
        if kind == "message_end":
            message = obj.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                return []
            return self._assistant(message)
        if kind == "tool_execution_start":
            args = obj.get("args")
            return [
                WorkerEvent(
                    "tool_started",
                    {
                        "id": _str(obj.get("toolCallId")),
                        "name": _str(obj.get("toolName")),
                        "args": args if isinstance(args, dict) else {},
                    },
                )
            ]
        if kind == "tool_execution_end":
            data: dict[str, Any] = {
                "id": _str(obj.get("toolCallId")),
                "name": _str(obj.get("toolName")),
                "ok": not bool(obj.get("isError")),
            }
            if not data["ok"]:
                # Why it failed, e.g. the guard's reason for a blocked call.
                why = _result_text(obj.get("result"))
                if why:
                    data["error"] = why
            return [WorkerEvent("tool_completed", data)]
        if kind == "auto_retry_start":
            attempt, total = obj.get("attempt"), obj.get("maxAttempts")
            delay = obj.get("delayMs")
            when = f" in {delay / 1000:g}s" if isinstance(delay, int | float) and not isinstance(delay, bool) else ""
            count = f" (attempt {attempt}/{total})" if attempt and total else ""
            reason = _first_line(_str(obj.get("errorMessage"))) or "provider error"
            return [WorkerEvent("notice", {"text": f"retrying{when}{count} after: {reason}"})]
        if kind == "auto_retry_end":
            if obj.get("success") is False:
                self.final_error = _str(obj.get("finalError")) or "Pi gave up after retrying"
                return [WorkerEvent("notice", {"text": f"gave up retrying: {_first_line(self.final_error)}"})]
            if obj.get("success") is True:
                self.final_error = ""
                return [WorkerEvent("notice", {"text": "retry succeeded"})]
            return []
        if kind == "compaction_start":
            reason = _str(obj.get("reason"))
            return [WorkerEvent("notice", {"text": f"compacting the context{f' ({reason})' if reason else ''}"})]
        if kind == "compaction_end":
            if not obj.get("aborted") and obj.get("result") is None and obj.get("errorMessage"):
                self.compaction_error = f"compaction failed: {_str(obj.get('errorMessage'))}"
                return [WorkerEvent("notice", {"text": _first_line(self.compaction_error)})]
            return []
        if kind == "agent_settled":
            self.settled = True
            return [WorkerEvent("result", self._result(aborted=bool(obj.get("aborted"))))]
        return []

    def _entry(self, entry: Any) -> list[WorkerEvent]:
        # Pi appends its own entries too (e.g. "context_edit" during retries): match custom ones only.
        if not isinstance(entry, dict) or entry.get("type") != "custom":
            return []
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        if entry.get("customType") == GUARD_ENTRY:
            self.guard_seen = True
            self.guard_loaded = data.get("loaded") is True
            self.guard_sha = _str(data.get("policy_sha256")) or None
            self.guard_error = _str(data.get("error"))
            if self.guard_loaded:
                text = f"Bridge guard active (policy {(self.guard_sha or '?')[:12]})"
            else:
                text = f"Bridge guard could not load its policy: {self.guard_error or 'unknown error'}"
            return [WorkerEvent("notice", {"text": text})]
        if entry.get("customType") == PROVIDER_STATUS_ENTRY:
            status = data.get("status")
            if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
                self.provider_status = status
                retry_after = data.get("retryAfter")
                self.retry_after = _str(retry_after) or None
        return []

    def _assistant(self, message: dict[str, Any]) -> list[WorkerEvent]:
        self.provider = _str(message.get("provider")) or self.provider
        self.model = _str(message.get("model")) or self.model
        self.last_stop = _str(message.get("stopReason")) or None
        self.last_error = _str(message.get("errorMessage"))
        content = message.get("content")
        texts = [
            c["text"]
            for c in (content if isinstance(content, list) else [])
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"]
        ]
        if self.last_stop == "stop":
            self.compaction_error = ""  # the run carried on past a failed compaction
        if texts:
            self.last_text = "\n".join(texts)
        return [WorkerEvent("text", {"text": t}) for t in texts]

    def _result(self, *, aborted: bool) -> dict[str, Any]:
        error = ""
        if aborted:
            error = "Pi aborted the run"
        elif self.final_error:
            error = self.final_error
        elif self.last_stop in _ERROR_STOPS:
            error = self.last_error or f"Pi stopped with stopReason {self.last_stop!r}"
            if self.last_stop == "length":
                error = f"the model hit its output token limit: {error}"
        elif self.compaction_error:
            error = self.compaction_error
        return {
            "text": error or self.last_text,
            "is_error": bool(error),
            "session_id": self.session_id,
        }

    # ------------------------------------------------------------------ checks

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        if not self.guard_expected:
            return None
        # Decide as soon as the guard reports, and at the latest when the model starts.
        if event.kind == "other" and event.data.get("type") == "agent_start":
            if not self.guard_seen:
                return self._guard_error("the Bridge guard extension did not load")
        if self.guard_seen:
            if not self.guard_loaded:
                why = f": {self.guard_error}" if self.guard_error else ""
                return self._guard_error(f"the Bridge guard could not load its policy{why}")
            if self.expected_policy_sha and self.guard_sha != self.expected_policy_sha:
                return self._guard_error("the Bridge guard loaded a different policy than Bridge wrote")
        return None

    def _guard_error(self, why: str) -> ErrorInfo:
        return ErrorInfo(
            kind=ErrorKind.PERMISSION_MODE_UNAVAILABLE,
            source="adapter",
            harness=self.harness,
            message=f"Pi worker stopped before it could act: {why}.",
            user_action=(
                "Check that the installed Bridge and Pi versions match (`bridge doctor`), "
                "then resubmit the task."
            ),
            detail=why,
            retryable_after_user_action=True,
        )

    def classify_exit(
        self, returncode: int, saw_result: bool, stderr_tail: str, *, result_is_error: bool = False
    ) -> ErrorInfo | None:
        if returncode == 0 and saw_result and not result_is_error:
            return None
        if self.guard_expected and not self.guard_seen:
            # Pi exits at startup when an extension fails to load ("Failed to load extension
            # \"<guard>\": ...", and the guard's --bridge-policy flag is then unknown too).
            failed = next(
                (ln.strip() for ln in stderr_tail.splitlines() if GUARD_PATH.name in ln and "Failed to load" in ln),
                "",
            )
            if failed or "Unknown option: --bridge-policy" in stderr_tail:
                why = f": {failed[:_ERROR_DETAIL_MAX]}" if failed else ""
                error = self._guard_error(f"the Bridge guard extension failed to load{why}")
                error.detail = stderr_tail or error.detail
                return error
        status = self.provider_status or _status_from_text(stderr_tail)
        if status in _AUTH_STATUS or (status is None and _AUTH_RE.search(stderr_tail)):
            provider = self.provider or "<provider>"
            return ErrorInfo(
                kind=ErrorKind.HARNESS_AUTH,
                source="adapter",
                harness=self.harness,
                message=f"Pi's model provider rejected its credentials{_status_note(status)}.",
                user_action=(
                    f"Run `pi auth login {provider}` (or set that provider's API key) in a terminal, "
                    "then resubmit the task."
                ),
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        if status in _QUOTA_STATUS or (status is None and _QUOTA_RE.search(stderr_tail)):
            wait = f" (retry after {self.retry_after}s)" if self.retry_after else ""
            return ErrorInfo(
                kind=ErrorKind.QUOTA,
                source="adapter",
                harness=self.harness,
                message=f"Pi's model provider refused for usage or credit limits{_status_note(status)}{wait}.",
                user_action=(
                    "Wait for the provider's rate limit to reset, or add credit to that account, "
                    "then resubmit the task."
                ),
                detail=stderr_tail,
                retryable_after_user_action=True,
            )
        if returncode < 0:
            message = f"Pi was killed by signal {-returncode}."
        elif returncode != 0:
            message = f"Pi exited with code {returncode}."
        elif saw_result:
            message = "Pi exited with code 0 but the run ended in an error."
        else:
            message = "Pi exited without finishing the run (no agent_settled event)."
        return ErrorInfo(
            kind=ErrorKind.CRASHED, source="adapter", harness=self.harness, message=message, detail=stderr_tail
        )


def _result_text(result: Any) -> str:
    """The text of a tool result ({"content": [{"type": "text", "text": ...}]}), clipped."""
    content = result.get("content") if isinstance(result, dict) else None
    parts = [
        c["text"] for c in (content if isinstance(content, list) else [])
        if isinstance(c, dict) and isinstance(c.get("text"), str)
    ]
    text = " ".join(" ".join(parts).split())
    return text[:_ERROR_DETAIL_MAX] + ("…" if len(text) > _ERROR_DETAIL_MAX else "")


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0][:_ERROR_DETAIL_MAX] if text.strip() else ""


def _status_from_text(text: str) -> int | None:
    m = _STATUS_PREFIX_RE.search(text)
    return int(m.group(1)) if m else None


def _status_note(status: int | None) -> str:
    return f" (HTTP {status})" if status else ""


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _load(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None
