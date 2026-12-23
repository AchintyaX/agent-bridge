# Safety & sandbox

Workers run unattended with full tool autonomy, so Bridge's safety comes from a hard write boundary, a short list of actions blocked by default, and a few rules every launch follows. This page says what each layer covers and, just as important, what it doesn't.

!!! warning "v0.1"
    These protections are new. Until you've watched a few runs, don't delegate tasks that change production systems or push code, and don't treat the default protection as your only safeguard.

## The write boundary: `sandbox-exec`

Every worker, without exception, is started as `sandbox-exec -f <task profile> <cli> -p …`. The macOS kernel enforces the profile on the CLI **and on every process it starts** (shells, test runners, MCP servers it launches).

The profile lets the worker **read anything except Bridge's token and task database, and use the network**, but **write only to**:

- its worktree, `~/.bridge/worktrees/<task-id>`;
- its docs folder (default `~/.bridge/tasks/<task-id>/`);
- the git files a commit needs: the task's own admin folder `<repo>/.git/worktrees/<task-id>`, the shared `<repo>/.git/objects`, and **only its own branch's ref and reflog** (`bridge/<task-id>`). Trying to move `main` or any other branch fails with `cannot lock ref`;
- the per-user temp and cache folders, and `/dev`;
- `~/Library/Keychains`, so the CLIs can refresh their logins;
- `~/.cache/uv` and `~/.npm`, so `uv`- and `npx`-based MCP servers can start;
- any paths you list in `extra_write_paths` in `~/.bridge/config.toml`;
- the CLI's own state:
    - **Claude Code**: `~/.claude`, `~/.claude.json` (and its temporary siblings), and Claude Code's own temp folders under `/private/tmp`;
    - **Cursor**: `~/.cursor`, the task's Bridge-owned `CURSOR_CONFIG_DIR`, and the Cursor CLI's own `/private/tmp/cursor-agent-persist-<uid>` folder, which it creates whenever it resumes a session;
    - **Pi**: the task's own Pi config and session folders (under `~/.bridge/run/<task-id>/`), and in `~/.pi/agent` **only** `auth.json` and `mcp-auth.json` (and their lock folders), so logins can refresh. Nothing else under `~/.pi`.
    - **Codex**: the task's own `CODEX_HOME` (under `~/.bridge/run/<task-id>/codex-home`), where Codex keeps its sessions and logs, and in your Codex folder (`~/.codex`, or `$CODEX_HOME`) **only** `auth.json`, so a login can refresh. Nothing else under `~/.codex`.

!!! warning "Your agent settings are writable (Claude Code and Cursor)"
    Because `~/.claude` is writable for Claude Code workers (and `~/.cursor` for Cursor workers), a worker **could change your own settings, hooks, skills or MCP configuration, and the change would persist** after the task ends and apply to your interactive sessions. The CLIs need these folders to run, so they can't be locked yet. If you're unsure about a task, look over recent changes in those folders afterwards.

    Pi workers are tighter: each runs from a Bridge-built copy of your Pi config (`--agent-dir`), with only your login files shared, so a Pi worker can't change your Pi settings, extensions, skills or MCP servers. Codex workers are the same: each runs with its own `CODEX_HOME`, so a Codex worker can't change your `config.toml`, rules or MCP servers.

What a worker **can't** write: its own sandbox profile, its Claude Code settings file, and for Pi its guard policy and per-task Pi `settings.json` and `mcp.json`. Bridge keeps those outside every writable path and regenerates them before every launch, including resumes, so a worker can't loosen the rules for its next run. The worktree's own `.claude/` and `.cursor/` folders are write-locked too (except the few state folders the CLIs write at runtime, such as hook state and plans), so a worker can't loosen its own project-level agent settings. Workers also run with `gc.auto=0`, so git never repacks the shared object store.

Bridge relies on this wrapper rather than the CLIs' own sandbox options: in testing, a CLI's built-in sandbox flag didn't stop a headless session from writing outside its workspace, and Claude Code's built-in sandbox setting covers only its Bash tool.

