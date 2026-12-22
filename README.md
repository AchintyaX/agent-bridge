<p align="center"><img src="docs/assets/logo.svg" alt="agent-bridge logo" width="96"></p>

# agent-bridge

**Let Claude Code and Cursor delegate tasks to each other: sandboxed, verified, merged.**

agent-bridge (command: `bridge`) is a small local server. From Claude Code or Cursor you say *"delegate this to Cursor: …"* (or to Claude), and Bridge runs the other agent's headless CLI on it in its own git worktree, wrapped in a macOS `sandbox-exec` profile that limits where it can write. When the worker is done, Bridge runs your verification commands itself and, only if they all pass, fast-forward merges the worker's commits into your branch. It never pushes. If a person has to act (a login, a usage limit, a merge conflict), you get the exact fix instead of a silent failure.

> **Status:** v0.1, early. macOS only.

**[Documentation](https://achintyax.github.io/agent-bridge/)**: installation, concepts, task spec, safety & sandbox, troubleshooting, roadmap.

## Quickstart

Requires macOS, [`uv`](https://docs.astral.sh/uv/), and [Claude Code](https://docs.claude.com/en/docs/claude-code) and/or the [Cursor CLI](https://docs.cursor.com/en/cli/overview), installed and logged in.

```bash
uv tool install git+https://github.com/AchintyaX/agent-bridge.git
bridge setup
```

`bridge setup` starts the server in the background (on `127.0.0.1`), registers it as an MCP server in Claude Code and Cursor, installs the skills that teach both agents how to delegate, and runs `bridge doctor` to check everything. See [Installation](https://achintyax.github.io/agent-bridge/installation/).

## Use it

Ask in plain words, in either CLI:

> delegate this to Cursor: add a `--json` flag to the `export` command, with tests

Your agent writes a task with checkable success criteria and verification commands, submits it, and waits. Cursor works in `~/.bridge/worktrees/<task-id>`, commits, and rebases onto `main`. Bridge verifies and merges, and your agent reports back what changed. Ask *"how's the task going?"* or *"what did the worker do?"* any time.

Watch tasks live with `bridge tui` in a terminal or `bridge open` in your browser. See [Dashboards](https://achintyax.github.io/agent-bridge/dashboards/).

What a worker can and can't do: [Safety & sandbox](https://achintyax.github.io/agent-bridge/safety/).

## Development

```bash
uv sync --all-groups
uv run --frozen pytest -q
uvx ruff check bridge tests
```

See [Development](https://achintyax.github.io/agent-bridge/development/).

## License

[MIT](./LICENSE)
