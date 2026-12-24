# Architecture

This page covers how Bridge is built, how a task moves through it, and why the design holds up when you run many tasks at once or something breaks halfway through. [Concepts](concepts.md) covers the same ground from a user's point of view: task states, the git flow and the MCP tools.

## The big picture

Bridge is one local Python process. It listens on `127.0.0.1`, keeps every task in a SQLite file and starts one headless CLI process per task. Everything around the worker, such as the worktree, sandbox, verification and merge, is Bridge's own code. The harness-specific part is kept small.

```mermaid
flowchart TB
    subgraph callers["Callers"]
        direction LR
        CC["Claude Code"]
        CU["Cursor"]
        PI["Pi"]
        CX["Codex"]
        TUI["bridge tui · bridge open"]
        CLI["bridge wait · status<br>state-update"]
    end

    subgraph server["Bridge server · 127.0.0.1:7878 · one process"]
        direction TB
        subgraph front[" "]
            direction LR
            AUTH["/mcp<br>Origin + token"]
            DASH["/api · /ui<br>dashboard guard · SSE"]
        end
        SVC["TaskService<br>the one core API"]
        subgraph parts[" "]
            direction LR
            STORE[("SQLite<br>bridge.db")]
            AD["Adapters<br>claude · cursor<br>pi · codex"]
            VER["Verifier"]
            GIT["Git flow"]
        end
        AUTH --> SVC
        DASH --> SVC
        SVC --> STORE & AD & VER & GIT
    end

    subgraph sandbox["sandbox-exec · one per task"]
        direction LR
        W["Worker CLI<br>claude -p · agent -p<br>pi · codex exec"]
        WT["Worktree<br>branch bridge/&lt;id&gt;"]
        DOCS["Docs folder<br>DECISIONS · CHANGELOG"]
        W --> WT & DOCS
    end

    REPO[("Your repo · target branch")]

    CC & CU & PI & CX -- "MCP tools" --> AUTH
    TUI --> DASH
    CLI -- "SSE · state-update" --> DASH
    CLI -. "bridge status reads" .-> STORE
    AD -- "spawn · stream events" --> W
    VER -- "run checks" --> WT
    GIT -- "fast-forward merge" --> REPO
    W -. "report_issue" .-> AUTH

    classDef caller fill:#2563eb,stroke:#93c5fd,color:#fff,stroke-width:2px
    classDef core fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    classDef edge fill:#475569,stroke:#cbd5e1,color:#fff,stroke-width:2px
    classDef box fill:#ca8a04,stroke:#fde047,color:#fff,stroke-width:2px
    classDef repo fill:#16a34a,stroke:#86efac,color:#fff,stroke-width:2px
    classDef plain fill:none,stroke:none
    class CC,CU,PI,CX,TUI caller
    class SVC,AD,VER,GIT core
    class AUTH,DASH,STORE edge
    class W,WT,DOCS box
    class REPO repo
    class front,parts plain
```

| Part | Where | What it does |
|---|---|---|
| MCP endpoint | `bridge/server.py` | Streamable HTTP on `/mcp`, bound to loopback only. Checks the `Origin` header, then accepts either the bearer token in `~/.bridge/token` or, on its own, the worker token of an unfinished task in `X-Bridge-Task`, which gets worker rights only. Harnesses reach it through the `bridge mcp` stdio relay, which adds the right header. |
| `TaskService` | `bridge/runner.py` | The one core API: submit, wait, cancel, finish a stuck task by hand (`state_update`), report an issue, and the task lifecycle. The MCP tools, the `bridge` CLI and the dashboards are all thin clients of it. |
| Task store | `bridge/store.py` | SQLite, one row per task. Every state change is written before anyone is notified. |
| Adapters | `bridge/adapters/` | One per harness. Builds the command line, parses the CLI's event stream into common events, classifies how the process exited, and resumes a session. |
| Sandbox | `bridge/sandbox.py` | Writes the `sandbox-exec` profile for each task: read anything except Bridge's token and task database, write only the task's worktree, docs folder and the CLI's own state folders. |
| Harness config | `bridge/harness_config.py`, `bridge/protection.py` | A private CLI config per task, with prod protection in the form each CLI enforces: deny rules for Claude Code and Cursor, a guard extension for Pi, exec-policy rules and an MCP server allowlist for Codex. |
| Verifier | `bridge/verifier.py` | Runs the spec's verification commands in the worktree, under the same sandbox, with a time limit. |
| Git flow | `bridge/gitflow.py` | Snapshot, worktree, rebase check, fast-forward merge, cleanup. Never pushes. |
| Dashboard API and dashboards | `bridge/api.py`, `bridge/tui/`, `bridge/web/` | The `/api` routes behind the dashboards and the CLI: read-only views, cancel and state-update, and one server-sent events (SSE) stream of task changes. |
| CLI | `bridge/cli.py`, `bridge/waiting.py`, `bridge/status.py`, `bridge/state_update.py`, `bridge/update.py` | `bridge wait` follows the SSE stream until a task needs its caller. `bridge state-update` asks the server to finish a stuck task. `bridge status` reads the task database and docs files directly and changes nothing, so it works with the server down. `bridge update` upgrades the uv tool install, re-runs setup and restarts the server onto the new build (told apart by git commit, reported on `/health`) only when no task is unfinished. |

