"""TaskService: the one core API. MCP server, CLI and dashboards are thin clients of it.

Lifecycle: submit (M1) -> queued -> prepare (M2 worktree, M3/M13 sandbox + harness config)
-> running (spawn wrapped CLI in its own process group; M5 via adapter.check_event; M7 timeout;
M8 BLOCKED in CHANGELOG.md; M9 adapter.classify_exit) -> verifying (M11 rebase check, M10
verification) -> merging (M12) -> succeeded; resume the worker once for a rebase retry; else
needs_user/failed with ErrorInfo. Parallel tasks allowed (M4), no cap.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import signal
import subprocess
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bridge import gitflow, harness_config, install, paths, prompt, sandbox, verifier
from bridge import store as store_mod
from bridge.adapters import get_adapter
from bridge.adapters.base import Adapter, LaunchSpec
from bridge.adapters.pi import GUARD_PATH as PI_GUARD_PATH
from bridge.config import Config
from bridge.docswatch import DocsWatcher
from bridge.models import DocsEntry, ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState
from bridge.protection import DEFAULT_CLAUDE_PERMISSION_DENY
from bridge.store import TaskStore

log = logging.getLogger(__name__)

_ACTIVE_STATES = (TaskState.QUEUED, TaskState.RUNNING, TaskState.VERIFYING, TaskState.MERGING)
_STDERR_TAIL_BYTES = 8192
_WORKTREE_MCP = ".cursor/mcp.json"  # W3 file Bridge writes into Cursor worktrees; never to be committed
_STATUS_LINES_SHOWN = 20
# Repo skill folders a Pi worker loads with --skill (repo .pi/ itself stays untrusted).
_PI_REPO_SKILL_DIRS = (".agents/skills", ".pi/skills")


class SubmitError(Exception):
    """Spec rejected (M1) or caller not allowed (M6). str(e) is shown to the caller."""


class StateUpdateError(Exception):
    """state_update refused: the message says why and what to do instead. Nothing was changed."""


STATE_UPDATE_TITLE = "Finished by state-update"


@dataclass
class _RunContext:
    """Everything prepared once per task and reused for the first run and the resume.

    The files under `runtime` (profile, Claude settings, Cursor config dir, git excludes) are
    rewritten before every launch and before verification: see TaskService._write_runtime_files.
    """

    repo: Path
    worktree: Path
    docs_path: Path
    runtime: Path
    common_dir: Path
    profile: Path
    excludes_file: Path
    excludes_text: str  # contents of excludes_file
    env: dict[str, str]
    prompt: str
    model: str | None
    settings_path: Path | None
    cursor_dir: Path | None
    adapter: Adapter
    watcher: DocsWatcher
    pi_dir: Path | None = None  # Pi: the Bridge-owned --agent-dir
    pi_sessions: Path | None = None  # Pi: --session-dir
    pi_policy: Path | None = None  # Pi: guard policy file (None while prod protection is off)
    pi_skill_dirs: tuple[Path, ...] = ()
    codex_home: Path | None = None  # Codex: the Bridge-owned CODEX_HOME
    run_adapter: Adapter | None = None  # the adapter copy for the current worker process (for_run)
    forbidden_paths: list[str] = field(default_factory=list)  # files Bridge wrote into the worktree
    mcp_auth_linked: bool = False  # W4 link created for this worktree
    stderr_tail: bytearray = field(default_factory=bytearray)
    result_is_error: bool = False  # the last `result` event had is_error (per run)
    result_error_text: str = ""  # its text
    nothing_to_merge: bool = False  # check_rebased: the branch has no commits of its own


class TaskService:
    # Seconds; class attributes so tests can shorten them.
    KILL_GRACE_S: float = 5.0  # SIGTERM -> SIGKILL
    DOCS_POLL_S: float = 1.0  # M8 BLOCKED check interval
    READER_DRAIN_S: float = 5.0  # wait for stdout/stderr EOF after the worker exits

    def __init__(self, store: TaskStore, config: Config, *, adapters: dict | None = None) -> None:
        """adapters: optional {Harness: Adapter} override (tests inject fakes)."""
        self._store = store
        self._config = config
        self._adapters: dict[Harness, Adapter] = dict(adapters or {})
        self._live: dict[str, Task] = {}  # tasks this process is driving (the object the runner mutates)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._contexts: dict[str, _RunContext] = {}  # prepared runs, for state_update to take over
        self._events: dict[str, asyncio.Event] = {}
        self._wait_watchers: dict[str, DocsWatcher] = {}
        self._run_watchers: dict[str, DocsWatcher] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self._changed = asyncio.Event()  # set (and replaced) on every task change; see changed()
        self._stopping = False  # begin_shutdown() was called: wait() returns at once
        self._recover()

    # ------------------------------------------------------------------ public API

    def is_worker_token(self, token: str | None) -> bool:
        """M6: True if token belongs to any task (a worker is calling)."""
        if not token:
            return False
        return self._find_by_token(token) is not None

    def is_active_worker_token(self, token: str | None) -> bool:
        """True if token belongs to a task that hasn't finished: what a worker token alone may
        authenticate with. A finished task's token still marks its holder as a worker."""
        task = self._find_by_token(token) if token else None
        return task is not None and not task.state.terminal

    async def submit(self, spec: TaskSpec, *, caller_token: str | None = None) -> Task:
        """Validate (M1), refuse worker callers (M6), persist, start in the background, return now."""
        if self.is_worker_token(caller_token):
            raise SubmitError("workers can't delegate: submit_task is refused for Bridge worker sessions")
        problems = spec.validate()
        if not problems:
            try:
                repo = await asyncio.to_thread(gitflow.repo_root, Path(spec.repo_path))
            except gitflow.GitError as e:
                problems.append(f"repo_path is not a git repo ({e})")
            else:
                for label, name in (("target_branch", spec.target_branch), ("base_branch", spec.base_branch)):
                    if name and not await asyncio.to_thread(gitflow.branch_exists, repo, name):
                        problems.append(f"{label} {name!r} does not exist in {repo} (no branch refs/heads/{name})")
        if problems:
            raise SubmitError("invalid task spec: " + "; ".join(problems))

        task_id = store_mod.new_task_id()
        task = Task(
            id=task_id,
            spec=spec,
            worker_token=store_mod.new_worker_token(),
            docs_path=spec.docs_path or str(paths.task_dir(task_id)),
            branch=f"bridge/{task_id}",
            base_ref=f"refs/bridge/base/{task_id}",
        )
        self._store.create(task)
        self._live[task_id] = task
        self._notify_change()
        # Prime both watchers now, so entries already in a reused docs folder are neither
        # reported as progress nor mistaken for a BLOCKED entry from this worker.
        for watchers in (self._wait_watchers, self._run_watchers):
            w = DocsWatcher(Path(task.docs_path))
            w.poll()
            watchers[task_id] = w
        self._runners[task_id] = asyncio.create_task(self._run(task), name=f"bridge-task-{task_id}")
        return task

    async def wait(
        self, task_id: str, timeout_s: float, *, poll_docs: bool = True
    ) -> tuple[Task, list[DocsEntry]]:
        """Block until the task is terminal or timeout_s passes (caller caps it at 50 s).
        Returns the task and docs entries added since the previous wait() for this task (none
        with poll_docs=False: callers that keep their own cursor use docs_since instead)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_s)
        task = self.get(task_id)
        while not task.state.terminal and not self._stopping:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            event = self._events.setdefault(task_id, asyncio.Event())
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except TimeoutError:
                break
            task = self.get(task_id)
        if not poll_docs:
            return self.get(task_id), []
        watcher = self._wait_watchers.get(task_id)
        if watcher is None and task.docs_path:
            watcher = self._wait_watchers[task_id] = DocsWatcher(Path(task.docs_path))
        entries = watcher.poll() if watcher else []
        return self.get(task_id), entries

    def wait_seen(self, task_id: str) -> dict[str, int]:
        """Entries per file that wait() has handed out for this task: the cursor that matches
        exactly what those callers received (a fresh count could include an unsent entry)."""
        watcher = self._wait_watchers.get(task_id)
        return watcher.seen() if watcher else self.docs_since(task_id, {})[1]

    def docs_since(self, task_id: str, seen: dict[str, int]) -> tuple[list[DocsEntry], dict[str, int]]:
        """Docs entries past `seen` (entries per file) and the new counts. Stateless, so any
        number of callers can follow one task, each with its own cursor."""
        task = self.get(task_id)
        if not task.docs_path:
            return [], dict(seen)
        return DocsWatcher(Path(task.docs_path)).since(seen)

    def get(self, task_id: str) -> Task:
        task = self._live.get(task_id) or self._store.get(task_id)
        if task is None:
            raise KeyError(f"no task {task_id!r}")
        return task

    def list(
        self, state: TaskState | None = None, *, terminal: bool | None = None, limit: int | None = None
    ) -> list[Task]:
        """Newest first; see TaskStore.list for terminal and limit."""
        return [self._live.get(t.id, t) for t in self._store.list(state, terminal=terminal, limit=limit)]

    async def cancel(self, task_id: str) -> Task:
        """Kill the worker's process group; state -> cancelled. Worktree and branch kept."""
        task = self.get(task_id)
        if task.state.terminal:
            return task
        self._finish(task, TaskState.CANCELLED, None)
        await self._kill(task_id)
        return task

    async def state_update(
        self, task_id: str, *, to: str = "done", reason: str | None = None, commit: bool = False
    ) -> Task:
        """Finish an unfinished task by hand (`bridge state-update`): the worker is stuck, but
        its work may be done.

        to="done": stop the worker, commit what it left uncommitted (only with commit=True),
        rebase onto the target if the worker didn't, then verify and merge exactly as for a
        normal task: it succeeds only if every verification command passes. Runs in the
        background; returns once the worker is stopped.
        to="failed" (needs reason) / "cancelled": stop the worker and end the task that way.

        Raises StateUpdateError, having changed nothing, when the task can't be finished that way."""
        task = self.get(task_id)
        if task.state.terminal:
            raise StateUpdateError(
                f"Task {task.id} has already ended ({task.state}); state-update only changes unfinished tasks."
            )
        if to == "cancelled":
            self._note_state_update(task, "cancelled by `bridge state-update`")
            return await self.cancel(task_id)
        if to == "failed":
            why = (reason or "").strip()
            if not why:
                raise StateUpdateError("--to failed needs a --reason, which is recorded as the task's error.")
            self._note_state_update(task, f"marked failed by `bridge state-update`: {why}")
            self._finish(task, TaskState.FAILED, ErrorInfo(ErrorKind.MARKED_FAILED, why, source="user"))
            await self._kill(task_id)
            return task
        if to != "done":
            raise StateUpdateError(f"unknown target {to!r}: use done, failed or cancelled")
        ctx = self._contexts.get(task_id)
        if task.state is not TaskState.RUNNING or ctx is None:
            doing = {
                TaskState.QUEUED: "hasn't started yet",
                TaskState.VERIFYING: "is already being verified",
                TaskState.MERGING: "is already being merged",
            }.get(task.state, f"is {task.state}")
            raise StateUpdateError(
                f"Task {task.id} {doing}, so there's no stuck worker to finish for it. Wait for it, or end it "
                "with --to failed --reason '...' or --to cancelled."
            )
        dirty = await self._uncommitted(ctx)
        if dirty and not commit:
            shown = ", ".join(line[3:] for line in dirty[:5]) + (", ..." if len(dirty) > 5 else "")
            raise StateUpdateError(
                f"The worktree {ctx.worktree} has uncommitted changes ({len(dirty)} path(s): {shown}). Bridge "
                "verifies and merges only committed work: pass --commit to commit them first, or end the task "
                "with --to failed / --to cancelled."
            )
        if task.state is not TaskState.RUNNING:  # the worker finished while we looked
            raise StateUpdateError(
                f"Task {task.id} is now {task.state}: its worker finished on its own. Follow it with "
                f"`bridge wait {task.id}`."
            )
        # Stop the runner: cancelling it kills the worker's process group (see _run_worker).
        runner = self._runners.get(task_id)
        if runner is not None and not runner.done():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        if task.state.terminal:  # it finished on its own just now
            return task
        self._live[task.id] = task
        self._note_state_update(
            task,
            "the worker was stopped by `bridge state-update`; Bridge verifies its committed work and merges it "
            "only if every check passes",
        )

        async def steps() -> None:
            if commit and await self._uncommitted(ctx):
                message = "Commit work left uncommitted when the task was finished by hand"
                await asyncio.to_thread(gitflow.commit_all, ctx.worktree, message, excludes_file=ctx.excludes_file)
            ok, msg = await self._check_rebased(task, ctx)
            if not ok and gitflow.rebase_fixes(msg):
                done, why = await asyncio.to_thread(
                    gitflow.rebase_onto_target, ctx.worktree, task.id, task.spec.target_branch
                )
                if not done:
                    self._merge_conflict(task, why)
                    return
            # The worker is gone: nothing to resume, so any failure from here ends the task.
            await self._verify_and_merge(task, ctx, allow_resume=False)

        self._runners[task_id] = asyncio.create_task(self._drive(task, steps), name=f"bridge-state-update-{task_id}")
        return task

    def _note_state_update(self, task: Task, what: str) -> None:
        """A warning on the task and a CHANGELOG entry, so the dashboards and the caller see that a
        person finished it, not the worker."""
        task.warnings.append(f"finished by hand: {what}")
        self._save(task)
        if not task.docs_path:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entry = f"\n## {stamp} — {STATE_UPDATE_TITLE}\n\nBridge: {what}.\n"
        try:
            with (Path(task.docs_path) / "CHANGELOG.md").open("a", encoding="utf-8") as fh:
                fh.write(entry)
        except OSError as e:
            task.warnings.append(f"could not add the state-update entry to CHANGELOG.md: {e}")
            self._save(task)

    def changed(self) -> asyncio.Event:
        """An event that gets set the next time any task is created or saved (the dashboards' SSE
        stream waits on it). Each change swaps in a fresh event, so take it before reading the
        tasks and wait on it afterwards: a change in between is not missed."""
        return self._changed

    def read_docs(self, task_id: str, file: str) -> str:
        """file: "DECISIONS" | "CHANGELOG" (with or without .md)."""
        name = file.strip().upper().removesuffix(".MD")
        if name not in ("DECISIONS", "CHANGELOG"):
            raise ValueError('file must be "DECISIONS" or "CHANGELOG"')
        task = self.get(task_id)
        try:
            return (Path(task.docs_path) / f"{name}.md").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    async def report_issue(
        self, worker_token: str, *, kind: str, message: str, user_action: str | None, blocking: bool
    ) -> dict[str, Any]:
        """Worker-only. blocking -> stop the worker, needs_user/worker_blocked. Else add a warning."""
        task = self._find_by_token(worker_token) if worker_token else None
        if task is None:
            raise PermissionError("report_issue is only for Bridge workers (unknown task token)")
        if task.state.terminal:
            return {"ok": True, "task_id": task.id, "state": str(task.state), "message": "The task has already ended."}
        if blocking:
            error = ErrorInfo(
                kind=ErrorKind.WORKER_BLOCKED,
                message=message,
                source="worker",
                harness=task.spec.harness,
                user_action=user_action,
                detail=f"reported kind: {kind}" if kind else "",
                retryable_after_user_action=True,
            )
            self._finish(task, TaskState.NEEDS_USER, error)
            self._spawn(self._kill(task.id))
            return {
                "ok": True,
                "task_id": task.id,
                "state": str(task.state),
                "message": "Bridge recorded the blocking issue and is stopping this task. Stop now.",
            }
        warning = f"[{kind}] {message}" if kind else message
        if user_action:
            warning += f" (user action: {user_action})"
        task.warnings.append(warning)
        self._save(task)
        return {"ok": True, "task_id": task.id, "state": str(task.state), "message": "Warning recorded; carry on."}

    def begin_shutdown(self) -> None:
        """The server is about to exit: every pending and future wait() returns the task's current
        state now, as a normal result, instead of being cut off when the server stops."""
        self._stopping = True
        for event in self._events.values():
            event.set()
        self._events.clear()

    async def shutdown(self) -> None:
        """Stop all running workers (server exit)."""
        for task in list(self._live.values()):
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(ErrorKind.CRASHED, "Bridge shut down while the task was running", harness=task.spec.harness),
            )
        await asyncio.gather(*(self._kill(tid) for tid in list(self._procs)), return_exceptions=True)
        pending = [t for t in (*self._runners.values(), *self._background) if not t.done()]
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------ state helpers

    def _recover(self) -> None:
        """Tasks left active by a previous Bridge process can't be resumed: stop a worker that is
        still running (I-7: only if the stored pid is really that task's worker), mark them failed."""
        for state in _ACTIVE_STATES:
            for task in self._store.list(state):
                if task.pid and _is_task_worker(task.pid, task):
                    log.warning("task %s: stopping worker pid %s left by a previous Bridge process", task.id, task.pid)
                    _terminate_group(task.pid, self.KILL_GRACE_S)
                task.state = TaskState.FAILED
                task.error = ErrorInfo(
                    ErrorKind.CRASHED, "Bridge restarted while the task was running", harness=task.spec.harness
                )
                task.pid = None
                self._release_cursor_auth(task)
                self._store.update(task)

    def _release_cursor_auth(self, task: Task) -> None:
        """I-6: remove the worktree's Cursor MCP auth link (W4) once the task has ended, whatever
        the end state. A failure becomes a warning on the task; the caller saves it."""
        if task.spec.harness is not Harness.CURSOR or not task.worktree_path:
            return
        try:
            harness_config.unlink_cursor_mcp_auth(worktree=Path(task.worktree_path))
        except Exception as e:  # noqa: BLE001 - the task has ended; a leftover link is only a warning
            task.warnings.append(f"removing the Cursor MCP auth link for the worktree failed: {e}")

    def _find_by_token(self, token: str) -> Task | None:
        for task in self._live.values():
            # bytes: compare_digest refuses non-ASCII str, and the header is caller-controlled
            if task.worker_token and hmac.compare_digest(task.worker_token.encode(), token.encode()):
                return task
        found = self._store.find_by_worker_token(token)
        return self._live.get(found.id, found) if found else None

    def _save(self, task: Task) -> None:
        self._store.update(task)
        event = self._events.pop(task.id, None)
        if event is not None:
            event.set()
        self._notify_change()

    def _notify_change(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def _set_state(self, task: Task, state: TaskState) -> bool:
        """Move a non-terminal task to `state`. False if it already ended (cancel, block, timeout)."""
        if task.state.terminal:
            return False
        task.state = state
        self._save(task)
        return True

    def _finish(self, task: Task, state: TaskState, error: ErrorInfo | None) -> bool:
        if task.state.terminal:
            return False
        task.state = state
        task.error = error
        self._save(task)
        return True

    def _fail_with(self, task: Task, error: ErrorInfo) -> bool:
        return self._finish(task, TaskState.NEEDS_USER if error.needs_user else TaskState.FAILED, error)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        t = asyncio.create_task(coro)
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    def _adapter(self, harness: Harness) -> Adapter:
        if harness not in self._adapters:
            binary = {
                Harness.CLAUDE: self._config.claude_bin,
                Harness.CURSOR: self._config.cursor_bin,
                Harness.PI: self._config.pi_bin,
                Harness.CODEX: self._config.codex_bin,
            }[harness]
            self._adapters[harness] = get_adapter(harness, binary=binary)
        return self._adapters[harness]

    async def _kill(self, task_id: str) -> None:
        """SIGTERM the worker's process group, SIGKILL after KILL_GRACE_S."""
        proc = self._procs.get(task_id)
        if proc is None or proc.returncode is not None:
            return
        _killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), self.KILL_GRACE_S)
        except TimeoutError:
            _killpg(proc.pid, signal.SIGKILL)
            await proc.wait()

    # ------------------------------------------------------------------ lifecycle

    async def _run(self, task: Task) -> None:
        async def steps() -> None:
            ctx = await self._prepare(task)
            if ctx is None or task.state.terminal:
                return
            self._contexts[task.id] = ctx
            if not await self._run_worker(task, ctx, ctx.prompt, resume=None):
                return
            await self._verify_and_merge(task, ctx)

        await self._drive(task, steps)

    async def _drive(self, task: Task, steps: Callable[[], Awaitable[None]]) -> None:
        """Run a task's steps; whatever happens, never leave it hanging. The runner coroutine of a
        task (in self._runners) is always one of these."""
        try:
            await steps()
        except asyncio.CancelledError:
            await self._kill(task.id)
            raise
        except Exception as e:  # a bug or an unexpected git/IO error: never leave a task hanging
            log.exception("task %s: unexpected error", task.id)
            await self._kill(task.id)
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(ErrorKind.CRASHED, f"Bridge error while the task was {task.state}: {e}", detail=repr(e)),
            )
        finally:
            self._procs.pop(task.id, None)
            self._runners.pop(task.id, None)
            self._run_watchers.pop(task.id, None)
            if task.state.terminal:
                self._release_cursor_auth(task)
                self._save(task)
                self._live.pop(task.id, None)
                self._contexts.pop(task.id, None)

    async def _prepare(self, task: Task) -> _RunContext | None:
        """M2 worktree + docs dir; M3/M13 harness config and env. Failure -> setup_failed.

        The sandbox profile, Claude settings, Cursor config dir and git excludes file are written
        by _write_runtime_files before every launch, not here."""
        spec = task.spec
        try:
            repo = await asyncio.to_thread(gitflow.repo_root, Path(spec.repo_path))
            info = await asyncio.to_thread(
                gitflow.prepare_worktree, repo, task.id, paths.worktrees_dir(), spec.base_branch
            )
        except gitflow.GitError as e:
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(ErrorKind.SETUP_FAILED, f"Could not create the worktree: {e}", detail=e.detail),
            )
            return None
        task.worktree_path = str(info.path)
        task.branch = info.branch
        task.base_ref = info.base_ref
        task.base_commit = info.base_commit
        self._save(task)
        if task.state.terminal:
            return None

        try:
            docs = Path(task.docs_path)
            docs.mkdir(parents=True, exist_ok=True)
            runtime = paths.task_runtime_dir(task.id)
            runtime.mkdir(parents=True, exist_ok=True)
            cfg = self._config
            settings_path: Path | None = None
            cursor_dir: Path | None = None
            forbidden: list[str] = []
            linked = False
            pi_dir = pi_sessions = pi_policy = None
            pi_skill_dirs: tuple[Path, ...] = ()
            codex_home: Path | None = None
            if spec.harness is Harness.CLAUDE:
                settings_path = runtime / "claude-settings.json"
            elif spec.harness is Harness.PI:
                pi_dir = runtime / "pi-agent"
                pi_sessions = runtime / "pi-sessions"
                pi_sessions.mkdir(exist_ok=True)
                pi_policy = runtime / "pi-policy.json" if cfg.prod_protection else None
                pi_skill_dirs = tuple(info.path / d for d in _PI_REPO_SKILL_DIRS if (info.path / d).is_dir())
            elif spec.harness is Harness.CODEX:
                codex_home = runtime / "codex-home"
            else:
                cursor_dir = runtime / "cursor-config"
                linked = harness_config.link_cursor_mcp_auth(source_repo=repo, worktree=info.path) is not None
                if harness_config.write_cursor_worktree_mcp(info.path, cfg.cursor_worktree_mcp_servers):
                    forbidden.append(_WORKTREE_MCP)
            excludes_file = runtime / "git-excludes"
            excludes_text = await asyncio.to_thread(gitflow.global_excludes_text)
            if forbidden:
                excludes_text = excludes_text.rstrip("\n") + "\n" if excludes_text.strip() else ""
                excludes_text += "# Written by Bridge for this task; never commit it.\n"
                excludes_text += "".join(f"/{f}\n" for f in forbidden)
            common_dir = await asyncio.to_thread(gitflow.common_git_dir, repo)
            env = sandbox.worker_env(
                base_env=os.environ,
                harness=spec.harness,
                worker_token=task.worker_token,
                cursor_config_dir=cursor_dir,
                codex_home=codex_home,
                excludes_file=excludes_file,
            )
            instructions = await asyncio.to_thread(gitflow.uncommitted_instruction_text, repo)
            worker_prompt = prompt.build_worker_prompt(task, instructions)
            model = spec.model or {
                Harness.CLAUDE: cfg.claude_model,
                Harness.CURSOR: cfg.cursor_model,
                Harness.PI: cfg.pi_model,
                Harness.CODEX: cfg.codex_model,
            }[spec.harness]
            adapter = self._adapter(spec.harness)
        except Exception as e:  # noqa: BLE001 - any setup failure means: don't start the worker
            self._setup_failed(task, e)
            return None

        watcher = self._run_watchers.get(task.id)
        if watcher is None:
            watcher = DocsWatcher(docs)
            watcher.poll()
        return _RunContext(
            repo=repo,
            worktree=info.path,
            docs_path=docs,
            runtime=runtime,
            common_dir=common_dir,
            profile=runtime / "profile.sb",
            excludes_file=excludes_file,
            excludes_text=excludes_text,
            env=env,
            prompt=worker_prompt,
            model=model,
            settings_path=settings_path,
            cursor_dir=cursor_dir,
            adapter=adapter,
            watcher=watcher,
            forbidden_paths=forbidden,
            mcp_auth_linked=linked,
            pi_dir=pi_dir,
            pi_sessions=pi_sessions,
            pi_policy=pi_policy,
            pi_skill_dirs=pi_skill_dirs,
            codex_home=codex_home,
        )

    def _setup_failed(self, task: Task, e: Exception) -> None:
        detail = getattr(e, "detail", "") or repr(e)
        self._finish(
            task,
            TaskState.FAILED,
            ErrorInfo(ErrorKind.SETUP_FAILED, f"Could not prepare the worker's sandbox and config: {e}", detail=detail),
        )

    def _write_runtime_files(self, task: Task, ctx: _RunContext) -> None:
        """(Re)write every Bridge-generated file the worker or the verifier depends on: Claude's
        --settings file or Cursor's config dir, the git excludes file and the sandbox profile.

        Called before every launch (first run and resume) and before verification, so a worker
        that got hold of one of them can't carry a change into the next sandboxed process (B-1).
        The profile makes only Cursor's config dir worker-writable; the run dir itself and the
        files below stay read-only, and are denied by literal path as well."""
        cfg = self._config
        if ctx.settings_path is not None:
            harness_config.write_claude_settings(
                ctx.settings_path, protection=cfg.prod_protection, hard_deny=cfg.claude_hard_deny
            )
        if ctx.cursor_dir is not None:
            # A worker may have swapped its config dir for a link or a file: remove it without
            # following links, so the rebuilt dir (and the profile) never point anywhere else.
            if ctx.cursor_dir.is_symlink() or (ctx.cursor_dir.exists() and not ctx.cursor_dir.is_dir()):
                ctx.cursor_dir.unlink()
            harness_config.build_cursor_config_dir(ctx.cursor_dir, protection=cfg.prod_protection, deny=cfg.cursor_deny)
        if ctx.pi_dir is not None:
            if ctx.pi_policy is not None and not PI_GUARD_PATH.is_file():
                # Pi has no permission system: prod protection for Pi is Bridge's guard extension.
                # Without it the worker must not start (fail closed).
                raise ValueError(
                    "prod protection is on, but Bridge's Pi guard extension is missing "
                    f"({PI_GUARD_PATH}), so the Pi worker can't run protected. Reinstall Bridge."
                )
            bridge_mcp = harness_config.pi_bridge_mcp_entry(install.bridge_executable())
            harness_config.build_pi_agent_dir(ctx.pi_dir, bridge_mcp=bridge_mcp)
        if ctx.codex_home is not None:
            harness_config.build_codex_home(
                ctx.codex_home,
                bridge_mcp=harness_config.codex_bridge_mcp_entry(install.bridge_executable(), paths.bridge_home()),
                protection=cfg.prod_protection,
                allowed_mcp_servers=cfg.codex_allowed_mcp_servers,
            )
        if ctx.excludes_file.is_symlink():
            ctx.excludes_file.unlink()
        ctx.excludes_file.write_text(ctx.excludes_text, encoding="utf-8")
        log_file = paths.task_log_file(task.id)
        protected = [
            ctx.profile,
            ctx.settings_path or ctx.runtime / "claude-settings.json",
            ctx.excludes_file,
            log_file,
            log_file.with_name("worker.stderr.log"),
        ]
        runtime_write: list[Path] = []
        if ctx.cursor_dir is not None:
            runtime_write.append(ctx.cursor_dir)
        if ctx.codex_home is not None:
            # Codex writes sessions, logs and history in CODEX_HOME; its config and rules stay Bridge's.
            runtime_write.append(ctx.codex_home)
            protected += [ctx.codex_home / name for name in harness_config.CODEX_PROTECTED]
        if ctx.pi_dir is not None and ctx.pi_sessions is not None:
            runtime_write += [ctx.pi_dir, ctx.pi_sessions]
            protected += [ctx.pi_dir / name for name in harness_config.PI_PROTECTED]
            protected.append(ctx.pi_policy or ctx.runtime / "pi-policy.json")
            if ctx.pi_policy is not None:
                # The guard's rules: the same deny lists Claude and Cursor get. Pi's write/edit
                # tools may write where the sandbox lets the worker write files of its own.
                harness_config.write_pi_policy(
                    ctx.pi_policy,
                    deny=[*DEFAULT_CLAUDE_PERMISSION_DENY, *cfg.cursor_deny],
                    write_roots=[ctx.worktree, ctx.docs_path, sandbox.user_temp_dir(), *cfg.extra_write_paths],
                    protected=protected,
                )
        profile_text = sandbox.build_profile(
            worktree=ctx.worktree,
            docs_path=ctx.docs_path,
            repo_common_dir=ctx.common_dir,
            task_id=task.id,
            harness=task.spec.harness,
            runtime_write_paths=runtime_write,
            protected_files=protected,
            unreadable_files=paths.secret_files(),
            extra_write_paths=cfg.extra_write_paths,
        )
        if ctx.profile.is_symlink():
            ctx.profile.unlink()
        sandbox.write_profile(ctx.profile, profile_text)

    async def _refresh_runtime_files(self, task: Task, ctx: _RunContext) -> bool:
        """_write_runtime_files; False (task -> failed/setup_failed) if that fails."""
        try:
            await asyncio.to_thread(self._write_runtime_files, task, ctx)
        except Exception as e:  # noqa: BLE001 - never launch with stale or missing sandbox files
            self._setup_failed(task, e)
            return False
        return True

    async def _run_worker(self, task: Task, ctx: _RunContext, worker_prompt: str, *, resume: str | None) -> bool:
        """Run the worker once. True if it exited cleanly and the task is still going."""
        if task.state.terminal or not await self._refresh_runtime_files(task, ctx):
            return False
        if not self._set_state(task, TaskState.RUNNING):
            return False
        launch = LaunchSpec(
            prompt=worker_prompt,
            worktree=ctx.worktree,
            docs_path=ctx.docs_path,
            model=ctx.model,
            settings_path=ctx.settings_path,
            resume_session=resume,
            config_dir=ctx.pi_dir,
            session_dir=ctx.pi_sessions,
            policy_path=ctx.pi_policy,
            skill_dirs=ctx.pi_skill_dirs,
        )
        # Adapters that keep per-run state (Pi) get a fresh copy for this process.
        for_run = getattr(ctx.adapter, "for_run", None)
        ctx.run_adapter = for_run() if callable(for_run) else ctx.adapter
        argv = sandbox.wrap_argv(ctx.run_adapter.build_argv(launch), ctx.profile)
        log_file = paths.task_log_file(task.id)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(ctx.worktree),
                env=ctx.env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(ErrorKind.SETUP_FAILED, f"Could not start the worker: {e}", detail=repr(e)),
            )
            return False
        self._procs[task.id] = proc
        task.pid = proc.pid
        self._save(task)
        if task.state.terminal:  # cancelled while we were spawning
            await self._kill(task.id)

        ctx.stderr_tail.clear()
        ctx.result_is_error = False
        ctx.result_error_text = ""
        saw_result = asyncio.Event()
        assert proc.stdout is not None and proc.stderr is not None
        stderr_log = log_file.with_name("worker.stderr.log")
        readers = [
            asyncio.create_task(self._read_stdout(task, ctx, proc.stdout, log_file, saw_result)),
            asyncio.create_task(self._read_stderr(proc.stderr, ctx.stderr_tail, stderr_log)),
        ]
        docs_poller = asyncio.create_task(self._poll_docs(task, ctx))
        timeout_s = task.spec.timeout_s or self._config.default_timeout_s
        try:
            await asyncio.wait_for(proc.wait(), timeout_s)
        except TimeoutError:
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(
                    ErrorKind.STALLED,
                    f"The worker hit the {timeout_s}s time limit and was stopped",
                    harness=task.spec.harness,
                ),
            )
            await self._kill(task.id)
        except asyncio.CancelledError:
            # Kill now, while the process is still in self._procs: the finally below forgets it.
            await self._kill(task.id)
            raise
        finally:
            docs_poller.cancel()
            _, pending = await asyncio.wait(readers, timeout=self.READER_DRAIN_S)
            for r in pending:
                r.cancel()
            await asyncio.gather(docs_poller, *readers, return_exceptions=True)
            task.pid = None
            self._procs.pop(task.id, None)
            self._check_cursor_auth_link(task, ctx)

        # M8: the worker may write BLOCKED and exit before the next poll.
        self._check_blocked(task, ctx)
        if task.state.terminal:
            self._save(task)
            return False
        stderr_tail = bytes(ctx.stderr_tail).decode("utf-8", errors="replace")
        if ctx.result_error_text:
            # Claude reports usage-limit / API errors as a result event, not on stderr (M9).
            stderr_tail = f"{stderr_tail.rstrip()}\n{ctx.result_error_text}".lstrip()
        returncode = proc.returncode if proc.returncode is not None else -1
        error = (ctx.run_adapter or ctx.adapter).classify_exit(
            returncode, saw_result.is_set(), stderr_tail, result_is_error=ctx.result_is_error
        )
        if error is not None:
            self._fail_with(task, error)
            return False
        self._save(task)
        return True

    def _check_cursor_auth_link(self, task: Task, ctx: _RunContext) -> None:
        """I-6: after each Cursor run, warn if the worktree's MCP auth link (W4) no longer points
        at the source repo's file (Cursor workers can write ~/.cursor)."""
        if task.spec.harness is not Harness.CURSOR or not ctx.mcp_auth_linked:
            return
        try:
            ok = harness_config.cursor_mcp_auth_link_ok(worktree=ctx.worktree)
        except Exception as e:  # noqa: BLE001 - a failed check is reported, not fatal
            ok, why = False, f" (check failed: {e})"
        else:
            why = ""
        if not ok:
            warning = (
                "the worktree's Cursor MCP auth link (projects/<worktree>/mcp-auth.json under ~/.cursor) was "
                f"changed during the run and no longer points at the source repo's file{why}; check ~/.cursor"
            )
            if warning not in task.warnings:
                task.warnings.append(warning)
            self._save(task)

    async def _read_stdout(
        self,
        task: Task,
        ctx: _RunContext,
        stream: asyncio.StreamReader,
        log_file: Path,
        saw_result: asyncio.Event,
    ) -> None:
        buf = b""
        with log_file.open("ab") as log_fh:
            while True:
                chunk = await stream.read(65536)
                if chunk:
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                elif buf:
                    lines, buf = [buf], b""
                else:
                    break
                log_line = getattr(ctx.run_adapter or ctx.adapter, "log_line", None)
                for raw in lines:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r")
                    if callable(log_line):
                        kept = log_line(line)
                        if kept is not None:
                            log_fh.write(kept.encode("utf-8") + b"\n")
                    else:
                        log_fh.write(raw + b"\n")
                    self._handle_line(task, ctx, line, saw_result)
                log_fh.flush()

    def _handle_line(self, task: Task, ctx: _RunContext, line: str, saw_result: asyncio.Event) -> None:
        if not line.strip() or task.state.terminal:
            return
        adapter = ctx.run_adapter or ctx.adapter
        for event in adapter.parse_line(line):
            if event.kind == "result":
                saw_result.set()
                ctx.result_is_error = bool(event.data.get("is_error"))  # the last result counts
                ctx.result_error_text = str(event.data.get("text") or "") if ctx.result_is_error else ""
            if event.kind in ("init", "result"):
                session_id = event.data.get("session_id")
                if session_id and session_id != task.session_id:
                    task.session_id = str(session_id)
                    self._save(task)
            error = adapter.check_event(event)
            if error is not None:
                self._fail_with(task, error)
                self._spawn(self._kill(task.id))
                return

    @staticmethod
    async def _read_stderr(stream: asyncio.StreamReader, tail: bytearray, log_file: Path) -> None:
        with log_file.open("ab") as log_fh:
            while chunk := await stream.read(65536):
                log_fh.write(chunk)
                tail.extend(chunk)
                if len(tail) > _STDERR_TAIL_BYTES:
                    del tail[: len(tail) - _STDERR_TAIL_BYTES]

    async def _poll_docs(self, task: Task, ctx: _RunContext) -> None:
        while not task.state.terminal:
            await asyncio.sleep(self.DOCS_POLL_S)
            if self._check_blocked(task, ctx):
                await self._kill(task.id)
                return

    def _check_blocked(self, task: Task, ctx: _RunContext) -> bool:
        """M8. True if a new BLOCKED entry moved the task to needs_user."""
        for entry in ctx.watcher.poll():
            if entry.blocked:
                return self._finish(
                    task,
                    TaskState.NEEDS_USER,
                    ErrorInfo(
                        ErrorKind.WORKER_BLOCKED,
                        entry.title,
                        source="worker",
                        harness=task.spec.harness,
                        user_action=(
                            f"Fix what the worker reports as blocking (see {ctx.docs_path / 'CHANGELOG.md'}), "
                            "then resubmit the task."
                        ),
                        detail=entry.body,
                        retryable_after_user_action=True,
                    ),
                )
        return False

    async def _resume_for_rebase(self, task: Task, ctx: _RunContext, reason: str) -> bool:
        """Resume the worker once to rebase again. False if not allowed or the run didn't end cleanly."""
        if task.resumes > 0 or not task.session_id:
            return False
        task.resumes += 1
        self._save(task)
        return await self._run_worker(task, ctx, prompt.build_rebase_prompt(task, reason), resume=task.session_id)

    def _merge_conflict(self, task: Task, reason: str) -> None:
        target = task.spec.target_branch
        self._finish(
            task,
            TaskState.NEEDS_USER,
            ErrorInfo(
                ErrorKind.MERGE_CONFLICT,
                f"Could not merge {task.branch} into {target}: {reason}",
                user_action=(
                    f"Rebase branch {task.branch} (worktree {task.worktree_path}) onto {target} and merge it by "
                    "hand, or resubmit the task."
                ),
                retryable_after_user_action=True,
            ),
        )

    async def _uncommitted(self, ctx: _RunContext) -> list[str]:
        """`git status --porcelain` lines of the worktree (with the worker's excludes file)."""
        return await asyncio.to_thread(gitflow.uncommitted_changes, ctx.worktree, excludes_file=ctx.excludes_file)

    async def _check_rebased(self, task: Task, ctx: _RunContext) -> tuple[bool, str]:
        return await asyncio.to_thread(
            gitflow.check_rebased,
            ctx.repo,
            task.id,
            task.spec.target_branch,
            forbidden_paths=ctx.forbidden_paths or None,
        )

    def _can_resume(self, task: Task) -> bool:
        return task.resumes == 0 and bool(task.session_id)

    async def _check_and_verify(self, task: Task, ctx: _RunContext, *, allow_resume: bool) -> bool:
        """I-1 clean worktree, M11 rebase check, then M10 verification. True if the task may go on
        to merging. Uses the single worker resume (if still unused and allow_resume) for whichever
        check fails first."""
        if not self._set_state(task, TaskState.VERIFYING):
            return False
        dirty = await self._uncommitted(ctx)
        if dirty and allow_resume and self._can_resume(task):
            if not await self._resume_for_rebase(task, ctx, _uncommitted_reason(dirty)):
                return False
            if not self._set_state(task, TaskState.VERIFYING):
                return False
            dirty = await self._uncommitted(ctx)
        ok, msg = (False, "") if dirty else await self._check_rebased(task, ctx)
        if not dirty and not ok and allow_resume and self._can_resume(task):
            if not await self._resume_for_rebase(task, ctx, msg):
                return False
            if not self._set_state(task, TaskState.VERIFYING):
                return False
            dirty = await self._uncommitted(ctx)
            if not dirty:
                ok, msg = await self._check_rebased(task, ctx)
        if dirty:
            shown = dirty[:_STATUS_LINES_SHOWN] + (["..."] if len(dirty) > _STATUS_LINES_SHOWN else [])
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(
                    ErrorKind.VERIFICATION_FAILED,
                    f"The worker left uncommitted changes in the worktree ({len(dirty)} path(s)); "
                    f"Bridge verifies only committed work. Worktree kept at {ctx.worktree}",
                    harness=task.spec.harness,
                    detail="git status --porcelain:\n" + "\n".join(shown),
                ),
            )
            return False
        if not ok:
            self._merge_conflict(task, msg)
            return False
        ctx.nothing_to_merge = msg.startswith("nothing to merge")

        # B-1: the verifier runs under the same profile; rewrite it (and the rest) first.
        if not await self._refresh_runtime_files(task, ctx):
            return False
        passed, report = await verifier.run_verification(
            task.spec.verification,
            ctx.worktree,
            timeout_s=self._config.verify_timeout_s,
            env=ctx.env,
            wrap=lambda argv: sandbox.wrap_argv(argv, ctx.profile),
        )
        task.verification_report = report
        if task.state.terminal:
            self._save(task)
            return False
        if not passed:
            failed = [r for r in report if r["exit_code"] != 0 or r["timed_out"]]
            first = failed[0] if failed else None
            how = (
                f"; first: `{first['command']}` "
                + ("timed out" if first["timed_out"] else f"exited {first['exit_code']}")
                if first
                else ""
            )
            self._finish(
                task,
                TaskState.FAILED,
                ErrorInfo(
                    ErrorKind.VERIFICATION_FAILED,
                    f"Verification failed: {len(failed)} of {len(report)} commands failed{how}",
                    detail=first["output"] if first else "",
                ),
            )
            return False
        self._save(task)
        return True

    async def _verify_and_merge(self, task: Task, ctx: _RunContext, *, allow_resume: bool = True) -> None:
        if not await self._check_and_verify(task, ctx, allow_resume=allow_resume):
            return
        if not self._set_state(task, TaskState.MERGING):
            return
        if ctx.nothing_to_merge:
            task.warnings.append("the worker made no commits; nothing was merged")
            dirty = await self._uncommitted(ctx)
            if dirty:  # e.g. files the verification left behind: never delete them
                task.warnings.append(
                    f"the worktree {ctx.worktree} has uncommitted files ({len(dirty)} path(s)), so Bridge kept it "
                    f"and branch {task.branch}"
                )
                self._finish(task, TaskState.SUCCEEDED, None)
                return
            await self._cleanup_after_merge(task, ctx)
            return
        target = task.spec.target_branch
        ok, msg = await asyncio.to_thread(gitflow.merge, ctx.repo, task.id, target)
        if not ok and allow_resume and self._can_resume(task):
            if not await self._resume_for_rebase(task, ctx, msg):
                return
            if not await self._check_and_verify(task, ctx, allow_resume=False):
                return
            if not self._set_state(task, TaskState.MERGING):
                return
            ok, msg = await asyncio.to_thread(gitflow.merge, ctx.repo, task.id, target)
        if not ok:
            self._merge_conflict(task, msg)
            return

        task.merged_commit = msg
        await self._cleanup_after_merge(task, ctx)

    async def _cleanup_after_merge(self, task: Task, ctx: _RunContext) -> None:
        """Delete the worktree and branch. The Cursor MCP auth link goes in _run's finally (I-6)."""
        try:
            await asyncio.to_thread(gitflow.cleanup, ctx.repo, task.id, ctx.worktree, delete_branch=True)
        except Exception as e:  # noqa: BLE001 - merged already; a leftover worktree is not a task failure
            task.warnings.append(f"merged, but cleaning up the worktree failed: {e}")
        self._finish(task, TaskState.SUCCEEDED, None)


