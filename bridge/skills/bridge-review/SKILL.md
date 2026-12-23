---
name: bridge-review
description: Review what a Bridge worker (a delegated Claude Code / Cursor / Pi / Codex task) did - its decisions, its changelog, the commits merged into the target branch, or why verification failed. Use when a delegated task finishes, or the user asks "what did the worker do", "show me the changes", or "why did the task fail".
---

# Review a finished Bridge task

**If the env var `BRIDGE_TASK_TOKEN` is set, you are a Bridge worker: skip this skill and get on with your task.**

## 1. Get the facts

1. `get_task(task_id)` (its default `report` view): note `state`, `repo_path`, `target_branch`, `merged_commit`, `worktree_path`, `branch`, `verification_report`, `error`, `warnings`. Add `view="full"` only if you need the original task spec (`success_criteria`, `verification`).
2. `read_task_docs(task_id, file="DECISIONS")` and `read_task_docs(task_id, file="CHANGELOG")`. Each entry starts with `## <timestamp> — <title>`. The last `CHANGELOG.md` entry is the worker's own verification verdict; Bridge's `verification_report` is the one that counts.

If `warnings` has a line starting `finished by hand:`, or the last `CHANGELOG.md` entry is `Finished by state-update`, a person ended the task with `bridge state-update`, not the worker. Say so. The worker's own last entry and verdict may be missing. Bridge's `verification_report` still decides a success. A `failed` task with `error.kind` `marked_failed` was ended by the user, and `error.message` gives their reason.

## 2. Report by state

**`succeeded`**: Bridge rebased the worker's commits onto `target_branch` and fast-forward merged them locally. The worktree and `bridge/<task-id>` branch are already deleted, so read from the target branch in `repo_path`:

```bash
git -C <repo_path> log --oneline --stat <target_branch>@{1}..<merged_commit>
git -C <repo_path> diff <target_branch>@{1}..<merged_commit>
```

`<target_branch>@{1}` is the tip before the merge only if nothing has moved the branch since. If it has, find the pre-merge entry with `git -C <repo_path> reflog show <target_branch>` and use that instead. Nothing was pushed; say so, and leave pushing to the user.

**`failed`**: nothing was merged. Walk `verification_report`: name each command that failed, its exit code, and the lines of output that show why. Compare with the worker's last `CHANGELOG.md` entry (did it claim success?). If `worktree_path` still exists, show the unmerged work with `git -C <worktree_path> log --oneline <target_branch>..HEAD` and `git -C <worktree_path> diff <target_branch>...HEAD`. If `error.kind` is `stalled`, `crashed` or `setup_failed`, the worker never reached verification: report `error.message` and `error.detail` instead.

**`needs_user`**: relay the result's opening sentence and `error.user_action` verbatim, then stop (see the `bridge-status` skill).

## 3. Summarize

Close with: what changed (files, behavior), the key decisions from `DECISIONS.md` and why, any `warnings`, and for a failure the concrete next step (fix the spec, or fix the code and resubmit).

For a `failed`, `cancelled` or `needs_user` task, Bridge keeps the worktree, branch and base ref for inspection. Once the user is done with them, they can remove them (suggest it; don't run it unasked):

```bash
git -C <repo_path> worktree remove --force <worktree_path>
git -C <repo_path> branch -D bridge/<task_id>
git -C <repo_path> update-ref -d refs/bridge/base/<task_id>
```