## A task from start to finish

The caller hands Bridge a task and then only waits. Bridge drives the rest: it prepares the worktree, runs the worker, checks the result itself and merges it.

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller
    participant BW as bridge wait
    participant S as Bridge
    participant DB as SQLite
    participant G as Git
    participant W as Worker

    C->>S: submit_task(spec)
    S->>G: repo + target branch exist?
    S->>DB: insert task, queued
    S-->>C: task_id, wait_command (at once)
    C->>BW: run in the background
    BW->>S: GET /api/events (SSE)
    note over C: the agent is idle:<br>nothing lands in its context

    rect rgba(59, 130, 246, 0.12)
    note over S,G: Prepare
    S->>G: snapshot checkout<br>refs/bridge/base/<id>
    S->>G: worktree add<br>-b bridge/<id>
    S->>S: sandbox profile,<br>CLI config, prompt
    end

    rect rgba(249, 115, 22, 0.12)
    note over S,W: Run
    S->>DB: running
    S->>W: spawn in sandbox-exec<br>(own process group)
    loop until it exits
        W->>W: edit, test, commit
        W->>W: append to docs
        W-->>S: JSON events
        S->>S: poll docs for BLOCKED
    end
    W->>W: rebase onto target
    W-->>S: exit
    S->>S: classify exit
    end

    rect rgba(34, 197, 94, 0.14)
    note over S,W: Verify and merge
    S->>DB: verifying
    S->>G: worktree clean?<br>rebased, no snapshot?
    S->>W: verification commands<br>(sandboxed)
    S->>DB: merging
    S->>G: merge --ff-only<br>into target
    S->>G: remove worktree,<br>branch, base ref
    S->>DB: succeeded + commit
    end

    S-->>BW: task event: succeeded
    BW-->>C: one line, exit 0<br>(wakes the agent)
```

A few things in this flow are deliberate:

- **`submit_task` returns at once.** The work runs in an `asyncio` task owned by the server, not inside the caller's tool call. Client tool-call limits (Cursor's is 60 s) can't cut a task short.
- **Waiting costs the caller nothing.** `submit_task` returns a `wait_command`, `bridge wait <task-id>`, which the agent runs as a background shell command. It follows the same SSE stream as the dashboards, and exits when the task finishes or needs the user, printing one line and an exit code for the outcome. Claude Code and the Cursor CLI wake the agent when a background command exits, so while the task runs no status replies land in the agent's context. If the stream drops, or the task isn't in it, `bridge wait` polls `get_task` every 5 seconds instead. It gives up only after 2 minutes without reaching the server, and picks up a rotated token without restarting.
- **`wait_task` is the fallback: a long poll capped at 50 s, with a short reply.** For callers that can't run a shell command. It wakes on an in-memory event that fires on every state change and returns as soon as the task finishes, or when the time is up. The reply is a short status, and with the caller's `cursor` an unchanged task is one line. If the caller drops the connection, nothing is lost: the state lives in SQLite and the next `wait_task` picks up where the last one stopped.
- **Progress comes from files, not chatter.** The worker appends dated entries to `DECISIONS.md` and `CHANGELOG.md`. Bridge streams new entries to the caller and the dashboards. A `BLOCKED — <reason>` entry stops the task as `needs_user`.

## Inside the runner: checks and the one resume

After the worker exits, Bridge does not take its word that the work is done. It checks the worktree, the branch and the verification commands itself. Each task gets **one** resume of the same worker session, used for whichever check fails first. That fixes the common slips, such as forgetting to commit or the target branch moving during the run, without letting a task loop forever.

```mermaid
flowchart TD
    A([Worker exited]) --> B{Clean exit?<br>adapter.classify_exit}
    B -- "login / quota" --> NU1[/needs_user/]
    B -- "crash / time limit" --> F1[/failed/]
    B -- yes --> C{Worktree clean?}
    C -- "no, resume unused" --> R1["Resume worker once:<br>commit your work"] --> C
    C -- "no, resume used" --> F2[/"failed: uncommitted changes"/]
    C -- yes --> D{Rebased onto target,<br>snapshot left out?}
    D -- "no, resume unused" --> R2["Resume worker once:<br>rebase again"] --> C
    D -- "no, resume used" --> NU2[/"needs_user: merge_conflict"/]
    D -- yes --> E{Every verification<br>command exits 0?}
    E -- no --> F3[/"failed: verification_failed"/]
    E -- yes --> M{git merge --ff-only}
    M -- ok --> S(["succeeded<br>worktree + branch removed"])
    M -- "refused, resume unused" --> R3["Resume worker once:<br>rebase onto the new target"] --> V2["Check + verify again<br>(no further resume)"] --> M2{ff merge}
    M2 -- ok --> S
    M2 -- refused --> NU2
    M -- "refused, resume used" --> NU2

    classDef good fill:#16a34a,stroke:#86efac,color:#fff,stroke-width:2px
    classDef bad fill:#dc2626,stroke:#fca5a5,color:#fff,stroke-width:2px
    classDef ask fill:#ca8a04,stroke:#fde047,color:#fff,stroke-width:2px
    classDef work fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    class S good
    class F1,F2,F3 bad
    class NU1,NU2 ask
    class R1,R2,R3,V2 work