def _uncommitted_reason(dirty: list[str]) -> str:
    shown = "\n".join(f"    {line}" for line in dirty[:_STATUS_LINES_SHOWN])
    more = f"\n    ... and {len(dirty) - _STATUS_LINES_SHOWN} more" if len(dirty) > _STATUS_LINES_SHOWN else ""
    return (
        "your worktree has uncommitted changes, and Bridge verifies and merges only committed work. "
        f"`git status --porcelain` shows:\n\n{shown}{more}\n\n"
        "Commit your remaining work on the current branch (or delete files that don't belong in the change), "
        "then rebase as below. Don't commit files Bridge wrote for you, such as `.cursor/mcp.json`."
    )


def _is_task_worker(pid: int, task: Task) -> bool:
    """I-7: True if `pid` is alive and its command line names this task's runtime dir or worktree.

    sandbox-exec exec()s the CLI, so the worker's command line is the CLI's own (claude ...
    --settings <run dir>/claude-settings.json, agent ... --workspace <worktree>), or starts with
    `sandbox-exec -f <run dir>/profile.sb` if it hasn't exec'd yet. A recycled pid that belongs to
    something else matches neither and is left alone."""
    try:
        os.kill(pid, 0)
    except OSError:  # gone, or not ours to signal
        return False
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    command = out.stdout.strip()
    if out.returncode != 0 or not command:
        return False
    runtime = paths.task_runtime_dir(task.id)
    markers = {str(runtime), os.path.realpath(runtime)}
    if task.worktree_path:
        markers |= {task.worktree_path, os.path.realpath(task.worktree_path)}
    return any(m and m in command for m in markers)


def _terminate_group(pid: int, grace_s: float) -> None:
    """SIGTERM the process group led by `pid` (the worker was started with start_new_session),
    SIGKILL after grace_s. Falls back to the single process if it doesn't lead a group."""
    try:
        group = os.getpgid(pid) == pid
    except (ProcessLookupError, PermissionError):
        return

    def send(sig: int) -> None:
        try:
            (os.killpg if group else os.kill)(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    send(signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.05)
    send(signal.SIGKILL)


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def needs_user_sentence(task: Task) -> str:
    """The plain sentence that opens every needs_user result, e.g.
    "Task t-42 needs the user: Cursor CLI is not logged in. Tell the user to run `agent login`, then resubmit."
    """
    err = task.error
    message = (err.message if err and err.message else f"the task is {task.state}").strip().rstrip(".")
    if err and err.user_action:
        return f"Task {task.id} needs the user: {message}. Tell the user: {err.user_action.strip()}"
    return (
        f"Task {task.id} needs the user: {message}. Tell the user what happened and ask them to fix it; "
        "don't retry the task yourself."
    )


__all__ = ["ErrorKind", "SubmitError", "TaskService", "needs_user_sentence"]
