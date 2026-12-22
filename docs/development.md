# Development

Requires **Python 3.12+**, [`uv`](https://docs.astral.sh/uv/) and macOS (for the sandbox).

## Setup

```bash
git clone https://github.com/AchintyaX/agent-bridge.git
cd agent-bridge
uv sync --all-groups
```

## Tests

```bash
uv run --frozen pytest -q                                 # everything
uv run --frozen pytest tests/test_x.py::test_name -q      # one test
uv run --frozen pytest -k "needs_user" -q                 # by name
uvx ruff check bridge tests                               # lint
```

Set `BRIDGE_HOME` to point Bridge at a scratch home folder instead of `~/.bridge`; the tests do this.

The Pi guard's own tests (`tests/pi/bridge-guard.test.mjs`) run under `node --test`, started by `tests/test_pi_guard.py`; they're skipped without Node.js 22.18 or newer.

## Run the server from a checkout

```bash
uv run bridge serve      # foreground, on 127.0.0.1:7878
```

Stop the background server first if it's running, or set a different `port` in the config of your scratch `BRIDGE_HOME`.

## Docs

The site is built with [MkDocs Material](https://squidfunk.github.io/mkdocs-material/) from `docs/` and `mkdocs.yml`.

```bash
uv run --frozen --group docs mkdocs serve           # live preview at http://127.0.0.1:8000
uv run --frozen --group docs mkdocs build --strict  # what CI runs
```

Pushes to `main` that touch `docs/**` or `mkdocs.yml` deploy the site to GitHub Pages through `.github/workflows/docs.yml`.

## Repository layout

| Path | What's there |
|---|---|
| `bridge/models.py` | Task spec, task states, error kinds: the shared types |
| `bridge/runner.py` | `TaskService`, the one core API (submit, wait, cancel, the task lifecycle) |
| `bridge/server.py` | MCP over Streamable HTTP on `127.0.0.1` |
| `bridge/adapters/` | One adapter per harness (`claude.py`, `cursor.py`, `pi.py`) behind `base.py` |
| `bridge/pi/` | `bridge-guard.ts`, the Pi extension that enforces prod protection for Pi workers (no build step, no imports) |
| `bridge/sandbox.py` | The `sandbox-exec` profile and worker environment |
| `bridge/gitflow.py` | Snapshot, worktree, rebase check, fast-forward merge |
| `bridge/verifier.py` | Runs the spec's verification commands |
| `bridge/docswatch.py` | Parses `DECISIONS.md` / `CHANGELOG.md` entries |
| `bridge/harness_config.py`, `bridge/protection.py` | Per-task CLI settings and the default prod protection |
| `bridge/install.py`, `bridge/doctor.py`, `bridge/cli.py` | `bridge setup`, `bridge doctor`, the `bridge` command |
| `bridge/skills/` | The skill bundle `bridge setup` installs |
| `AGENTS.md` | Guidance for coding agents working on this repo, including the worker contract |

## Adding a harness

Write one adapter in `bridge/adapters/` that builds the command line, parses the CLI's event stream into Bridge's common event type, classifies its exit, and handles cancel and resume. The task lifecycle, verification and merging don't change. Around the adapter, a harness usually also needs:

- its value in `Harness` (`bridge/models.py`) and the `submit_task` enum;
- its own state folders in the sandbox profile (`bridge/sandbox.py`);
- a per-task config and the prod protection in a form it enforces (`bridge/harness_config.py`, `bridge/protection.py`);
- a setup step, doctor checks and uninstall (`bridge/install.py`, `bridge/doctor.py`), and a row in the `bridge-delegate` skill.

Check the CLI's `--help` on the installed version first: headless flags change between releases.

## Contributing

Issues and PRs are welcome. Please [open an issue](https://github.com/AchintyaX/agent-bridge/issues) first for larger changes, such as a new harness, so we can agree on the approach.
