# Concepts

## Architecture

```
 caller harness ──(MCP tools)──▶  Bridge server (127.0.0.1:7878)
                                   ├─ Task store (specs + state)
                                   ├─ Runner ── adapters ──▶ claude -p  |  agent -p  |  pi --mode json  |  codex exec   (inside sandbox-exec)
                                   ├─ Docs watcher (tails docs_path → progress)
                                   ├─ Verifier (runs verification independently)
                                   └─ Merger (fast-forward into target_branch)
```

[Architecture](architecture.md) has the full control flow and the design reasons behind it.

- **Caller**: the agent you're talking to: Claude Code, Cursor, Pi or Codex. It talks to Bridge through MCP tools.
- **Worker**: a headless session of the target CLI that Bridge starts for one task: `claude -p` for Claude Code, the Cursor Agent CLI (`agent -p`) for Cursor, `pi --mode json` for Pi, `codex exec --json` for Codex. Each streams JSON events, which Bridge keeps as a debug log (for Pi, only the events that matter: Pi's own session file has the full transcript).
- **One core API.** Submitting, waiting, cancelling and reading tasks all go through one server API. The MCP tools and the `bridge` CLI are thin clients of it.
- **Adapters.** Each harness has one adapter that builds the command line, starts the process in the worktree, parses its event stream and handles cancel and resume. Adding a harness means adding an adapter.
- **Docs are the progress source.** Workers append to two files in the task's docs folder; Bridge reads progress from those, not from the model's chatter.
- **Verify independently.** After the worker exits, Bridge runs the task's verification commands itself. The worker's own claim of success doesn't count.

## MCP tools

| Tool | Input | Returns |
|---|---|---|
| `submit_task` | the [task spec](task-spec.md): `harness`, `description`, `success_criteria`, `verification`, `repo_path`, and optionally `base_branch`, `target_branch`, `docs_path`, `model`, `timeout_s` | `task_id`, `state`, a `wait_command` (the [`bridge wait`](commands.md#bridge-wait) command for this task), a `cursor` and a `next` hint, immediately |
| `wait_task` | `task_id`, `timeout_s` (default 45, capped at 50), `since` (the previous `cursor`), `view` (default `status`) | a short status: `state`, `elapsed`, `error`, `warnings`, a `verification` summary (only failing checks in detail), the titles of new docs entries (`new_entries`) and a new `cursor`. With `since`, an unchanged task gets a one-line answer. A long poll that returns well inside clients' tool-call time limits |
| `get_task` | `task_id`, `view` (default `report`) | `report`: state, repo, branch, worktree, docs folder, the full `error` and `verification_report`, `warnings`, `merged_commit`. `status` is the short form; `full` adds the task `spec`. Doesn't block |
| `list_tasks` | `state` (optional), `limit` (default 10) | every active task plus the `limit` most recent finished ones (or the newest `limit` in `state`), one short row each |
| `cancel_task` | `task_id` | the final status. Kills the worker's process group |
| `read_task_docs` | `task_id`, `file`: `DECISIONS` or `CHANGELOG` | the file's Markdown |
| `report_issue` | `kind`, `message`, `blocking`, `user_action` (optional) | ack. **Workers only**: how a worker flags a problem |

Workers (callers that send a valid per-task token) may call only `report_issue` and the read-only tools `get_task`, `wait_task` and `read_task_docs` on their own task. Bridge refuses everything else from a worker: `submit_task`, `list_tasks`, `cancel_task`, and reads of other tasks. See [Safety](safety.md#what-workers-can-call) for what this guard does and doesn't protect against.

A caller submits, then waits. The cheapest way is the [`bridge wait`](commands.md#bridge-wait) shell command run in the background: Claude Code and the Cursor CLI wake the agent when a background command exits, so the agent spends nothing while the task runs. Callers that can't do that call `wait_task` with the last `cursor` until the task reaches a terminal state. The [skills](skills.md) teach agents both.

### Why the replies are short

An agent waiting on a long task calls `wait_task` many times, and every reply lands in its conversation. So replies leave out the task spec (the caller wrote it), summarize verification as "n of m passed" with detail only for failing checks, and list new docs entries by title. The `cursor` records what the caller has already seen: the state, the docs entries per file and the warnings. Passed back as `since`, it turns an unchanged task into one line of about 130 characters, against about 7,500 for the full task. The cursor lives with the caller, so any number of agents can follow the same task without stealing each other's updates.

## Task lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: submit_task
    queued --> running: worktree + sandbox ready
    running --> verifying: worker exits cleanly
    verifying --> merging: every verification command exits 0
    merging --> succeeded: fast-forward merge
    verifying --> failed: a command fails
    running --> failed: stalled / crashed
    queued --> failed: setup failed
    running --> needs_user: login, quota, blocked
    merging --> needs_user: merge conflict
    queued --> cancelled: cancel_task
    running --> cancelled: cancel_task
    succeeded --> [*]
    failed --> [*]
    needs_user --> [*]
    cancelled --> [*]

    classDef wait fill:#2563eb,stroke:#93c5fd,color:#fff,stroke-width:2px
    classDef work fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    classDef good fill:#16a34a,stroke:#86efac,color:#fff,stroke-width:2px
    classDef bad fill:#dc2626,stroke:#fca5a5,color:#fff,stroke-width:2px
    classDef ask fill:#ca8a04,stroke:#fde047,color:#fff,stroke-width:2px
    classDef stop fill:#475569,stroke:#cbd5e1,color:#fff,stroke-width:2px
    class queued wait
    class running,verifying,merging work
    class succeeded good
    class failed bad
    class needs_user ask
    class cancelled stop
```

| State | Meaning |
|---|---|
| `queued` | Accepted; Bridge is preparing the worktree and sandbox |
| `running` | The worker is working |
| `verifying` | Worker done; Bridge is checking the rebase and running verification |
| `merging` | Verification passed; Bridge is fast-forwarding the target branch |
| `succeeded` | Merged locally. Worktree and branch removed |
| `failed` | The work was tried and didn't pass, or the worker couldn't run. Nothing merged |
| `needs_user` | A person has to act first. Carries a structured error with the exact `user_action` |
| `cancelled` | Stopped on request. Worktree and branch kept |

`cancelled` and `needs_user` can end a task from any non-terminal state.

### needs_user vs failed

`failed` means "tried, and it didn't work": fix the spec or the code, then resubmit. `needs_user` means "a person must do something first": a CLI login, a usage limit, a question the worker couldn't answer, a merge git refused. A `needs_user` task carries an error like this:

```json
{
  "state": "needs_user",
  "error": {
    "kind": "harness_auth",
    "harness": "cursor",
    "source": "adapter",
    "message": "Cursor CLI is not logged in.",
    "user_action": "Run `agent login` in a terminal, then resubmit the task.",
    "detail": "Error: Authentication required. Please run 'agent login' first…"
  }
}
```

The `wait_task` / `get_task` result opens with a plain sentence telling the calling agent to relay `user_action` to you. Callers never retry a `needs_user` task on their own. Every kind and its fix is in [Troubleshooting](troubleshooting.md).

Errors come from three places: **preflight** checks before the worker starts, the **adapter** watching the process (exit code, stderr, stream events), and the **worker** itself, which calls `report_issue` or writes a `BLOCKED — <reason>` changelog entry.

## The worker's notes

Each task has a docs folder, by default `~/.bridge/tasks/<task-id>/`, outside the repo so the history survives the worktree. The worker appends to two files and never rewrites earlier entries:

- `DECISIONS.md`: one entry per key decision: what it chose, the alternatives, and why.
- `CHANGELOG.md`: one entry per meaningful change, oldest first. The last entry records the worker's own verification run.

Every entry starts with `## <ISO-8601 timestamp> — <short title>`. `wait_task` streams new entries to the caller; `read_task_docs` returns a whole file.

## Git flow

Bridge works in a separate git worktree per task, starts from where you left off, and merges only the worker's own commits.

```mermaid
sequenceDiagram
    autonumber
    participant U as Your checkout
    participant B as Bridge
    participant W as Worker (worktree)
    rect rgba(59, 130, 246, 0.12)
    B->>U: snapshot branch + uncommitted files<br/>as refs/bridge/base/<id>
    B->>W: git worktree add ~/.bridge/worktrees/<id><br/>-b bridge/<id> <snapshot>
    end
    rect rgba(249, 115, 22, 0.12)
    W->>W: work, commit on bridge/<id>
    W->>W: git rebase --onto <target> refs/bridge/base/<id>
    W->>W: run verification
    end
    rect rgba(34, 197, 94, 0.14)
    B->>W: run verification again (independently)
    B->>U: git merge --ff-only bridge/<id> into <target>
    B->>B: delete worktree and branch
    end
```

1. **Check the target.** `target_branch` must already exist when you submit; otherwise `submit_task` rejects the task.
2. **Snapshot where you left off.** By default the work starts from the branch checked out in `repo_path` plus its uncommitted and untracked (not ignored) files, captured as one snapshot commit without touching your checkout. Bridge stores the starting point as `refs/bridge/base/<task-id>`. With `base_branch` set, the work starts from that branch's tip instead, with nothing uncommitted.
3. **Worktree.** `git worktree add ~/.bridge/worktrees/<task-id> -b bridge/<task-id> <base>`. The worker makes its changes there.
4. **Worker commits and rebases.** The worker commits on `bridge/<task-id>` with your repo's git identity and no AI attribution trailer. Before stopping it rebases its own commits onto `target_branch`, **leaving the snapshot out**: `git rebase --onto <target_branch> refs/bridge/base/<task-id>`. Your uncommitted work is never committed by Bridge.
5. **Verify.** Bridge checks that the worker committed everything (a clean worktree) and that the branch sits on `target_branch` without the snapshot, then runs each verification command in the worktree. If the worktree still has uncommitted changes, Bridge resumes the worker once with "commit your work"; if it's still dirty after that, the task fails.
6. **Fast-forward merge.** `git merge --ff-only` in whichever checkout has `target_branch` checked out. If none does, Bridge moves the ref after checking it's a fast-forward. Then it deletes the worktree and branch.

**Bridge never pushes.** Pushing stays your call.

If git refuses the merge (the target branch moved, or the worker changed a file you have uncommitted), Bridge resumes the worker once to rebase again. If it still can't merge, the task ends as `needs_user` / `merge_conflict` and the branch is kept. Nothing of yours is overwritten.

### Leftovers from unfinished tasks

Bridge removes the worktree and branch only after a successful merge. For `failed`, `cancelled` and `needs_user` tasks it keeps the worktree, the `bridge/<task-id>` branch and `refs/bridge/base/<task-id>` so you can inspect the work. For now, remove them by hand when you're done:

```bash
git -C <repo> worktree remove --force ~/.bridge/worktrees/<task-id>
git -C <repo> branch -D bridge/<task-id>
git -C <repo> update-ref -d refs/bridge/base/<task-id>
```

A `bridge gc` command to do this is on the [roadmap](roadmap.md).

!!! tip "Depending on uncommitted work"
    The worker sees your uncommitted files, but only its own commits are merged, rebased onto `target_branch`. If the task builds on changes you haven't committed, commit them first, or verification will likely fail after the rebase.

## Parallel tasks

Tasks can run in parallel with no cap. Each has its own worktree, branch and per-task CLI config, so nothing is shared between them. Workers draw on your CLI plan's usage limits, so many parallel workers use them up fast; when a limit runs out, the task ends as `needs_user` / `quota`.
