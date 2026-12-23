"""`bridge wait <task-id>`: block until a delegated task needs the caller's attention, then print
one line and exit with a code that says what happened.

Meant to run as a background shell command: Claude Code and the Cursor CLI wake the agent when
a background command exits, so the agent spends nothing while the task runs (instead of calling
wait_task in its conversation every 45 seconds). Pi has no background shell; it runs this in the
foreground.

It follows the dashboards' event stream (/api/events), which pushes a summary whenever a task
changes, and reads the task once more at the end to build the line. It reconnects when the
stream drops (a server restart marks running tasks failed, which then ends the wait).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shlex
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from bridge import views
from bridge.models import Task, TaskState
from bridge.store import _task_from_json
from bridge.tui.client import ApiError, HttpBridgeApi, NotFound, ServerUnavailable, Unauthorized

EXIT_SUCCEEDED = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_NEEDS_USER = 3
EXIT_CANCELLED = 4
EXIT_MILESTONE = 5
EXIT_TIMEOUT = 6
EXIT_UNREACHABLE = 7
EXIT_UNKNOWN_TASK = 8

DEFAULT_TIMEOUT_S = 2 * 3600
DOWN_LIMIT_S = 120.0  # give up when the server stays unreachable this long
POLL_S = 5.0  # for a task the event stream doesn't cover
MAX_LINE = 400
_FINAL_EXIT = {
    TaskState.SUCCEEDED: EXIT_SUCCEEDED,
    TaskState.FAILED: EXIT_FAILED,
    TaskState.NEEDS_USER: EXIT_NEEDS_USER,
    TaskState.CANCELLED: EXIT_CANCELLED,
}


@dataclass
class Outcome:
    code: int
    line: str
    task: dict[str, Any] | None = None  # the status view (as wait_task returns it), for --json
    transient: bool = False  # the server was unreachable or erroring: worth retrying while polling

    def as_json(self, task_id: str) -> str:
        return json.dumps({"task_id": task_id, "exit_code": self.code, "summary": self.line, "status": self.task})


class _GiveUp(Exception):
    def __init__(self, outcome: Outcome) -> None:
        self.outcome = outcome


# ---------------------------------------------------------------- the line


def _clip(text: str, limit: int = MAX_LINE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _task_of(detail: dict[str, Any]) -> Task:
    return _task_from_json(json.dumps(detail["task"]))


def final_line(task: Task, detail: dict[str, Any]) -> str:
    """One line for a finished task (or one that needs the user)."""
    took = views.duration(task.updated_at - task.created_at)
    checks = views.verification_summary(task.verification_report)
    checks_text = ""
    if checks:
        checks_text = f" Checks: {checks['passed']}/{checks['total']} passed"
        if checks.get("failed"):
            names = [_clip(str(f["command"]), 60) for f in checks["failed"][:3]]
            more = f" and {len(checks['failed']) - 3} more" if len(checks["failed"]) > 3 else ""
            checks_text += " (failed: " + ", ".join(f"`{n}`" for n in names) + more + ")"
        checks_text += "."
    warn = f" {len(task.warnings)} warning(s) from the worker." if task.warnings else ""
    match task.state:
        case TaskState.SUCCEEDED:
            target = task.spec.target_branch
            if task.merged_commit:
                done = f"merged into {target} at {task.merged_commit[:10]}."
            else:
                done = f"the worker made no commits, so nothing was merged into {target}."
            line = f"Task {task.id} succeeded in {took}: {done}{checks_text}{warn}"
        case TaskState.NEEDS_USER:
            sentence = detail.get("needs_user_sentence")
            if not sentence:
                from bridge.runner import needs_user_sentence

                sentence = needs_user_sentence(task)
            return sentence  # relayed word for word: never clipped, re-spaced or appended to
        case TaskState.FAILED:
            err = task.error
            # The checks say why a verification failed; other failures need the message.
            if err is None:
                why = ""
            elif checks and checks.get("failed"):
                why = f" ({err.kind})"
            else:
                why = f" ({err.kind}): {_clip(err.message, 160)}"
            kept = f" Its work is kept on branch {task.branch}." if task.branch else ""
            line = f"Task {task.id} failed after {took}{why}.{checks_text}{kept} Nothing was merged."
        case TaskState.CANCELLED:
            line = f"Task {task.id} was cancelled after {took}. Its worktree and branch are kept."
        case _:
            line = f"Task {task.id} is {task.state}."
    return _clip(line + " Use get_task for details.")


def _entry_text(summary: dict[str, Any]) -> str:
    last = summary.get("last_entry") or {}
    if not last:
        return "no new entry"
    return f"{str(last.get('file', '')).removesuffix('.md')} entry “{last.get('title', '')}”"


def wait_command(task_id: str, *, until: str = "terminal", after: int | None = None) -> str:
    """The shell command that (re)starts waiting, with the full path to `bridge`, quoted."""
    from bridge.install import bridge_executable

    cmd = f"{shlex.quote(bridge_executable())} wait {shlex.quote(task_id)}"
    if until == "milestone":
        cmd += " --until milestone" + (f" --after {after}" if after is not None else "")
    return cmd


# ---------------------------------------------------------------- waiting


class _Fallback(Exception):
    """The event stream can't serve this wait: poll the task instead."""


