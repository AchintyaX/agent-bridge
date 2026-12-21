# Installation

!!! note "Requirements"
    - **macOS** (the sandbox uses `sandbox-exec`) with `git`.
    - [`uv`](https://docs.astral.sh/uv/) to install the tool.
    - At least one of the two CLIs, installed and logged in: [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`) or the [Cursor CLI](https://docs.cursor.com/en/cli/overview) (`agent`). Both are needed to delegate in both directions.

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
| 3. Claude Code | Adds a user-scope MCP server named `bridge` (`claude mcp add --scope user --transport http bridge http://127.0.0.1:7878/mcp …`) with two headers, below |
| 4. Cursor | Merges a `bridge` entry into `~/.cursor/mcp.json` with the same headers. It backs the file up first and leaves your other entries alone |
| 5. Skills | Copies the [skill bundle](skills.md) to `~/.claude/skills/`, which both CLIs read |
| 6. Check | Runs `bridge doctor` |

The two headers:

- `Authorization: Bearer <token>` proves the caller is on this machine and was set up by `bridge setup`.
- `X-Bridge-Task` is empty for you. For a worker it carries that task's `BRIDGE_TASK_TOKEN`, which is how Bridge refuses delegation from workers.

??? info "Cursor `mcp.json` entry"
    Bridge writes the entry with `url` only, no `type`:

    ```json
    {
      "mcpServers": {
        "bridge": {
          "url": "http://127.0.0.1:7878/mcp",
          "headers": {
            "Authorization": "Bearer <token>",
            "X-Bridge-Task": "${env:BRIDGE_TASK_TOKEN}"
          }
        }
      }
    }
    ```

    Some Cursor CLI versions silently drop the whole file when an entry uses `"type": "streamable-http"`, so avoid that if you edit it by hand.

## Environment variables

The server runs under launchd, which **doesn't inherit your shell's environment** (`~/.zshrc` and friends aren't read). Workers inherit the server's environment, so anything they need from your shell isn't there by default. That includes every `${env:NAME}` you use in `cursor_worktree_mcp_servers`. Set such variables either in the agent's `EnvironmentVariables` in `~/Library/LaunchAgents/io.github.achintyax.agent-bridge.plist` (then run `launchctl kickstart -k gui/$(id -u)/io.github.achintyax.agent-bridge`; a later `bridge setup` rewrites the plist, so re-add them after it) or login-wide with `launchctl setenv NAME value` (lasts until you restart the Mac; restart the server afterwards the same way). `bridge setup` already sets `PATH` (including the folders of `claude`, `agent` and `git`) and `BRIDGE_HOME`.

## Check your setup: `bridge doctor`

`bridge doctor` makes no model calls and costs nothing. It prints a pass or fail per check, with a fix for each failure:

| Check | Fix it prints |
|---|---|
| macOS, `git` and `sandbox-exec` present | — |
| `claude` installed and logged in | run `claude`, then `/login` |
| `agent` installed and logged in | `agent login` |
| At least one of the two works (one harness is enough to start) | — |
| `ANTHROPIC_API_KEY` set in your shell | Warning only: Bridge removes it from workers' environments so they use your plan, not API billing |
| Server answers on `127.0.0.1:7878` | restart the server |
| The `bridge` MCP entry is present in Claude Code and Cursor | `bridge setup` |
| The skill bundle is installed and matches the Bridge version | `bridge setup` |

## Use it

In Claude Code or Cursor, ask in plain words:

> delegate this to Cursor: add a `--json` flag to the `export` command, with tests

The `bridge-delegate` skill tells your agent how to write the task, submit it and wait. See [Concepts](concepts.md) for what happens next.

## Upgrade

```bash
uv tool upgrade agent-bridge
bridge setup   # re-run so the installed skills match the new version
```

## Uninstall

```bash
bridge uninstall            # add --purge to also delete all of ~/.bridge
uv tool uninstall agent-bridge
```

`bridge uninstall` removes the launchd agent, both MCP entries and Bridge's skills, and keeps `~/.bridge`. `--purge` deletes the **whole** `~/.bridge` folder: task history, config, token, logs, and any worktrees still kept in `~/.bridge/worktrees/` (remove or merge their branches first if you want that work; see [leftovers](concepts.md#leftovers-from-unfinished-tasks)).
