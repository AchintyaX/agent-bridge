---
name: bridge-delegate
description: Delegate a coding task to another agent harness (Claude Code, Cursor, Pi or Codex) through the Bridge MCP server, which runs it headless in a sandboxed git worktree, verifies it and merges it. Use when the user says "delegate this to Cursor" / "to Claude" / "to Pi" / "to Codex", "hand this off", "have the other agent do it", or "run this in parallel" while you keep working.
---

# Delegate a task through Bridge

**If the env var `BRIDGE_TASK_TOKEN` is set, you are a Bridge worker: do the task yourself and skip this skill.** Bridge refuses `submit_task` from workers.

## 1. Decide whether to delegate

Delegate when the user asks for it, or when the work is self-contained and a few shell commands can prove it done (add a feature with tests, fix a failing test, a refactor that the test suite covers). Keep work yourself when it needs back-and-forth with the user mid-way: the worker runs unattended, and its only exit for a question is to stop as `needs_user`.

## 2. Write the task spec

The worker sees only the spec and the repo, never this conversation. Write the spec as a hand-off to a capable stranger.

| Field | How to fill it |
|---|---|
| `harness` | `claude-code`, `cursor`, `pi` or `codex`. Use the one the user named. Otherwise pick by who you are: Claude Code → `cursor`; Cursor → `claude-code`; Pi → `claude-code`; Codex → `claude-code`. Use `pi` or `codex` only when the user names it |
| `description` | What to build or change, where in the code, and any constraints or context from this conversation the worker needs |
| `success_criteria` | A list of **checkable** outcomes ("`GET /health` returns 200 with `{\"ok\": true}`"), never feelings ("code is clean") |
| `verification` | A list of shell commands, run from the repo root. The task passes only if **every** command exits 0. To check a file, use a command (`test -f docs/api.md`, `grep -q "def parse" app/parse.py`) |
| `repo_path` | Absolute path of the repo: `git rev-parse --show-toplevel` |
| `base_branch` | Optional. Leave it out to start from where the user left off (current branch plus uncommitted and untracked files). Set it to start clean from a branch tip |
| `target_branch` | Optional, default `main`. Must already exist. Bridge merges the worker's commits here on success. Set it to the user's current branch when they are working on a feature branch |
| `docs_path` | Optional. Absolute folder for the worker's `DECISIONS.md` / `CHANGELOG.md`. Leave it out (default `~/.bridge/tasks/<task_id>/`) |
| `model` | Optional. Only when the user asks for a specific model |
| `timeout_s` | Optional. Wall-clock limit for the worker in seconds (default 1800). Raise it for long tasks |

These are all of `submit_task`'s arguments; use these exact names.
Before submitting, check: could a stranger tell, by running `verification` alone, whether every `success_criteria` item holds? If not, add commands.

Gotcha: the worker starts from the user's uncommitted files, but only the worker's own commits are merged, rebased onto `target_branch`. If the task builds on uncommitted changes, ask the user to commit them first, or verification fails after the rebase.

## 3. Submit and wait

1. Call `submit_task` with the spec. It returns at once with `task_id`, `state`, `wait_command`, a `cursor` and a `next` hint. If it rejects the spec, fix what the error names and submit again. If a preflight check already found something only the user can fix, the result opens with a sentence for the user and `state` is `needs_user`: go straight to step 4.
2. Tell the user the task is running (one line, with the `task_id`).
3. Wait **without polling**: run `wait_command` (`bridge wait <task_id>`) as a shell command.
   - **Claude Code**: run it with the Bash tool's `run_in_background: true`. You're notified when it exits. Don't check on it meanwhile; carry on with other work or end your turn.
   - **Cursor**: run it as a background shell command. The CLI starts a new turn when it finishes.
   - **Pi**: there are no background commands; run it in the foreground (it blocks until the task ends).
   - **Codex**: run it in the foreground too (it blocks until the task ends).

   It prints one line and exits with a code: `0` succeeded, `1` failed, `3` needs the user, `4` cancelled, `6` stopped waiting (2 hours by default; run it again), `7` can't reach Bridge, `8` unknown task. For progress updates while you wait, add `--until milestone`: it also exits with `5` on each new `CHANGELOG.md` / `DECISIONS.md` entry, and its line ends with the command that keeps waiting.

   If the shell can't run `bridge` (not found, or exit `7` from a sandboxed shell), fall back to `wait_task(task_id, since=<cursor>)` until the state is terminal, passing the previous result's `cursor` each time. An unchanged task then costs one "No change" line.

## 4. Relay the result

Exit codes `0`, `1`, `3` and `4` match the states below; for `needs_user` the printed line opens with the sentence for the user.

- `succeeded`: the work is verified and fast-forward merged into `target_branch` locally (never pushed). Summarize what changed; use the `bridge-review` skill to show the commits.
- `failed`: nothing was merged. Use the `bridge-review` skill to explain which verification step failed and why.
- `needs_user`: the result opens with a sentence for the user. Relay it and `error.user_action` **word for word**, then stop. Resubmit only after the user says they've done it.
- `cancelled`: say so; the worktree and branch are kept.