async def wait(
    api: HttpBridgeApi,
    task_id: str,
    *,
    until: str = "terminal",
    after: int | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    down_limit_s: float = DOWN_LIMIT_S,
    poll_s: float = POLL_S,
    reload_token: Callable[[], str | None] | None = None,
) -> Outcome:
    """Wait for the task; every way this can end is an Outcome (no exception escapes for a
    server or auth problem, so exit code 1 always means the task failed).

    Follows the event stream while it works. When the stream can't open (server restarting,
    or at its stream limit) or doesn't cover the task (older than its window), it polls the
    task instead, tolerating an unreachable server for down_limit_s. A token rotation is
    picked up through reload_token without starting over."""
    loop = asyncio.get_running_loop()
    current_token: list[str | None] = [None]  # the token last loaded by token_rotated()

    def token_rotated() -> bool:
        """True (and the client switched) if ~/.bridge/token now holds a different token."""
        if reload_token is None:
            return False
        fresh = reload_token()
        if not fresh or fresh == current_token[0]:
            return False
        current_token[0] = fresh
        api.set_token(fresh)
        return True

    def unreachable(text: str) -> _GiveUp:
        return _GiveUp(Outcome(EXIT_UNREACHABLE, text, transient=True))

    async def read() -> tuple[dict[str, Any], Task]:
        for _attempt in range(2):
            try:
                detail = await api.get_task(task_id)
                return detail, _task_of(detail)
            except NotFound:
                raise _GiveUp(Outcome(EXIT_UNKNOWN_TASK, f"Bridge has no task {task_id}.")) from None
            except Unauthorized:
                if token_rotated():
                    continue
                raise _GiveUp(Outcome(EXIT_UNREACHABLE, _UNAUTHORIZED)) from None
            except ServerUnavailable as e:
                raise unreachable(f"{e}. Run `bridge doctor` to check.") from None
            except ApiError as e:
                if (e.status or 0) >= 500:
                    raise unreachable(f"Bridge returned {e} for task {task_id}. Run `bridge doctor`.") from None
                raise _GiveUp(Outcome(EXIT_UNREACHABLE, f"Bridge answered oddly for task {task_id} ({e}). "
                                      "Run `bridge doctor` to check.")) from None  # fmt: skip
            except (KeyError, TypeError, ValueError) as e:
                raise _GiveUp(Outcome(EXIT_UNREACHABLE, f"Bridge answered oddly for task {task_id} ({e}). "
                                      "Run `bridge doctor` to check.")) from None  # fmt: skip
        raise _GiveUp(Outcome(EXIT_UNREACHABLE, _UNAUTHORIZED))

    async def finish() -> Outcome:
        detail, task = await read()
        return Outcome(_FINAL_EXIT[task.state], final_line(task, detail), views.task_view(task, "status"))

    async def pause(line: str, code: int) -> Outcome:
        """Timeout: the task goes on. Same status shape as the other outcomes."""
        _detail, task = await read()
        if task.state.terminal:  # it finished in the meantime: say that instead
            return await finish()
        return Outcome(code, _clip(line), views.task_view(task, "status"))

    async def milestone() -> Outcome:
        """Every entry past `seen`, read from the task itself: the stream's summary names only
        the latest, and two entries can land between its polls."""
        detail, task = await read()
        if task.state.terminal:
            return await finish()
        entries = [e for e in detail.get("entries") or [] if isinstance(e, dict)]
        new = entries[seen:] or entries[-1:]
        if len(new) > 1:
            names = [f"{str(e.get('file', '')).removesuffix('.md')} “{e.get('title', '')}”" for e in new]
            what = f"{len(new)} new entries: " + "; ".join(names)
        else:
            what = "new " + _entry_text({"last_entry": new[0]}) if new else "a new entry"
        cmd = wait_command(task_id, until=until, after=len(entries))
        line = (
            f"Task {task_id} is still {task.state} ({views.duration(time.time() - task.created_at)}): "
            f"{_clip(what, MAX_LINE - 150 - len(cmd))}. To keep waiting: {cmd}"
        )
        return Outcome(EXIT_MILESTONE, line, views.task_view(task, "status"))

    def due(row: dict[str, Any]) -> str | None:
        """'finish' / 'milestone' / None for a task summary."""
        if row.get("terminal") or row.get("state") == str(TaskState.NEEDS_USER):
            return "finish"
        if until == "milestone" and int(row.get("entries") or 0) > seen:
            return "milestone"
        return None

    async def act(row: dict[str, Any]) -> Outcome | None:
        last[0] = row
        match due(row):
            case "finish":
                return await finish()
            case "milestone":
                return await milestone()
        return None

    def on_status(status: str, _detail: str | None) -> None:
        if status == "unauthorized":
            if token_rotated():
                return  # the stream reconnects with the new token
            raise _GiveUp(Outcome(EXIT_UNREACHABLE, _UNAUTHORIZED))
        if status == "reconnecting":  # down, restarting or at its stream limit: poll instead
            raise _Fallback

    async def follow() -> Outcome | None:
        """Follow the event stream; raises _Fallback when it can't serve this wait."""
        async for event, data in api.events(on_status):
            if event == "snapshot":
                row = next((t for t in data.get("tasks", []) if t.get("id") == task_id), None)
                if row is None:  # older than the stream's window: it sends no updates for it
                    raise _Fallback
            elif event == "task" and data.get("id") == task_id:
                row = data
            else:
                continue
            outcome = await act(row)
            if outcome is not None:
                return outcome
        raise _Fallback

    async def poll() -> Outcome:
        down_since: float | None = None
        while True:
            await asyncio.sleep(poll_s)
            try:
                detail, _task = await read()
            except _GiveUp as g:
                if not g.outcome.transient:
                    raise
                now = loop.time()
                down_since = now if down_since is None else down_since
                if now - down_since > down_limit_s:
                    raise _GiveUp(Outcome(
                        EXIT_UNREACHABLE, f"Lost the Bridge server for over {int(down_limit_s)}s while waiting "
                        f"for task {task_id}. Run `bridge doctor`, then {wait_command(task_id)} again.",
                    )) from None  # fmt: skip
                continue
            down_since = None
            outcome = await act(detail.get("summary") or {})
            if outcome is not None:
                return outcome

    try:
        detail, task = await read()
        if task.state.terminal:
            return await finish()
        seen = int(detail["summary"].get("entries") or 0) if after is None else after
        last: list[dict[str, Any]] = [detail["summary"]]
        if due(last[0]) == "milestone":  # --after was behind already
            return await milestone()
        try:
            async with asyncio.timeout(timeout_s if timeout_s > 0 else None):
                try:
                    return await follow()
                except _Fallback:
                    return await poll()
        except TimeoutError:
            pass
        entries = int(last[0].get("entries") or 0) if until == "milestone" else None
        line = (
            f"Stopped waiting after {views.duration(timeout_s)}: task {task_id} is still "
            f"{last[0].get('state')} (latest: {_entry_text(last[0])}). To keep waiting: "
            f"{wait_command(task_id, until=until, after=entries)}"
        )
        return await pause(line, EXIT_TIMEOUT)
    except _GiveUp as g:
        return g.outcome


