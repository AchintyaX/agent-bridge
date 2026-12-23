# AGENTS.md

Guidance for any coding agent (Claude Code, Cursor, Pi, or a headless session Bridge itself spawned) working in this repository.

## What Bridge is

Bridge is a local server that lets one coding harness hand a task to another and get it done. A caller (Claude Code, Cursor or Pi) submits a **task spec**. Bridge starts a **headless session** of the target harness, limits it to a sandbox folder, tracks its progress through the docs it writes, checks the result against the success criteria, and reports back to the caller.

Supported harnesses:
- **Claude Code**: headless through `claude -p` (`--output-format stream-json --verbose`, `--permission-mode auto --permission-prompts none`, `--add-dir`, `--resume <session-id>`). Never `bypassPermissions`. Classifier rules go through `--settings`, since project settings can't set them. The same `--settings` also sets `"attribution": {"commit": "", "pr": ""}`, so commits carry no AI trailer. Claude reads both `CLAUDE.md` and `AGENTS.md`. Use `autoMode.hard_deny` for things that must not happen (e.g. prod mutations through MCP). `soft_deny` is overridden when the task text explicitly asks for the action. If `init.permissionMode` isn't `auto`, fail the task as `needs_user`.
- **Cursor**: headless through the Cursor Agent CLI (`cursor-agent` / `agent`, `-p`, `--output-format stream-json`, `--auto-review` (default; fallback `--yolo`), `--trust`, `--approve-mcps`, `--model`). Always set `CURSOR_CONFIG_DIR` to a Bridge-owned per-task folder: a copy of `cli-config.json` with `approvalMode: "allowlist"` and `attribution.attributeCommitsToAgent` / `attributePRsToAgent` set to `false` (the CLI injects `--trailer "Co-authored-by: …"` into `git commit` itself, whatever the repo's instructions say), plus symlinks to the rest of `~/.cursor` so MCP servers, OAuth logins and hooks keep working. Without it, the user's `~/.cursor/cli-config.json` `approvalMode` silently overrides `--auto-review`. Its `permissions.deny` carries Bridge's default list of prod-mutating MCP tools, because auto-review allows an explicit prod write. Cursor stores MCP OAuth per workspace path, so link `~/.cursor/projects/<worktree-slug>/mcp-auth.json` to the source repo's (a symlink, not a copy). The MCP **server list** does not follow `CURSOR_CONFIG_DIR`: it comes from `~/.cursor/mcp.json` and `<ws>/.cursor/mcp.json`. `--auto-review` and `--yolo` can't be combined. A call auto-review rejects shows up in the stream as `tool_call/started` with no `completed`. The flags and binary name change between releases. Check `--help` on the installed version before you code against them. On every `--resume` the CLI creates `/tmp/cursor-agent-persist-<uid>` (a fixed path; `TMPDIR` is ignored), so Cursor profiles allow that one folder; without it, a rebase retry crashes with `EPERM`.
- **Pi** (`@earendil-works/pi-coding-agent` 1.11+): headless through `pi --mode json` with a Bridge-owned `--agent-dir` (built per task from `~/.pi/agent`: settings copied without packages/extensions, `auth.json`/`skills`/`bin` linked, `models-store.json` **copied** because Pi locks it, a Bridge-written `mcp.json`) and `--session-dir`, a Bridge-chosen `--session-id` (the same id resumes), `--no-approve` (repo `.pi/` is never trusted) and `-ne -e builtin:mcp`. Repo skills go in with `--skill <wt>/.agents/skills`. Pi has no permission system: prod protection for Pi is Bridge's guard extension (`bridge/pi/bridge-guard.ts`, shipped in the package, loaded last with `-e <guard> --bridge-policy <run>/pi-policy.json`). The guard holds no rules: `protection.compile_pi_policy` compiles Claude's `permissions.deny` plus the configured `cursor_deny` into the policy file, which the runner rewrites before every launch and the sandbox protects (a rule it can't translate fails setup). The guard blocks matching `bash` commands (per segment: split on shell operators and quotes, wrappers like `env`/`timeout` and `VAR=` prefixes stripped, case-insensitive) and MCP tool names (`mcp__<server>__<tool>`), and limits `write`/`edit` to the worktree, `docs_path`, the temp dir and `extra_write_paths`. A blocked call returns a `Bridge: …` reason and the model carries on. It fails closed: a missing, unreadable or malformed policy blocks every tool call, and a missing guard file fails setup. It proves it loaded with a `bridge-guard` entry (policy SHA-256) before `agent_start`; a missing marker, `loaded:false`, a different hash, or Pi failing to load the guard stops the task as `needs_user` / `permission_mode_unavailable`. It also records provider HTTP errors (`bridge-provider-status`) for error classification. Guard tests: `tests/pi/bridge-guard.test.mjs` (`node --test`, run by `tests/test_pi_guard.py`; skipped without Node ≥ 22.18). Bash stays arbitrary code, so the sandbox remains the boundary. JSON mode exits 0 even when the model fails, so the adapter derives the result from `agent_settled` and the last `stopReason`, keeping per-run state (`for_run()`). Its `log_line()` keeps `worker.jsonl` to what matters (no streaming deltas or repeated messages; Pi's own session file has the full transcript). Pi refuses to start an MCP server whose config names an unset variable, so only the worker's own `mcp.json` passes `BRIDGE_TASK_TOKEN` to `bridge mcp`. As a caller, Pi gets a `bridge` entry in `~/.pi/agent/mcp.json` from `bridge setup` (`bridge mcp`, `exposure: "direct"`; Pi's default exposure hides the tools) and the skill bundle in `~/.pi/agent/skills/` (Pi doesn't read `~/.claude/skills`). Pi is optional: setup skips it when neither `pi` nor `~/.pi/agent` exists, and doctor only warns when it's missing. Doctor checks the version (tested `>=1.11,<2`, outside is a warning), Node ≥ 22.19, and the provider login with `pi auth check --no-refresh` (never writes `~/.pi/agent`). A caller that names no harness: Claude Code → `cursor`, Cursor → `claude-code`, Pi → `claude-code`; `pi` only when named.

Two front ends show running tasks and how far each has got:
- **TUI**: a terminal dashboard.
- **GUI**: a web dashboard served on a local port (bind to `127.0.0.1` only).

Both show the same activity feed (`/api/tasks/<id>/activity`): messages, tool calls, failed tools with their reason (successful completions fold into the call's line), `notice` lines (provider retries, the Pi guard's status) and the result.

## Status

v0.1, Python 3.12+ managed with `uv` (package `agent-bridge`, command `bridge`). The server, runner, the Claude Code and Cursor adapters, the Pi adapter and its guard extension, sandbox, git flow, verifier, `bridge setup` / `doctor` / `uninstall`, the skill bundle, the dashboard API (`bridge/api.py`), the Textual TUI (`bridge/tui/`, `bridge tui`) and the static web GUI (`bridge/web/`, `bridge open`) are built. Commands:

- Install dev deps: `uv sync --all-groups`
- All tests: `uv run --frozen pytest -q`; one test: `uv run --frozen pytest tests/test_x.py::test_name -q`
- Lint: `uvx ruff check bridge tests`
- Docs preview: `uv run --frozen --group docs mkdocs serve` (CI runs `mkdocs build --strict`)
- Run: `bridge serve` (foreground server), `bridge setup` (launchd agent, MCP entries, skills), `bridge update` (upgrade the uv tool install, re-run setup, restart the server when idle), `bridge doctor`, `bridge status`, `bridge wait <id>`, `bridge state-update <id>`, `bridge tui`, `bridge open`. All are described in `docs/commands.md`

This is a public GitHub repo (`AchintyaX/agent-bridge`) with docs on GitHub Pages (mkdocs-material under `docs/`, deployed by `.github/workflows/docs.yml`). Private research notes (e.g. `spec-docs.md`) may exist in a local checkout: they are git-ignored, never committed, and their internal names, URLs and repo names must never be copied into public files. `bridge setup` installs Bridge's skill bundle into `~/.claude/skills/`, which Claude Code and Cursor read, and into `~/.pi/agent/skills/` when Pi is installed. v1 builds only the v1 must-have checks (M1–M13); don't build the deferred ones until asked.

## Intended architecture

```
 caller harness ──(MCP tools / CLI / HTTP)──▶  Bridge server
                                                ├─ Task store (specs + state)
                                                ├─ Runner ── adapters ──▶ claude -p  |  cursor-agent -p
                                                ├─ Docs watcher (tails docs_path → progress events)
                                                ├─ Verifier (runs verification independently)
                                                └─ Event stream ──▶ TUI, Web GUI (localhost)
```

- **One core, three ways in.** Task submission, status and cancellation live in one server API. The MCP server (how Claude Code, Cursor and Pi delegate natively), the CLI, the TUI and the GUI are thin clients of that API. Don't put task logic in a front end.
- **Harness adapters.** Each harness gets one adapter behind a shared interface. The adapter builds the command line, starts the process with `cwd = sandbox_path`, parses that harness's stream-json output into Bridge's common event type, and handles cancel and resume. Adding a harness should mean adding one adapter and nothing else.
- **Docs are the progress source.** The dashboards read progress from the files in `docs_path` (see the contract below), plus process liveness and exit status. They don't scrape model output for it. Raw stream output is kept as a log for debugging only.
- **Verify independently.** A worker saying it's done is not success. After the session exits, the Verifier runs the spec's verification steps itself and decides `succeeded` or `failed`.
- **No delegation from workers.** Each worker gets a per-task token (`BRIDGE_TASK_TOKEN`). Bridge refuses `submit_task` from any worker token, so the max depth is 1. Workers may still call `report_issue`.
- **Workers never hold the bearer token.** Every harness's `bridge` MCP entry runs `bridge mcp` (`bridge/mcp_relay.py`), a stdio relay that reads `~/.bridge/token` per request, so no harness config holds the token. The worker sandbox denies reading `paths.secret_files()` (the token and the task DB with its worker tokens), so a worker's relay sends only its own `X-Bridge-Task`, which `/mcp` accepts on its own with worker rights. Never write the bearer token into a file a worker can read. The server re-reads the token file when it changes (`bridge setup --rotate-token`); setup rotates it when it replaces an older entry that held it.
- **Sandbox is advisory unless enforced.** Workers run with full tool autonomy (Claude auto mode, Cursor auto-review, Pi with no approvals at all behind Bridge's guard); Bridge doesn't curate per-task tool lists. The write boundary is the `sandbox-exec` profile Bridge wraps each worker in. Setting `cwd` alone limits only what a well-behaved agent does; it is not isolation. Never describe a worker as confined in code or docs unless the `sandbox-exec` wrapper is actually applied.

## Task spec

Every task carries these fields. Validate them when the task is submitted.

| Field | Meaning |
|---|---|
| `harness` | Target: `claude-code`, `cursor` or `pi` |
| `description` | What to do |
| `success_criteria` | What "done" means, stated as checkable outcomes |
| `verification` | How to check it: commands to run and/or files to inspect |
| `repo_path` | The git repo to work on. Bridge creates a **worktree per task** at `~/.bridge/worktrees/<task-id>` on branch `bridge/<task-id>`, and the worker writes only there (`sandbox_path` = the worktree) |
| `base_branch` | Optional. Where the work starts. Default: **where the user left off**, meaning the branch checked out in `repo_path` plus its uncommitted and untracked (not ignored) files, captured as one snapshot commit. If given, the work starts from that branch's tip and nothing uncommitted is included |
| `target_branch` | Optional. The branch Bridge merges into when the task succeeds. Default: `main` |
| `model` | Optional. Passed as `--model` to the CLI. Left out, the CLI's own default is used |
| `docs_path` | Optional. Default `~/.bridge/tasks/<task-id>/`. The folder the worker writes decisions and changelog to |

Paths must be absolute. `repo_path` must be a git repo. Bridge grants the worker write access to the worktree, `docs_path`, `<repo>/.git/worktrees/<task-id>`, `<repo>/.git/objects`, and only its own branch's ref and reflog (Claude also gets `--add-dir <docs_path>`). Workers run with `gc.auto=0`. If the source repo's root `CLAUDE.md` / `AGENTS.md` isn't committed, it won't be in the worktree, so Bridge adds its text to the worker's prompt. Bridge doesn't copy it into the worktree, where it could get committed.

**Git flow.** Bridge stores where the work started as `refs/bridge/base/<task-id>`. That's the snapshot commit, or plain HEAD if nothing was uncommitted, or the tip of `base_branch` if one was given. Only the worker's own commits are ever merged. The worker commits to `bridge/<task-id>` and never pushes. Before it stops, the worker rebases its own commits onto `target_branch`, **leaving the snapshot out**: `git rebase --onto <target_branch> refs/bridge/base/<task-id>`. The user's uncommitted work therefore never gets committed by Bridge. Bridge then verifies, and merges with `git merge --ff-only` in whichever checkout has `target_branch` checked out. If no checkout has it, Bridge moves the ref after checking the merge is a fast-forward. Bridge never pushes. If git refuses the merge (the target moved, or the worker changed a file the user has uncommitted), Bridge resumes the worker once to rebase again, then fails the task as `needs_user` / `merge_conflict`. After a successful merge, Bridge deletes the worktree and branch. **Workers can't delegate:** Bridge refuses `submit_task` calls that carry a worker token (max depth 1); workers may still call `report_issue`.

Task states: `queued → running → verifying → merging → succeeded | failed`, plus two more terminal states reachable from any non-terminal one: `cancelled`, and `needs_user` (a person must act first, for example log in to a CLI or MCP server).

A `needs_user` task carries a structured `error` (`kind`, `harness`, `source`, `message`, `user_action`, `detail`). Errors come from three places: preflight checks before the worker starts, the adapter (exit code, stderr, stream events), and the worker's own `report_issue` call. The `wait_task`/`get_task` result must open with a plain sentence telling the calling agent to relay `user_action` to the user. Callers must not retry `needs_user` tasks on their own. See "Worker errors reach the caller" in `spec-docs.md`.

## Worker contract (for headless sessions Bridge spawns)

If Bridge started you to do a task, follow these rules:

1. Only write inside your worktree and `docs_path`. Commit your work on the current branch (`bridge/<task-id>`) with the repo's own git identity and no AI attribution lines. Don't create other branches. Never push, and don't try to delegate to another harness.
2. In `docs_path`, append to these two files and never rewrite earlier entries:
   - `DECISIONS.md`: one entry per key decision: what you chose, the alternatives, and why.
   - `CHANGELOG.md`: one entry per meaningful change or milestone, oldest first.
   Start each entry with a heading in this form, so the dashboards can parse it:
   `## <ISO-8601 timestamp> — <short title>`
3. Before stopping, rebase onto the target: `git rebase --onto <target_branch> refs/bridge/base/<task-id>`. Resolve any conflicts yourself. Then run the spec's verification steps on the rebased tree. Record the result as the last `CHANGELOG.md` entry, and say plainly whether each success criterion is met. Bridge will verify again on its own.
4. If you're blocked by something only the user can fix (a login, missing access, a contradiction in the spec), call the Bridge MCP tool `report_issue` with `blocking: true`, a short `message`, and the exact `user_action`. Also write a `CHANGELOG.md` entry titled `BLOCKED — <reason>`, then stop. For problems that aren't blocking, call `report_issue` with `blocking: false` and carry on. Don't guess at requirements outside the spec.

Keep this entry format and these file names stable: the docs watcher, the TUI and the GUI all depend on them. If they must change, update all three in the same change.
