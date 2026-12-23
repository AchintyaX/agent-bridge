# Commands

Everything Bridge does goes through one command, `bridge`. Most of it runs on its own: `bridge setup` once, then your agents delegate through MCP. These are the commands you, or an agent waiting on a task, run by hand.

| Command | When to use it |
|---|---|
| [`bridge setup`](#bridge-setup) | Once after installing, and after every upgrade. Safe to re-run |
| [`bridge doctor`](#bridge-doctor) | Something doesn't work: it checks every piece and says how to fix what's wrong |
| [`bridge wait <task-id>`](#bridge-wait) | Right after delegating: the agent runs it in the background and is woken when the task needs it |
| [`bridge status`](#bridge-status) | What's running? |
| [`bridge tui`](#dashboards) / [`bridge open`](#dashboards) | Watch tasks live in the terminal or the browser |
| [`bridge uninstall`](#bridge-uninstall) | Remove Bridge's server, MCP entries and skills |

Two more run without you: `bridge serve` is the server launchd keeps running, and `bridge mcp` is the MCP server each harness starts (see [how it keeps the token safe](installation.md#how-the-mcp-entries-keep-the-token-safe)).

## bridge setup

Installs or refreshes everything: the home folder, the background server, the `bridge` MCP entries for Claude Code, Cursor and Pi, and the skills. Then it runs `bridge doctor`. See [Installation](installation.md#what-bridge-setup-does) for each step.

| Option | Effect |
|---|---|
| `--no-start` | Write the launchd agent but don't start the server |
| `--rotate-token` | Replace the Bridge token with a new one. The server and every open session pick it up on their next request |

## bridge doctor

Checks, without calling any model: macOS and `sandbox-exec`, each harness's CLI and login, that the server answers and accepts the token, that no harness config holds the token, the three MCP entries and the skills. It exits non-zero when something you need is broken, and prints the fix next to each failed check.

## bridge wait

```bash
bridge wait <task-id> [--until terminal|milestone] [--after N] [--timeout SECONDS] [--json]
```

Blocks until a delegated task finishes or needs you, prints **one line**, and exits with a code that says what happened. It's built for the agent that delegated the task:

- **Claude Code** runs it with the Bash tool in the background (`run_in_background`), and is woken when it exits.
- **The Cursor CLI** runs it as a background shell command, and starts a new turn when it finishes.
- **Pi** has no background commands, so it runs it in the foreground.

Waiting this way costs the agent nothing while the task runs. The alternative, calling `wait_task` every 45 seconds, puts a reply into the conversation every time. The `bridge-delegate` skill tells agents to do this, and `submit_task` returns the exact command as `wait_command`.

| Exit code | Meaning | The line says |
|---|---|---|
| `0` | succeeded | how long it took, the merged commit, the check count |
| `1` | failed | the error, which checks failed, the branch where the work is kept |
| `2` | usage error | (argparse's message), or you ran it inside a Bridge worker |
| `3` | needs you | opens with the sentence for you, including the exact fix |
| `4` | cancelled | how long it ran |
| `5` | milestone (only with `--until milestone`) | the new docs entry, and the command that keeps waiting |
| `6` | stopped waiting (`--timeout`, default 2 hours) | the latest entry, and the command that keeps waiting |
| `7` | can't reach Bridge, can't read `~/.bridge/token` (a sandboxed shell), or the token was refused | what to check (`bridge doctor`); from a sandboxed shell, use `wait_task` |
| `8` | no such task | |

Options:

- `--until milestone` also wakes the agent when new `CHANGELOG.md` or `DECISIONS.md` entries appear, for agents that want to relay progress. The line names every entry since the last wake (several can arrive together), and ends with the command to keep waiting, with `--after N` filled in so no entry is missed between runs.
- `--timeout SECONDS` gives up after that long (default 7200; `0` waits forever).
- `--json` prints `{"task_id", "exit_code", "summary", "status"}` instead of the line. On exits `0`, `1`, `3`, `4`, `5` and `6`, `status` has the fields of `wait_task`'s short status (state, elapsed, error, warnings, verification summary, merged commit), without its `cursor` and `next`; it's `null` on `7` and `8`. Usage errors (exit `2`) print a message on stderr, not JSON.

`bridge wait` follows the dashboards' event stream, so it reacts within a second. When the stream isn't available (the server is restarting, or already has its maximum of 32 streams open) it checks the task every 5 seconds instead. A server restart fails running tasks, which ends the wait with exit `1`; if the server stays unreachable for two minutes, it exits with `7`. A token rotation (`bridge setup --rotate-token`) while it waits is picked up. Exit `1` only ever means the task failed: when `bridge wait` itself can't reach the server, can't read the token or hits an error of its own, it exits with `7`, never `1`.

## bridge status

```bash
bridge status [--all]
```

Lists active tasks: id, harness, state, age and description. `--all` includes finished ones.

## Dashboards

`bridge tui` opens the terminal dashboard; `bridge open [task-id]` opens the web dashboard in your browser, signed in. See [Dashboards](dashboards.md).

## bridge uninstall

Removes the launchd agent, the `bridge` MCP entries and Bridge's skills, and keeps `~/.bridge`. `--purge` also deletes `~/.bridge`. See [Installation](installation.md#uninstall).