!!! note "What the boundary doesn't cover"
    - **Reads are open, except Bridge's own secrets.** A worker can read any file your user can, including secrets in your home folder and your MCP configs. It can't read the Bridge token (`~/.bridge/token`) or Bridge's task database, which holds every task's worker token. No harness config holds the Bridge token (see [the MCP entries](installation.md#how-the-mcp-entries-keep-the-token-safe)), so a worker only ever has its own task's token.
    - **Network is open.** A worker can call any service your machine can reach. That includes `git push`: the sandbox doesn't stop it, only the prod protection below does.
    - **MCP tools act with your credentials.** A worker keeps your MCP servers and their logins, and what those servers do happens outside your machine, beyond any local sandbox. That's what the default protection below is for.
    - **Keychain is writable**, so token refresh works. A worker can change keychain items, though it can't read secrets it couldn't already read.

## Full tool autonomy

Workers don't stop to ask for approval, and Bridge doesn't curate per-task tool lists.

- **Claude Code** runs with `--permission-mode auto --permission-prompts none`: a classifier reviews each action and blocks risky ones. Bridge never uses `bypassPermissions`. If the session doesn't actually start in auto mode (for example an admin setting turned it off), Bridge stops it and the task ends as `needs_user` / `permission_mode_unavailable`.
- **Cursor** runs with `--auto-review`, plus a Bridge-owned, per-task `CURSOR_CONFIG_DIR`: a copy of your CLI config with `approvalMode: "allowlist"`, linked to the rest of `~/.cursor` so your MCP servers, logins and hooks keep working. Without its own config folder, your personal approval mode could silently override `--auto-review`.
- **Pi** has no approval system or classifier: it runs every tool call. Bridge starts it with `--no-approve`, so the repo's `.pi/` folder (extensions, settings, MCP servers) is never loaded, and with only two extensions: Pi's built-in MCP support and Bridge's guard (below). Your own Pi extensions and packages aren't loaded either. Your MCP servers, model and skills are kept; repo skills in `.agents/skills` and `.pi/skills` are passed in explicitly, since skills are instructions, not code.
- **Codex** runs `codex exec` with approvals off (`approval_policy = "never"`) and **Codex's own sandbox off** (`--sandbox danger-full-access`). That's because the worker already runs inside Bridge's `sandbox-exec` profile, and macOS can't nest a second Seatbelt sandbox inside it: Codex's `workspace-write` mode would make every command fail. Bridge's profile is the write boundary, as for the other harnesses. `CODEX_HOME` points at a Bridge-built, per-task folder: a copy of your `config.toml` with those two settings forced, `profile` and `notify` dropped (a profile could switch approvals back on), and links to your login, skills, prompts and global `AGENTS.md`.

## Default prod protection

Every launch carries a default deny list, in two layers for Claude Code:

- **Claude Code**: deterministic `permissions.deny` rules (`git push`, merging or approving pull / merge requests, mutating `kubectl` / `helm` commands), which block a matching tool call before the classifier is even asked, **plus** `autoMode.hard_deny` rules for the classifier, which also catch the same actions phrased differently (MCP tools, scripts, aliases). Both are passed through `--settings`, and hard-deny rules hold even when the task text asks for the action.
- **Cursor**: `permissions.deny` patterns in the per-task config copy: prod-mutating MCP tools, PR / MR merge and approve tools, `git push`, and `Shell(...)` rules for mutating `kubectl` / `helm` commands.
- **Pi**: Bridge's guard extension, which checks every tool call before it runs. Bridge compiles Claude Code's `permissions.deny` rules and your `cursor_deny` patterns into a per-task policy file, and the guard blocks:
    - `bash` commands that match a rule, checked per segment: the command is split on shell operators, and wrappers such as `env`, `timeout` or `VAR=value` prefixes are stripped first;
    - MCP tools whose name matches a rule;
    - `write` and `edit` outside the worktree, the docs folder, the temp folder and `extra_write_paths`.

    A blocked call returns a `Bridge: …` reason to the model, which carries on without it. The guard is loaded last, so it sees each call after any other extension could have changed it. It **fails closed**: if the policy file is missing, unreadable or malformed, every tool call is blocked. It also proves it loaded: before the model starts, Bridge checks the guard's marker and the policy's hash, and stops the task as `needs_user` / `permission_mode_unavailable` if either is missing or wrong.

- **Codex**: two layers in the per-task `CODEX_HOME`, rewritten before every launch and read-only to the worker:
    - an exec-policy file, `rules/bridge.rules`, with `prefix_rule(..., decision = "forbidden")` rules for `git push`, merging or approving PRs / MRs with `gh` / `glab`, and mutating `kubectl` / `helm` verbs. Your own `~/.codex/rules/*.rules` still apply;
    - **MCP servers off by default.** Codex can't deny MCP tools by pattern (only by exact name, per server), so while prod protection is on, every MCP server from your `config.toml` is set to `enabled = false` in a Codex worker, except those you name in `codex_allowed_mcp_servers` and Bridge's own. An allowed server's tools aren't filtered: allow only servers that can't touch production, or list their mutating tools under that server's `disabled_tools` in your own `config.toml` (the worker's copy keeps it).

If the protection can't be applied, the worker isn't started and the task fails.

!!! note "Limits of name-based rules"
    - Deny rules match a **tool's name** (or a shell command's text). A tool whose action is an *argument*, such as a generic "run this API request" or "execute command" MCP tool, can't be matched by name, so the deny list can't stop it; only Claude's classifier rules might.
    - Cursor's rules can't look at tool arguments, so they block every mutating Kubernetes / Helm MCP tool, not just production ones.
    - `git push` is not stopped by the sandbox (the network is open). Only these rules stand in its way.
    - **Pi has no classifier behind its rules.** The guard matches command text, and `bash` runs arbitrary code: a command built at run time (in a script file, from variables, encoded) isn't recognized. For Pi workers the `sandbox-exec` boundary is the real limit; the guard catches the direct forms. Pi workers also inherit `shellCommandPrefix` and `shellPath` from your Pi settings, and the server's environment (such as `BASH_ENV`); an alias or function defined there could hide a command from the guard. Bridge sets none of these.
    - **Codex's rules are prefixes.** A rule matches a command whose words start with its pattern, so `git -C dir push` or `gh pr review 12 --approve` don't match it. Like Pi, Codex has no classifier behind them: the `sandbox-exec` boundary is the real limit. Check that your Codex version applies `forbidden` rules (`codex execpolicy check`) before relying on them.

The patterns are generic. Check them against the tool names of the MCP servers you actually use, and extend them in `~/.bridge/config.toml` (`claude_hard_deny`, `cursor_deny`; the Pi guard enforces `cursor_deny` too).

### The one opt-out

```toml
# ~/.bridge/config.toml
prod_protection = false
```

This config flag is the **only** way to turn the protection off. Task text can't, because task text is written by the delegating agent, not by you.

## What workers can call

Each worker gets a per-task `BRIDGE_TASK_TOKEN`, sent to Bridge in its MCP headers (`X-Bridge-Task`). When a call carries a worker token, Bridge allows only:

- `report_issue`, to flag a problem;
- `get_task`, `wait_task` and `read_task_docs` **for that worker's own task**.

Everything else is refused: `submit_task` (so delegation is at most one level deep: no worker can spawn workers), `cancel_task`, `list_tasks`, and reads of any other task.

!!! note "A cooperative guard, not a security boundary"
    A worker never holds the Bridge bearer token: no harness config contains it, and the sandbox denies reading `~/.bridge/token` and the task database. So the only credential a worker has is its own task's token, which gets worker rights and stops working once the task finishes. This is not a hard boundary, though. A worker runs as your user with open network access, so it could, for example, drive a program outside the sandbox that does hold your credentials. Bridge is a single-user tool on your own machine; the guard keeps agents from recursing or interfering by accident, and the token's absence makes doing it on purpose much harder.

## Commits and attribution

- Workers commit with **your repo's git identity** and **no AI attribution trailer**. Bridge turns attribution off in the Claude Code and Cursor settings (Claude Code `--settings` `attribution`, Cursor `attributeCommitsToAgent` / `attributePRsToAgent` set to `false`), because a rule in the repo isn't enough: the Cursor CLI adds its trailer below the model. Pi adds no trailer.
- Workers commit only on their own branch and never push. Bridge merges only after its own verification passes, fast-forward only, and **never pushes**.
- If your repo's root `CLAUDE.md` / `AGENTS.md` isn't committed, it won't be in the worktree, so Bridge adds its text to the worker's prompt. It doesn't copy the file into the worktree, where it could get committed.

## Billing

Bridge removes `ANTHROPIC_API_KEY` from Claude Code and Cursor worker environments, so Claude Code workers use your Claude plan instead of switching to API billing. Workers share your plan's usage limits with your interactive sessions; running many in parallel uses them up quickly.

Pi workers use your Pi login and default model (or `pi_model`, or the task's `model`), billed however that provider bills you; with an API provider that's per token. Pi workers keep `ANTHROPIC_API_KEY`, since Pi's Anthropic provider may need it.

## The server

The Bridge server binds to loopback only: `bridge serve` refuses to start if `host` in `~/.bridge/config.toml` is anything other than `127.0.0.1`, `::1` or `localhost`. Every request needs either the bearer token from `~/.bridge/token` (your sessions, through `bridge mcp`, and the dashboards) or the worker token of a task that hasn't finished (that worker, with worker rights only). Anything else gets a `401` with a JSON body saying to re-run `bridge setup`; Bridge doesn't use OAuth, so it sends no `WWW-Authenticate` challenge that could send a client looking for a login page. The server also checks the `Origin` header, so a web page in your browser can't drive it.
