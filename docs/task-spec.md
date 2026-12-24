# Task spec

Every task is described by a spec, passed to the `submit_task` MCP tool; the field names below are its exact argument names. Bridge validates it on submit and rejects it, with the reason, if anything is wrong. Usually your agent writes the spec for you (see [Skills](skills.md)); this page is the reference.

## Fields

| Field | Required | Meaning |
|---|:---:|---|
| `harness` | yes | The worker: `claude-code`, `cursor`, `pi` or `codex` |
| `description` | yes | What to do. The worker sees only this spec and the repo, not your conversation, so include the context it needs |
| `success_criteria` | yes | A list of checkable outcomes that define "done" |
| `verification` | yes | A list of shell commands, run in the worktree after the worker's rebase. The task succeeds only if **every** command exits 0 |
| `repo_path` | yes | Absolute path of the git repo to work on |
| `base_branch` | no | Where the work starts. Default: where you left off (the checked-out branch plus uncommitted and untracked files, as a snapshot). If set, the work starts from that branch's tip and nothing uncommitted is included |
| `target_branch` | no | The branch Bridge fast-forward merges into on success. Must already exist in `repo_path`. Default: `main` |
| `model` | no | Passed to the CLI as `--model`. For Pi, use `provider/model-id`. Left out, the CLI's own default is used (for Pi: `pi_model` in `~/.bridge/config.toml` if set, else your Pi default; for Codex: `codex_model`, else the `model` in your `~/.codex/config.toml`) |
| `timeout_s` | no | Wall-clock limit for the worker, in seconds. Default: 1800 (30 minutes, set in `~/.bridge/config.toml`) |
| `docs_path` | no | Absolute path of the folder for the worker's `DECISIONS.md` and `CHANGELOG.md`. Default: `~/.bridge/tasks/<task-id>/` |

Validation rules:

- `harness` is `claude-code`, `cursor`, `pi` or `codex`.
- `description`, `success_criteria` and `verification` aren't empty.
- Paths are absolute, and `repo_path` is a git repo.
- `target_branch` exists in `repo_path` (create it first if the result should go to a new branch).
- `timeout_s`, if given, is a positive number of seconds.

`success_criteria` and `verification` accept a single string too; it's treated as a one-item list.

## Writing a good spec

- **Criteria are checkable.** "`bridge --version` prints the version from `pyproject.toml`", not "versioning works".
- **Every criterion has a command.** If a criterion can't be checked by running `verification`, Bridge can't check it either. To check a file, use a command: `test -f docs/api.md`, `grep -q "def parse" src/app/parse.py`.
- **Commands run from the worktree root** and must be non-interactive. Use the repo's own tooling (`uv run pytest -q`, `npm test`, `make lint`).
- **Set `target_branch`** when you're working on a feature branch and want the result there instead of `main`.
- **Commit what the task depends on.** Only the worker's commits are merged, rebased onto `target_branch` without your uncommitted changes.
- **The worker must commit everything.** Bridge verifies only a clean worktree. If the worker leaves uncommitted changes, Bridge resumes it once to commit them; if the worktree is still dirty, the task fails.

## Examples

### Add a feature with tests

```json
{
  "harness": "cursor",
  "description": "Add a --json flag to the `export` command in src/cli/export.py that prints the exported records as a JSON array instead of the table. Follow the existing option style in src/cli/. Add tests next to the existing ones in tests/test_export.py.",
  "success_criteria": [
    "`my-app export --json` prints a valid JSON array of records",
    "Without --json the output is unchanged",
    "New tests cover both modes and the whole suite passes"
  ],
  "verification": [
    "uv run pytest -q",
    "uv run my-app export --json | python -c 'import json,sys; assert isinstance(json.load(sys.stdin), list)'"
  ],
  "repo_path": "/Users/me/code/my-app"
}
```

### Fix a bug on a feature branch, from a clean base

```json
{
  "harness": "claude-code",
  "description": "The date parser in lib/dates.ts rejects ISO-8601 timestamps with a 'Z' suffix. Fix it without changing the public API, and add a regression test.",
  "success_criteria": [
    "parseDate('2026-01-02T03:04:05Z') returns the right Date",
    "All existing tests still pass"
  ],
  "verification": ["npm test --silent"],
  "repo_path": "/Users/me/code/my-web-app",
  "base_branch": "feature/date-handling",
  "target_branch": "feature/date-handling",
  "timeout_s": 2700
}
```

### Docs-only change

```json
{
  "harness": "cursor",
  "description": "Write docs/configuration.md describing every key in config/defaults.toml, one section per key, with its default and an example.",
  "success_criteria": [
    "docs/configuration.md exists",
    "Every top-level key in config/defaults.toml is mentioned in it"
  ],
  "verification": [
    "test -f docs/configuration.md",
    "python scripts/check_config_docs.py"
  ],
  "repo_path": "/Users/me/code/my-service"
}
```