```

Every exit from this chart ends in a terminal state with a structured error, so a caller always gets an answer it can act on: `failed` means fix the spec or code and resubmit, `needs_user` carries the exact `user_action` for a person.

## Why it scales

"Scale" for a local tool means two things: running many tasks at once without them stepping on each other, and adding new harnesses without touching the core.

### Many tasks at once: nothing is shared

```mermaid
flowchart TB
    S["TaskService<br/>(one asyncio loop)"]
    S --> T1 & T2 & T3
    subgraph T1["Task t-1 · Claude Code"]
        direction TB
        W1["worker process group"] --- WT1["worktree + branch bridge/t-1"]
        WT1 --- P1["sandbox profile + CLI config"]
    end
    subgraph T2["Task t-2 · Cursor"]
        direction TB
        W2["worker process group"] --- WT2["worktree + branch bridge/t-2"]
        WT2 --- P2["sandbox profile + CLI config"]
    end
    subgraph T3["Task t-3 · Pi"]
        direction TB
        W3["worker process group"] --- WT3["worktree + branch bridge/t-3"]
        WT3 --- P3["sandbox profile + CLI config"]
    end
    T1 & T2 & T3 -- "ff merge (compare-and-swap)" --> R[("target branch")]

    classDef core fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    classDef repo fill:#16a34a,stroke:#86efac,color:#fff,stroke-width:2px
    class S core
    class R repo
```

- **Isolation per task.** Each task has its own worktree, branch, docs folder, sandbox profile, per-task CLI config and process group. Two tasks can't write to each other's files: the sandbox only lets a worker write to its own worktree.
- **No locks on the hot path.** The server is a single `asyncio` loop. Workers are separate OS processes, so the loop only reads their output streams and waits. Blocking git calls run in threads (`asyncio.to_thread`). A dozen running tasks cost the server little: they're a dozen pipes and timers.
- **Merges are optimistic.** Tasks don't take turns on the target branch. Each merge is a fast-forward: `git merge --ff-only` in the checkout that has the branch, or `git update-ref <new> <old>` (an atomic compare-and-swap) when none does. If another task merged first, the fast-forward is refused, and the one resume asks the worker to rebase onto the new tip. Two tasks can never overwrite each other's commits.
- **No cap on parallel tasks.** The real limits sit outside Bridge: your machine's CPU and memory, and your CLI plans' usage limits. When a plan runs out, the task ends as `needs_user` / `quota` instead of failing silently.

### New harnesses: one seam

The task lifecycle, verification, merging, the store and the dashboards don't know which CLI is running. Everything harness-specific sits behind the `Adapter` interface in `bridge/adapters/base.py`, plus a few small, listed extension points.

```mermaid
flowchart TB
    subgraph core["Harness-agnostic core"]
        direction LR
        L["Lifecycle +<br>one resume"] ~~~ V["Verification"] ~~~ M["Git flow +<br>merge"] ~~~ ST["Store +<br>dashboards"]
    end
    subgraph seam["Adapter interface"]
        direction LR
        B1["build_argv"] ~~~ B2["parse_line"] ~~~ B3["check_event"] ~~~ B4["classify_exit"]
    end
    subgraph harnesses["One adapter per harness"]
        direction LR
        H1["claude.py"] ~~~ H2["cursor.py"] ~~~ H3["pi.py"] ~~~ H5["codex.py"] ~~~ H4["your harness"]
    end
    core --> seam --> harnesses

    classDef core fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    classDef seam fill:#2563eb,stroke:#93c5fd,color:#fff,stroke-width:2px
    classDef impl fill:#ca8a04,stroke:#fde047,color:#fff,stroke-width:2px
    classDef new fill:#475569,stroke:#cbd5e1,color:#fff,stroke-width:2px,stroke-dasharray: 5 5
    class L,V,M,ST core
    class B1,B2,B3,B4 seam
    class H1,H2,H3,H5 impl
    class H4 new
