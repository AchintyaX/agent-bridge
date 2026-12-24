# Roadmap

agent-bridge is at **v0.1**: macOS only, four harnesses (Claude Code, Cursor, Pi, Codex), driven entirely through MCP tools from inside your agent.

## v1 scope

v1 ships only the checks needed to make delegation safe enough to use, then waits for real-world runs before adding more.

**Before the worker starts**

- The spec is validated on submit.
- The task's starting point is snapshotted, its worktree and docs folder are created.
- Every worker launch is wrapped in the `sandbox-exec` profile, with attribution off, `ANTHROPIC_API_KEY` removed (Claude Code and Cursor), a per-task token set, and (for Cursor, Pi and Codex) a per-task config folder. If any of it can't be applied, the worker isn't started.
- Default prod protection is applied to every launch, unless turned off in Bridge's config.
- Parallel tasks are fine: each has its own worktree, branch and config.

**While it runs**

- Claude Code must start in auto mode, or the task ends as `needs_user`.
- A Pi worker's guard must prove it loaded Bridge's policy before the model runs, or the task ends as `needs_user`.
- Workers can't delegate.
- A wall-clock time limit per task (default 30 minutes).
- A `BLOCKED — <reason>` changelog entry stops the worker and ends the task as `needs_user`.

**When it exits**

- A clean exit is required; login and usage-limit errors become `needs_user`, anything else `failed`.
- Bridge runs the verification commands itself.
- The worker must have committed everything, and its branch must be rebased onto the target without the snapshot; Bridge resumes the worker once to fix either. A worktree still dirty after that fails the task; a branch still not rebased ends it as `needs_user` / `merge_conflict`.
- Fast-forward merge into the target branch, then cleanup. Never a push.

## Later

Not built yet, in rough order:

- **`bridge gc`.** Remove the worktrees, `bridge/<task-id>` branches and `refs/bridge/base/<task-id>` refs that Bridge keeps for failed, cancelled and `needs_user` tasks. Until then, [remove them by hand](concepts.md#leftovers-from-unfinished-tasks).
- **Earlier blocker detection.** Checking MCP server logins before a worker starts; a stall watchdog (no events for N minutes) in addition to the wall-clock limit; recognizing review rejections and provider refusals in the event stream; listing the actions a worker had already taken when it stopped.
- **Better quota handling.** Precise mapping of each CLI's usage-limit messages, including the reset time.
- **ACP adapter.** Drive workers over the Agent Client Protocol instead of headless CLIs, behind the same adapter interface.
- **Push notifications.** Tell the caller a task finished without it having to poll.
- **More harnesses.** Other coding-agent CLIs, each as one new adapter (see [Adding a harness](development.md#adding-a-harness)).
- **More platforms.** Linux support needs a different write-boundary mechanism than macOS `sandbox-exec`.

Ideas and requests are welcome in [issues](https://github.com/AchintyaX/agent-bridge/issues).
