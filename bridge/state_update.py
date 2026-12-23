"""`bridge state-update <task-id>`: finish a task whose worker is stuck, by hand.

The work happens in the server (TaskService.state_update, through POST
/api/tasks/<id>/state-update), so it goes through the same verification and merge code as any
task. This command asks for it, then follows the task like `bridge wait` and prints one line,
with the same exit codes: 0 succeeded, 1 failed, 3 needs the user, 4 cancelled; 2 when the
request was refused (the message says why), 7 when Bridge can't be reached, 8 for an unknown task.
"""

from __future__ import annotations

import asyncio
import os
import sys

from bridge import waiting
from bridge.tui.client import ApiError, HttpBridgeApi, NotFound, ServerUnavailable, Unauthorized


async def run(
    api: HttpBridgeApi, task_id: str, *, to: str, reason: str | None, commit: bool, timeout_s: float
) -> waiting.Outcome:
    try:
        body = await api.state_update(task_id, to=to, reason=reason, commit=commit)
    except NotFound:
        return waiting.Outcome(waiting.EXIT_UNKNOWN_TASK, f"Bridge has no task {task_id}.")
    except Unauthorized:
        return waiting.Outcome(waiting.EXIT_UNREACHABLE, waiting._UNAUTHORIZED)  # noqa: SLF001
    except ServerUnavailable as e:
        return waiting.Outcome(waiting.EXIT_UNREACHABLE, f"{e}. Run `bridge doctor` to check.")
    except ApiError as e:
        if e.status in (400, 409):  # refused: nothing was changed
            text = str(e).split(": ", 1)[1] if ": " in str(e) else str(e)
            return waiting.Outcome(waiting.EXIT_USAGE, f"Nothing changed. {text}")
        return waiting.Outcome(waiting.EXIT_UNREACHABLE, f"Bridge returned {e}. Run `bridge doctor`.")
    if to == "done":
        print(f"Stopped the worker of task {task_id}; verifying its committed work…", file=sys.stderr, flush=True)
    state = (body.get("task") or {}).get("state")
    # Follow it to the end: immediate for failed/cancelled, through verification for done.
    return await waiting.wait(api, task_id, timeout_s=timeout_s) if state else waiting.Outcome(
        waiting.EXIT_UNREACHABLE, "Bridge answered oddly. Run `bridge doctor`."
    )


def main(task_id: str, *, to: str, reason: str | None, commit: bool, as_json: bool) -> int:
    from bridge.cli import _local_api

    problem = None
    if os.environ.get("BRIDGE_TASK_TOKEN", "").strip():
        problem = "bridge state-update is for people and the agents working for them; Bridge workers can't use it."
    elif to == "failed" and not (reason or "").strip():
        problem = "--to failed needs --reason '<why>', which becomes the task's error."
    elif reason and to != "failed":
        problem = "--reason goes with --to failed."
    elif commit and to != "done":
        problem = "--commit only makes sense when finishing the task (the default --to done)."
    if problem:
        print(f"bridge state-update: {problem}", file=sys.stderr)
        return waiting.EXIT_USAGE

    async def go(base_url: str, token: str) -> waiting.Outcome:
        api = HttpBridgeApi(base_url, token)
        try:
            return await run(api, task_id, to=to, reason=reason, commit=commit, timeout_s=waiting.DEFAULT_TIMEOUT_S)
        finally:
            await api.aclose()

    try:
        base_url, token = _local_api()
        if token is None:
            outcome = waiting.Outcome(waiting.EXIT_UNREACHABLE, "Can't read a Bridge token from ~/.bridge/token. "
                                      "Run `bridge doctor`.")  # fmt: skip
        else:
            outcome = asyncio.run(go(base_url, token))
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - never exit 1 (= "the task failed") on our own error
        outcome = waiting.Outcome(waiting.EXIT_UNREACHABLE, f"bridge state-update failed: {e}. Run `bridge doctor`.")
    print(outcome.as_json(task_id) if as_json else outcome.line)
    return outcome.code
