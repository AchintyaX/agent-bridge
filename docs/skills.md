# Skills

The MCP tools tell an agent *what* it can call. The skill bundle tells it **when** delegating makes sense and **how** to do it well: writing a checkable spec, waiting correctly, and relaying blockers instead of retrying.

`bridge setup` copies three skills from the package (`bridge/skills/`) into `~/.claude/skills/`. That folder covers Claude Code and Cursor: both read user skills from there. Pi and Codex don't, so the same skills also go into `~/.pi/agent/skills/` when Pi is installed and `~/.codex/skills/` when Codex is. `bridge setup` overwrites only Bridge's own skill folders, `bridge uninstall` removes them, and `bridge doctor` checks they match the installed version.

| Skill | Triggers on | What it teaches |
|---|---|---|
| `bridge-delegate` | "delegate this to Cursor / Claude / Pi / Codex", "hand this off", "run this in parallel" | When delegating helps. Which harness: the one you named, otherwise Claude Code hands to Cursor, Cursor to Claude Code, and Pi and Codex to Claude Code; Pi and Codex are workers only when you name them. Writing the spec: a clear description, **checkable** success criteria, runnable verification commands, and `base_branch`, `target_branch`, `docs_path`, `model`, `timeout_s` only when needed. Calling `submit_task`, then waiting without polling: `bridge wait <task_id>` as a background shell command (Claude Code and Cursor wake the agent when it exits; Pi and Codex run it in the foreground), with `wait_task` and its cursor as the fallback. Then relaying the result |
| `bridge-status` | "how's the task going", "what's running", "is it stuck", "cancel the task" | `list_tasks` (optionally `state`) and `get_task`, or `bridge status` from a shell, which also flags a task that looks stuck. `bridge wait` to wait for a task without polling. On `needs_user`: relay `user_action` to you word for word and never retry automatically. `cancel_task` when asked, and `bridge state-update` only when you ask for it |
| `bridge-review` | a task finished, "what did the worker do", "why did it fail" | Reading `DECISIONS.md` and `CHANGELOG.md` with `read_task_docs`, showing what was merged into the target branch with `git log` / `git diff`, and explaining which verification command failed and why |

## Workers skip them

Workers load user skills too, so they see these. Every skill opens with:

> If the env var `BRIDGE_TASK_TOKEN` is set, you are a Bridge worker: don't delegate.

Bridge sets `BRIDGE_TASK_TOKEN` in every worker's environment, and refuses `submit_task` from a worker token anyway, so delegation depth is capped at one. The note just saves the worker a wasted call.

## Example session

> **You:** delegate this to Cursor: add rate limiting to the `/login` endpoint, 5 attempts per minute per IP, with tests
>
> **Claude Code** *(bridge-delegate)*: submits a task with `harness: "cursor"`, criteria such as "the 6th attempt within a minute gets HTTP 429", and `verification: ["uv run pytest -q tests/test_login.py"]`, then waits, relaying progress as the worker writes changelog entries.
>
> **Claude Code** *(bridge-review)*: "Done and merged into `main` (not pushed). Two commits: …. Cursor chose a sliding window over a fixed one because …."

If Cursor isn't logged in, the task ends as `needs_user` and you get the fix verbatim instead: *"Run `agent login` in a terminal, then resubmit the task."*
