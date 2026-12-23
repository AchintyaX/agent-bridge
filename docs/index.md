---
title: agent-bridge
hide:
  - navigation
  - toc
---

<div class="ab-hero" markdown>

![agent-bridge logo](assets/logo.svg)

# agent-bridge

<p class="ab-tagline">Let Claude Code, Cursor, Pi and Codex hand work to each other, and get it back verified and merged.</p>

[Get started](installation.md){ .md-button .md-button--primary }
[View on GitHub](https://github.com/AchintyaX/agent-bridge){ .md-button }

</div>

```bash
uv tool install git+https://github.com/AchintyaX/agent-bridge.git
bridge setup
```

<div class="ab-features" markdown>
<div markdown>**Native delegation**<p>Every agent talks to Bridge over MCP.</p></div>
<div markdown>**Isolated**<p>A git worktree and branch per task.</p></div>
<div markdown>**Contained**<p>Every worker runs under <code>sandbox-exec</code>.</p></div>
<div markdown>**Verified**<p>Bridge runs your checks before it merges.</p></div>
</div>

## Watch every task

Follow each delegated task live from your terminal or your browser: its state, the worker's notes, what needs you, and what it's doing right now. See [Dashboards](dashboards.md).

=== "Web: `bridge open`"

    ![Web dashboard in light mode: the task list with queued, running, needs-you, succeeded and failed tasks, and a running task's progress timeline and spec](assets/screenshots/gui-light.jpg){ loading=lazy }

=== "Web, dark mode"

    ![Web dashboard in dark mode showing a task that needs you, with the action to take and a copy button](assets/screenshots/gui-dark.jpg){ loading=lazy }

=== "Terminal: `bridge tui`"

    ![Terminal dashboard listing tasks with coloured states, harness, title, repo, age and latest note](assets/screenshots/tui-tasks.svg){ loading=lazy }

=== "Terminal: task detail"

    ![Terminal dashboard detail view with a running task's spec, progress notes and live worker activity](assets/screenshots/tui-detail.svg){ loading=lazy }

## What it is

agent-bridge (command: `bridge`) is a small local server. One coding agent, the **caller**, submits a task. Bridge starts a headless session of another agent, the **worker**, in its own git worktree, wrapped in a macOS `sandbox-exec` profile that limits where it can write. It follows the worker's progress through the notes the worker writes, runs your verification commands itself, and fast-forward merges the result into your branch. It never pushes.

!!! warning "Early software: v0.1, macOS only"
    agent-bridge is at v0.1. The sandbox relies on macOS `sandbox-exec`, so macOS is the only supported platform for now. Expect rough edges, and read [Safety & sandbox](safety.md) before you delegate anything that touches shared systems.

## Why

You're in Claude Code and want Cursor to take a side task, or the other way round, or you want [Pi](https://pi.dev) on it, without babysitting a second window. Doing it by hand means copy-pasting context, watching the other agent, checking its work, and merging it. Bridge does that loop for you:

- **Native delegation.** Claude Code, Cursor, Pi and Codex all talk to Bridge over MCP. You just say *"delegate this to Cursor: …"*.
- **Isolated.** Each task gets its own git worktree and branch, so parallel tasks don't collide with you or each other.
- **Contained.** Every worker runs inside a `sandbox-exec` profile: it can read anything except Bridge's own token and task database, but in your repo it can write only its worktree, its notes folder and its own git branch. (It can also write a few places the CLIs need, such as their own settings folders; see [Safety](safety.md).)
- **Verified.** A worker saying "done" isn't success. Bridge runs the task's verification commands on its own and merges only if they all pass.
- **Honest about blockers.** If a person has to act (log in, wait out a usage limit, resolve a conflict), the task ends as `needs_user` with the exact fix, and your agent relays it to you.

## How it fits together

```mermaid
flowchart LR
    subgraph You
        C["Caller<br/>Claude Code, Cursor, Pi or Codex"]
    end
    subgraph B["Bridge server (127.0.0.1)"]
        S[Task store]
        R[Runner + adapters]
        D[Docs watcher]
        V[Verifier]
        M[Merger]
    end
    subgraph W["sandbox-exec"]
        X["Worker<br/>claude -p / agent -p / pi --mode json / codex exec<br/>in ~/.bridge/worktrees/&lt;id&gt;"]
    end
    C -- "MCP: submit_task, wait_task" --> S
    S --> R --> X
    X -- "DECISIONS.md, CHANGELOG.md" --> D
    X -- "commits on bridge/&lt;id&gt;" --> V
    V -- "all commands exit 0" --> M
    M -- "git merge --ff-only" --> T[(your target branch)]
    D -- "progress" --> C

    classDef caller fill:#2563eb,stroke:#93c5fd,color:#fff,stroke-width:2px
    classDef core fill:#7c3aed,stroke:#c4b5fd,color:#fff,stroke-width:2px
    classDef worker fill:#ea580c,stroke:#fdba74,color:#fff,stroke-width:2px
    classDef check fill:#16a34a,stroke:#86efac,color:#fff,stroke-width:2px
    classDef target fill:#db2777,stroke:#f9a8d4,color:#fff,stroke-width:2px
    class C caller
    class S,R,D core
    class X worker
    class V,M check
    class T target
    style You fill:#3b82f61a,stroke:#3b82f6
    style B fill:#8b5cf61a,stroke:#8b5cf6
    style W fill:#f973161a,stroke:#f97316
```

## Where next

- [Installation](installation.md): two commands.
- [Concepts](concepts.md): task states, the MCP tools and the git flow.
- [Architecture](architecture.md): how a task flows through Bridge, and why the design scales and recovers from failures.
- [Task spec](task-spec.md): the fields a task carries, with examples.
- [Skills](skills.md): what `bridge setup` teaches your agents.
- [Safety & sandbox](safety.md): what workers can and can't do.
- [Troubleshooting](troubleshooting.md): every error kind and its fix.
