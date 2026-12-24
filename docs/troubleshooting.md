# Troubleshooting

Start with `bridge doctor`: it checks the CLIs, logins, server and MCP entries for free and prints a fix for every failure.

When a task doesn't succeed, `get_task` returns a structured `error` with a `kind`, a `message`, a `detail` (for process failures, the last lines of stderr) and, for `needs_user`, the exact `user_action`. The raw worker stream is kept in `~/.bridge/run/<task-id>/worker.jsonl` for debugging.

## needs_user: you have to act first

A `needs_user` task stopped because only a person can unblock it. Your agent relays `user_action` and doesn't retry. Do the fix, then ask your agent to resubmit.

| Kind | What happened | Fix |
|---|---|---|
| `harness_auth` | The worker CLI isn't logged in, or its login expired | Cursor: `agent login`. Claude Code: run `claude`, then `/login`. Pi: `pi auth login <provider>` (`bridge doctor` names the provider). Codex: `codex login`. Then resubmit |
| `quota` | Your plan's usage limit ran out mid-task, or (Pi, Codex) the model provider ran out of credit or kept rate-limiting after Pi's retries | Wait for the limit to reset (the message usually says when), or raise your plan's limits or top up the provider's credit, then resubmit. Fewer parallel tasks help |
| `permission_mode_unavailable` | Claude Code didn't start in auto mode, so it would have stopped for approvals nobody can give. For Pi: Bridge's guard extension didn't load, or didn't load the policy Bridge wrote, so Bridge stopped the worker before the model ran | Claude Code: check that auto mode is available on your Claude plan and not disabled by a managed or admin setting, then resubmit, or delegate to Cursor. Pi: run `bridge doctor` and check Pi is a tested version (1.11 or newer 1.x), then resubmit |
| `worker_blocked` | The worker hit something only you can fix (a missing login to an MCP server, no access to a resource, a contradiction in the spec) and stopped. Its `BLOCKED — <reason>` changelog entry explains | Do what `user_action` says: log in, grant access, or fix the spec. Then resubmit |
| `merge_conflict` | Git refused the fast-forward merge even after Bridge had the worker rebase once: the target branch moved again, or the worker changed a file you have uncommitted | The branch `bridge/<task-id>` is kept. Commit or stash your changes to the conflicting files, then merge or rebase the branch yourself, or resubmit |

## failed: the work didn't pass

A `failed` task was tried and didn't make it. Nothing was merged. Fix the cause and resubmit; your agent's `bridge-review` skill can explain the details.

| Kind | What happened | Fix |
|---|---|---|
| `stalled` | The worker hit the wall-clock limit (`timeout_s`, default 30 minutes) and Bridge killed it | Split the task, or resubmit with a larger `timeout_s`. Raise the default with `default_timeout_s` in `~/.bridge/config.toml` |
| `crashed` | The worker exited with an error, or without a final result, for a reason Bridge doesn't recognize as a login or limit problem | Read `error.detail` (last 20 lines of stderr) and the worker log. Check the CLI works on its own: `claude -p "say hi"`, `agent -p "say hi"` or `pi -p "say hi"`. Then resubmit |
| `setup_failed` | Bridge couldn't prepare the task: the worktree, the sandbox profile or the per-task CLI config. Usually a git problem: a stale worktree, a branch name in use, a missing `base_branch` | Read `error.message` for git's error. `git worktree prune` clears stale worktrees. Check `base_branch` exists. Then resubmit |
| `marked_failed` | You (or your agent) ended the task with `bridge state-update --to failed`; `error.message` is the reason given | Nothing to fix in Bridge. Resubmit when the reason is dealt with |
| `verification_failed` | The worker finished, but at least one verification command exited non-zero when Bridge ran it, or the worker left uncommitted changes in its worktree even after Bridge resumed it once to commit them | `verification_report` shows each command's output. Either the work is incomplete (resubmit with a sharper description) or a command is wrong (fix the spec). If the work depends on your uncommitted changes, commit them first: only the worker's commits are rebased onto the target |

## Other problems

**`submit_task` is rejected.** The spec failed validation; the error names the field. Common causes: a relative path, `repo_path` not a git repo, empty `verification`, a `target_branch` that doesn't exist yet.

**`submit_task` is refused for a worker.** The call came from inside a Bridge worker (`BRIDGE_TASK_TOKEN` is set). Workers can't delegate; this is by design. Workers are also refused `list_tasks`, `cancel_task` and reads of other tasks.

**`401` / "invalid Bridge token — re-run `bridge setup`" / "no valid token".** The request reached the server without a token it accepts. Usually the session still has an older `bridge` entry that held the token, which `bridge setup` has since replaced or rotated. Run `bridge setup`, then restart the CLI session. If `bridge doctor` says the server "doesn't accept the token", the server was started before a token change and is an older version that reads the token only at startup: run `bridge update` to get the current version and restart the server onto it, or restart it with `launchctl kickstart -k gui/$(id -u)/io.github.achintyax.agent-bridge` (either fails running tasks; `bridge update` waits for them unless you pass `--force`).

**A worker can't find an environment variable or tool.** The server runs under launchd and doesn't see your shell's environment. See [Environment variables](installation.md#environment-variables).

**Old worktrees and `bridge/<task-id>` branches pile up.** Bridge keeps them for failed, cancelled and `needs_user` tasks. See [leftovers](concepts.md#leftovers-from-unfinished-tasks) for how to remove them.

**The agent doesn't see the Bridge tools.** Run `bridge doctor`. If the MCP entry is missing, run `bridge setup`, then restart the CLI session so it reloads its MCP servers. In Pi, `pi mcp list` shows whether `bridge` connected; the entry must use `"exposure": "direct"`, or Pi hides the tools from the model. In Codex, `codex mcp list` shows the `bridge` entry.

**A Codex worker can't use one of your MCP servers.** While prod protection is on, Codex workers get every MCP server from your `config.toml` switched off except Bridge's own, because Codex can't deny MCP tools by pattern. Name the servers a worker may use in `codex_allowed_mcp_servers` in `~/.bridge/config.toml`, and allow only servers that can't touch production (see [Safety](safety.md#default-prod-protection)).

**A Pi worker's tool call says `Bridge: … blocked`.** Bridge's guard stopped it (see [Safety](safety.md#default-prod-protection)). The worker sees the reason and carries on without that action. The reason names the rule that matched. The guard enforces Bridge's built-in deny list plus `cursor_deny` from `~/.bridge/config.toml`; if a `cursor_deny` pattern blocks something you need, change it there. Otherwise rephrase the task so the action isn't needed.

**A task seems stuck.** Run `bridge status`: it flags a running task whose worker has written no output and no docs entry for 10 minutes. Look at its activity feed with `bridge open <task-id>` before deciding: a long test run or a slow model can be quiet that long, while a worker waiting on something that never comes (a prompt it can't answer, a hung command) stays quiet until its `timeout_s`. If it's really stuck but its commits look complete, `bridge state-update <task-id>` stops it, verifies the work and merges it only if every check passes. Otherwise end it with `bridge state-update <task-id> --to failed --reason "..."` or `--to cancelled`. See [`bridge state-update`](commands.md#bridge-state-update).

**Server not answering on `127.0.0.1:7878`.** `bridge doctor` prints how to restart it. If another program uses port 7878, change `port` in `~/.bridge/config.toml` and re-run `bridge setup` so every MCP entry points at the new port.
