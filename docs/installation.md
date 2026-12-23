# Installation

!!! note "Requirements"
    - **macOS** (the sandbox uses `sandbox-exec`) with `git`.
    - [`uv`](https://docs.astral.sh/uv/) to install the tool.
    - At least one agent CLI, installed and logged in: [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`), the [Cursor CLI](https://docs.cursor.com/en/cli/overview) (`agent`) [Pi](https://pi.dev) (`pi`, 1.11 or newer, with Node.js 22.19 or newer) or the [Codex CLI](https://github.com/openai/codex) (`codex`). You need at least two to delegate from one to another.

Bridge never installs the CLIs or logs in for you. It checks those things and tells you the exact fix.

## Install

```bash
uv tool install git+https://github.com/AchintyaX/agent-bridge.git
bridge setup
```

That's all. `bridge setup` needs no input and is safe to re-run. A re-run restarts the background server only if its launchd agent changed (for example after an upgrade moved the `bridge` binary) or it isn't running, because a restart stops every running task; otherwise the server is left running.

## What `bridge setup` does

| Step | What it does |
|---|---|
| 1. Home folder | Creates `~/.bridge/` with `config.toml` (port 7878, a 30-minute task time limit, optional default models), a random `token`, and `tasks/` and `worktrees/` folders |
| 2. Background server | Writes a launchd agent under `~/Library/LaunchAgents/` (starts at login, restarts on crash) and starts it, or restarts it if the agent changed. The server binds to loopback only and refuses any other `host` |
| 3. Claude Code | Adds a user-scope MCP server named `bridge` that runs `bridge mcp` (`claude mcp add-json --scope user bridge …`), below |
| 4. Cursor | Merges the same kind of `bridge` entry into `~/.cursor/mcp.json`. It backs the file up first and leaves your other entries alone |
| 5. Pi | Only if Pi is installed (`pi` on your `PATH` or a `~/.pi/agent` folder): merges a `bridge` entry into `~/.pi/agent/mcp.json` the same way |
| 5b. Codex | Only if `codex` is on your `PATH`: adds a `bridge` MCP server that runs `bridge mcp` with `codex mcp add bridge -- <bridge> mcp`, so Codex writes its own `~/.codex/config.toml` |
| 6. Token | Replaces the token if an older setup had written it into one of those files (or when you pass `--rotate-token`) |
| 7. Skills | Copies the [skill bundle](skills.md) to `~/.claude/skills/`, which Claude Code and Cursor read, to `~/.pi/agent/skills/` when Pi is installed, and to `~/.codex/skills/` when Codex is installed |
| 8. Check | Runs `bridge doctor` |

### How the MCP entries keep the token safe

Every `bridge` entry starts `bridge mcp`, a small relay that each harness talks to over stdio. The relay reads the token from `~/.bridge/token` for each request and passes the request on to the server. So **no harness config file holds the token**.

That matters because a worker is itself a Claude Code, Cursor or Pi session: it reads your harness configs to start. The worker sandbox stops it from reading `~/.bridge/token`, so a relay running inside a worker has no token. It sends only that task's own `BRIDGE_TASK_TOKEN`, which lets the worker report issues and read its own task, nothing else. In particular, a worker can't start or cancel tasks.

??? info "Cursor `mcp.json` entry"
    ```json
    {
      "mcpServers": {
        "bridge": {
          "command": "/Users/you/.local/bin/bridge",
          "args": ["mcp"],
          "env": { "BRIDGE_TASK_TOKEN": "${env:BRIDGE_TASK_TOKEN}" }
        }
      }
    }
    ```

    In your own sessions `BRIDGE_TASK_TOKEN` isn't set, and the relay ignores the unexpanded value. Claude Code's entry is the same, with `${BRIDGE_TASK_TOKEN:-}`.

??? info "Pi `mcp.json` entry"
    ```json
    {
      "mcpServers": {
        "bridge": {
          "command": "/Users/you/.local/bin/bridge",
          "args": ["mcp"],
          "exposure": "direct"
        }
      }
    }
    ```

    - `"exposure": "direct"` lists Bridge's tools to the model. Pi's default exposure hides them behind code execution.
    - There's no `BRIDGE_TASK_TOKEN`: Pi refuses to start a server whose config names an environment variable that isn't set, as it isn't in your own sessions. Pi workers get their own Bridge-written `mcp.json` that passes it.

### Replacing the token

`bridge setup --rotate-token` writes a new random token. The running server and every `bridge mcp` relay pick it up on their next request, so nothing needs restarting and running tasks carry on.

## Environment variables

The server runs under launchd, which **doesn't inherit your shell's environment** (`~/.zshrc` and friends aren't read). Workers inherit the server's environment, so anything they need from your shell isn't there by default. That includes every `${env:NAME}` you use in `cursor_worktree_mcp_servers`. Set such variables either in the agent's `EnvironmentVariables` in `~/Library/LaunchAgents/io.github.achintyax.agent-bridge.plist` (then run `launchctl kickstart -k gui/$(id -u)/io.github.achintyax.agent-bridge`; a later `bridge setup` rewrites the plist, so re-add them after it) or login-wide with `launchctl setenv NAME value` (lasts until you restart the Mac; restart the server afterwards the same way). `bridge setup` already sets `PATH` (including the folders of `claude`, `agent`, `pi`, `codex`, `node` and `git`) and `BRIDGE_HOME`.

## Check your setup: `bridge doctor`

`bridge doctor` makes no model calls and costs nothing. It prints a pass or fail per check, with a fix for each failure:

| Check | Fix it prints |
|---|---|
| macOS, `git` and `sandbox-exec` present | — |
| `claude` installed and logged in | run `claude`, then `/login` |
| `agent` installed and logged in | `agent login` |
| `pi` (optional): Node.js 22.19 or newer, and logged in to your default provider (`pi auth check`, which doesn't refresh or change your login). Missing Pi is only a warning | `pi auth login <provider>` |
| Pi is a tested version (1.11 or newer 1.x) | Warning only |
| `codex` (optional): installed and logged in (`codex login status`). Missing Codex is only a warning | `codex login` |
| At least one harness works (one is enough to start) | — |
| `ANTHROPIC_API_KEY` set in your shell | Warning only: Bridge removes it from workers' environments so they use your plan, not API billing |
| Server answers on `127.0.0.1:7878` and accepts the token (one started before a token change doesn't) | restart the server |
| Token: no harness config, or backup of one, holds the Bridge token | `bridge setup`, which rotates it |
| The `bridge` MCP entry is present in Claude Code, Cursor and (if installed) Pi and Codex; Pi's uses `"exposure": "direct"` and no task header | `bridge setup` |
| The skill bundle is installed and matches the Bridge version (for Pi and Codex too, when installed) | `bridge setup` |

## Use it

In Claude Code, Cursor or Pi, ask in plain words:

> delegate this to Cursor: add a `--json` flag to the `export` command, with tests

The `bridge-delegate` skill tells your agent how to write the task, submit it and wait. See [Concepts](concepts.md) for what happens next.

## Upgrade

```bash
bridge update
```

It upgrades the uv tool install, re-runs `bridge setup` with the new version (refreshing the skills and MCP entries, then running `bridge doctor`), and restarts the server onto it, but only when no task is unfinished, because a restart fails running tasks. If tasks are running it says so: run `bridge update` again once they're done, or `bridge update --force`. Then restart open Claude Code, Cursor, Pi and Codex sessions so they load the new skills. See [`bridge update`](commands.md#bridge-update).

If `bridge update` answers `invalid choice: 'update'`, your install predates it. Upgrade that once by hand, with no task running:

```bash
uv tool upgrade agent-bridge
bridge setup
launchctl kickstart -k gui/$(id -u)/io.github.achintyax.agent-bridge   # restart the server onto the new code
```

## Uninstall

```bash
bridge uninstall            # add --purge to also delete all of ~/.bridge
uv tool uninstall agent-bridge
```

`bridge uninstall` removes the launchd agent, the `bridge` MCP entries (Claude Code, Cursor, Pi, Codex) and Bridge's skills, and keeps `~/.bridge`. `--purge` deletes the **whole** `~/.bridge` folder: task history, config, token, logs, and any worktrees still kept in `~/.bridge/worktrees/` (remove or merge their branches first if you want that work; see [leftovers](concepts.md#leftovers-from-unfinished-tasks)).