```

Around its adapter, a harness also brings its state folders in the sandbox profile, a per-task config with prod protection in a form it enforces, setup, doctor and uninstall steps, and a row in the `bridge-delegate` skill.

Pi was added this way: a new adapter, its sandbox folders, a guard extension for prod protection, and setup and doctor steps. The task lifecycle, verification and merging didn't change. The runner gained only Pi's launch settings (its config and session folders and the guard's policy file), and the dashboards gained a display name. Codex followed the same path: an adapter for `codex exec --json`, a per-task `CODEX_HOME`, exec-policy rules for prod protection, and setup and doctor steps. [Development](development.md#adding-a-harness) lists the steps.

## Why it's resilient

Bridge assumes every part can fail: the worker, the caller's connection, the server itself, git. The design aims for two guarantees. **Your work is never lost or overwritten**, and **every task ends in a terminal state that says what to do next**.

| What breaks | What Bridge does |
|---|---|
| The worker crashes, hangs or hits its time limit | The adapter classifies the exit. A login or quota error becomes `needs_user` with the fix; anything else becomes `failed` with the stderr tail. A time limit (`timeout_s`, default 30 min) kills the whole process group, SIGTERM then SIGKILL. |
| The worker claims success but didn't finish | Bridge's own checks: clean worktree, rebase check, then verification run independently. The worker's word doesn't count. |
| The worker gets stuck on something only you can fix | It calls `report_issue` with `blocking: true`, or writes a `BLOCKED` changelog entry. Bridge stops it within a second and ends the task as `needs_user`. |
| The target branch moves during the run | The fast-forward is refused. The one resume asks the worker to rebase, then Bridge checks and verifies again. If it still can't merge: `needs_user` / `merge_conflict`, branch kept. |
| The caller disconnects or its tool call times out | Nothing happens to the task. State lives in SQLite. `wait_task` resumes from there, and the long poll stays under every client's tool-call limit. |
| The Bridge server stops | On shutdown, pending `wait_task` calls return the current state, running tasks are marked `failed` / `crashed`, and their workers are killed. With `bridge setup`, launchd restarts the server (`KeepAlive`). |
| The server dies without shutting down cleanly | On start, Bridge finds tasks still marked active. It stops a leftover worker only if the stored pid is really that task's worker, then marks the task `failed` / `crashed`. No task stays "running" forever. |
| A worker hangs after its work is done | `bridge state-update` cancels its runner (killing the worker's process group) and starts a new one on the same prepared task that runs the usual checks: clean worktree (or `--commit`), rebase, verification, fast-forward merge. With no worker left to resume, any failure ends the task. |
| An unexpected bug in Bridge itself | `_run` catches everything: the worker is killed and the task ends as `failed` / `crashed` with the error, never left hanging. |
| A worker tries to escape its task | `sandbox-exec` denies writes outside its worktree and docs folder, and git writes outside its own branch. Prod protection denies risky commands and MCP tools. It can't read the Bridge token or the task database, so it only holds its own task's token, which lets it read its own task and report issues, nothing else. The Pi guard fails closed: a Pi worker never runs without it. |

What makes this work:

- **State first, then notify.** Every transition is written to SQLite before waiters or dashboards are woken. A crash can lose an in-flight transition, never a recorded one.
- **Terminal states are final.** `_set_state` and `_finish` refuse to move a task that has already ended. A cancel racing a merge, or a timeout racing a clean exit, can't flip a finished task back.
- **Bounded retries.** Exactly one resume per task, and `needs_user` is never retried automatically. A broken task fails fast and visibly instead of burning quota in a loop.
- **Nothing destructive by default.** Bridge reads your uncommitted work through a snapshot commit without touching your checkout. It changes your branch only by fast-forward, which git refuses if it would overwrite your local changes, and it never pushes. For any task that doesn't succeed it keeps the worktree, branch and base ref so you can inspect the work.
- **Bridge doesn't trust its own state blindly.** Before killing a pid left over from a previous run, it checks the process is that task's worker, since pids get reused.

## Limits, honestly

- **One machine, one process.** Bridge is a local tool for one person. It has no clustering, no remote workers and no queue across machines, by design: the server refuses to bind anywhere but loopback.
- **macOS only.** The write boundary is `sandbox-exec`.
- **A Bridge restart fails running tasks.** It doesn't resume them. Resubmitting is cheap, since the worktree and branch are kept, but the work in flight stops.
- **Parallelism is bounded by your plans.** Many workers at once use up CLI usage limits fast.

See [Safety & sandbox](safety.md) for the full security model and [Roadmap](roadmap.md) for what's planned.
