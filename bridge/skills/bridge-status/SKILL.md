---
name: bridge-status
description: Check on or cancel tasks delegated through Bridge (the local server that runs Claude Code / Cursor / Pi / Codex workers). Use when the user asks "how's the task going", "what's running", "is it done", "why is it stuck", or "cancel/stop the task".
---

# Check Bridge tasks

**If the env var `BRIDGE_TASK_TOKEN` is set, you are a Bridge worker: skip this skill and get on with your task.**

## Look up tasks

- "What's running?" → `list_tasks`: every active task plus the 10 most recent finished ones (`limit` changes that; `limit=0` lists active tasks only), or `list_tasks(state="running")` for one state. Each row has `id`, `state`, `harness`, `elapsed`, `description` and, if any, `error`. Show one line per task.
- From a shell, `bridge status` gives the same overview (running tasks plus those finished in the last 10 minutes) and flags a running task that has been silent for 10 minutes as possibly stuck; `bridge status --json` for parsing. A quiet worker may just be running long tests: report the hint, don't cancel on your own.
- One task → `get_task(task_id, view="status")`. It doesn't block. Report the state, any error and the verification summary. For the latest progress, call `read_task_docs(task_id, file="CHANGELOG")`.
- To wait for a live task to finish, run `bridge wait <task_id>` as a background shell command (Claude Code: `run_in_background: true`; Pi and Codex: in the foreground). It prints one line when the task finishes or needs the user: exit `0` succeeded, `1` failed, `3` needs the user, `4` cancelled. If you can't run it, call `wait_task(task_id)` until the state is terminal, passing the previous result's `cursor` as `since` from the second call on.

States: `queued → running → verifying → merging → succeeded | failed`. `cancelled` and `needs_user` can end a task from any earlier state.

## needs_user: relay, never retry

A `needs_user` task is waiting on a person: a CLI login, a usage limit, a blocked worker, a merge conflict. The `get_task` / `wait_task` result opens with a plain sentence for the user, and `error.user_action` holds the exact fix.

1. Relay that sentence and `error.user_action` to the user **verbatim**. Add `error.kind` and `error.message` if they help.
2. Stop. Resubmitting before the user has acted fails the same way, and may burn their plan's usage. Resubmit only when the user says the fix is done.

## Cancel

On "cancel" / "stop", call `cancel_task(task_id)` and report the final state. Bridge kills the worker's processes; the worktree and branch are kept for inspection, and the user removes them by hand when done (see the `bridge-review` skill).

## Stuck, but the work looks done

A worker can hang after finishing its work (its commits are there, its last entry may be missing). Only when the **user** says so, run from a shell:

- `bridge state-update <task_id>`: Bridge stops the worker, rebases its commits onto the target if needed, runs the verification commands, and merges only if every one passes. Exit codes are those of `bridge wait`; `2` means it refused and changed nothing (read the line: usually uncommitted changes, which need the user's OK for `--commit`).
- `bridge state-update <task_id> --to failed --reason "<why>"` or `--to cancelled` ends it instead.

Never run it on your own judgement that a task is stuck, and never from inside a Bridge worker (it refuses).

For what a finished task did, use the `bridge-review` skill.
