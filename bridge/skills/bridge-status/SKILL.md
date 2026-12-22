---
name: bridge-status
description: Check on or cancel tasks delegated through Bridge (the local server that runs Claude Code / Cursor / Pi workers). Use when the user asks "how's the task going", "what's running", "is it done", "why is it stuck", or "cancel/stop the task".
---

# Check Bridge tasks

**If the env var `BRIDGE_TASK_TOKEN` is set, you are a Bridge worker: skip this skill and get on with your task.**

## Look up tasks

- "What's running?" → `list_tasks`, optionally `list_tasks(state="running")` (any task state works). Each summary has `id`, `state`, `harness`, `description`, `repo_path`, `branch`, `updated_at` and `error`. Show one line per task: `id`, harness, state, the first words of the description.
- One task → `get_task(task_id)` (the id is `id` in its result). It doesn't block. Report the state and, for a live task, the latest `CHANGELOG.md` entry title. For the full entries, call `read_task_docs(task_id, file="CHANGELOG")`.
- To wait for a live task to finish, loop `wait_task(task_id, timeout_s=45)` until the state is terminal.

States: `queued → running → verifying → merging → succeeded | failed`. `cancelled` and `needs_user` can end a task from any earlier state.

## needs_user: relay, never retry

A `needs_user` task is waiting on a person: a CLI login, a usage limit, a blocked worker, a merge conflict. The `get_task` / `wait_task` result opens with a plain sentence for the user, and `error.user_action` holds the exact fix.

1. Relay that sentence and `error.user_action` to the user **verbatim**. Add `error.kind` and `error.message` if they help.
2. Stop. Resubmitting before the user has acted fails the same way, and may burn their plan's usage. Resubmit only when the user says the fix is done.

## Cancel

On "cancel" / "stop", call `cancel_task(task_id)` and report the final state. Bridge kills the worker's processes; the worktree and branch are kept for inspection, and the user removes them by hand when done (see the `bridge-review` skill).

For what a finished task did, use the `bridge-review` skill.