_UNAUTHORIZED = (
    "The Bridge server refused the token in ~/.bridge/token. Run `bridge doctor` to see why "
    "(usually: restart the server after a token change)."
)


def _usage_error(task_id: str, after: int | None, timeout_s: float) -> str | None:
    if os.environ.get("BRIDGE_TASK_TOKEN", "").strip():
        return "bridge wait is for the agent that delegated a task; Bridge workers can't use it."
    if math.isnan(timeout_s) or timeout_s < 0:
        return "--timeout must be 0 (wait forever) or a positive number of seconds."
    if after is not None and after < 0:
        return "--after must be 0 or more."
    if not task_id.strip():
        return "give the task id submit_task returned."
    return None


def main(task_id: str, *, until: str, after: int | None, timeout_s: float, as_json: bool) -> int:
    from bridge.cli import _local_api

    problem = _usage_error(task_id, after, timeout_s)
    if problem:
        print(f"bridge wait: {problem}", file=sys.stderr)
        return EXIT_USAGE

    async def run(base_url: str, token: str) -> Outcome:
        api = HttpBridgeApi(base_url, token)
        try:
            return await wait(
                api, task_id, until=until, after=after, timeout_s=timeout_s, reload_token=lambda: _local_api()[1]
            )
        finally:
            await api.aclose()

    try:
        base_url, token = _local_api()
        if token is None:
            outcome = Outcome(EXIT_UNREACHABLE, "Can't read a Bridge token from ~/.bridge/token. Run "
                              "`bridge doctor`; from a sandboxed shell, use wait_task instead.")  # fmt: skip
        else:
            outcome = asyncio.run(run(base_url, token))
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - never exit 1 (= "the task failed") on our own error
        outcome = Outcome(EXIT_UNREACHABLE, f"bridge wait couldn't follow task {task_id}: {e}. Run `bridge doctor`.")
    assert outcome is not None
    print(outcome.as_json(task_id) if as_json else outcome.line)
    return outcome.code
