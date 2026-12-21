"""The interface every harness adapter implements. Adding a harness = adding one adapter."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from bridge.models import ErrorInfo, Harness, WorkerEvent


@dataclass
class LaunchSpec:
    """Everything an adapter needs to build its command line."""

    prompt: str
    worktree: Path
    docs_path: Path
    model: str | None = None
    # Claude: path to the per-task --settings JSON (auto-mode rules + attribution off).
    settings_path: Path | None = None
    # Resume an earlier session (used to ask the worker to rebase again).
    resume_session: str | None = None


class Adapter(Protocol):
    harness: Harness

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        """Full argv for the CLI, WITHOUT the sandbox-exec wrapper (the runner adds it).

        Must include headless + stream-json + the autonomy flags from AGENTS.md:
        Claude: -p --output-format stream-json --verbose --permission-mode auto
                --permission-prompts none --add-dir <docs> --settings <file> [--model] [--resume]
        Cursor: -p --output-format stream-json --auto-review --trust --approve-mcps
                --workspace <wt> [--model] [--resume]
        """
        ...

    def parse_line(self, line: str) -> list[WorkerEvent]:
        """Parse one stdout line into zero or more common events. Never raises on bad input."""
        ...

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        """Inspect an event as it arrives. Return an error to stop the worker now.

        Claude: an "init" event whose permission_mode != "auto" -> PERMISSION_MODE_UNAVAILABLE (M5).
        """
        ...

    def classify_exit(
        self, returncode: int, saw_result: bool, stderr_tail: str, *, result_is_error: bool = False
    ) -> ErrorInfo | None:
        """M9. None if the run ended cleanly (exit 0 and a result event that isn't an error).

        Otherwise match stderr (the runner appends an error result's text to it): login errors ->
        HARNESS_AUTH, usage limits -> QUOTA, anything else -> CRASHED. Exit 0 with an error result
        (`result_is_error`) is not clean. Always put stderr_tail in `detail`.
        """
        ...
