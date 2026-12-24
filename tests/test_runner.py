"""TaskService tests. gitflow, sandbox, harness_config and the store are faked; the worker is a
small Python script driven by a fake adapter, so the process/stream/kill handling is real."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from bridge import gitflow, harness_config, sandbox
from bridge import store as store_mod
from bridge.adapters.base import LaunchSpec
from bridge.config import Config
from bridge.models import ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState, WorkerEvent
from bridge.runner import StateUpdateError, SubmitError, TaskService, needs_user_sentence

WORKER = r'''
import json, os, sys, time
mode, docs = sys.argv[1], sys.argv[2]
def emit(obj):
    print(json.dumps(obj), flush=True)
def changelog(title):
    os.makedirs(docs, exist_ok=True)
    with open(os.path.join(docs, "CHANGELOG.md"), "a") as f:
        f.write(f"## 2026-12-21T10:00:00Z — {title}\nbody\n")
if mode == "ok":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    changelog("Did the work")
    emit({"type": "result", "session_id": "sess-1", "is_error": False})
elif mode == "badmode":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "default"})
    time.sleep(30)
elif mode == "blocked":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    changelog("BLOCKED — needs a login")
    time.sleep(30)
elif mode == "blocked_exit":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    changelog("BLOCKED — no access to repo")
    emit({"type": "result", "session_id": "sess-1", "is_error": False})
elif mode == "sleep":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    time.sleep(30)
elif mode == "quota":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    emit({"type": "result", "session_id": "sess-1", "is_error": True, "text": "Claude usage limit reached"})
    sys.exit(1)
elif mode == "error_result_exit0":
    emit({"type": "init", "session_id": "sess-1", "permission_mode": "auto"})
    emit({"type": "result", "session_id": "sess-1", "is_error": True, "text": "Claude usage limit reached"})
elif mode == "crash":
    sys.stderr.write("Error: something exploded\n")
    sys.exit(3)
'''


class FakeAdapter:
    harness = Harness.CLAUDE

    def __init__(self, script: Path, modes: list[str]) -> None:
        self.script = script
        self.modes = list(modes)
        self.launches: list[LaunchSpec] = []
        self.runtime_seen: list[dict[str, str]] = []  # Bridge's runtime files as they were at each launch

    def build_argv(self, launch: LaunchSpec) -> list[str]:
        self.launches.append(launch)
        from bridge import paths

        run = paths.task_runtime_dir(launch.worktree.name)
        self.runtime_seen.append({f.name: f.read_text() for f in sorted(run.glob("*")) if f.is_file()})
        mode = self.modes.pop(0) if len(self.modes) > 1 else self.modes[0]
        return [sys.executable, str(self.script), mode, str(launch.docs_path)]

    def parse_line(self, line: str) -> list[WorkerEvent]:
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        return [WorkerEvent(kind=obj.get("type", "other"), data=obj)]

    def check_event(self, event: WorkerEvent) -> ErrorInfo | None:
        if event.kind == "init" and event.data.get("permission_mode") != "auto":
            return ErrorInfo(
                ErrorKind.PERMISSION_MODE_UNAVAILABLE,
                "Claude is not in auto mode",
                source="adapter",
                harness=Harness.CLAUDE,
                user_action="Enable auto mode, then resubmit.",
            )
        return None

    def classify_exit(
        self, returncode: int, saw_result: bool, stderr_tail: str, *, result_is_error: bool = False
    ) -> ErrorInfo | None:
        if returncode == 0 and saw_result and not result_is_error:
            return None
        if "usage limit" in stderr_tail:
            return ErrorInfo(ErrorKind.QUOTA, "usage limit", source="adapter", detail=stderr_tail)
        return ErrorInfo(ErrorKind.CRASHED, f"worker exited {returncode}", source="adapter", detail=stderr_tail)


class FakeStore:
    """Dict store that hands out copies, like the real SQLite one."""

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}

    def create(self, task: Task) -> None:
        if task.id in self.tasks:
            raise ValueError(task.id)
        self.tasks[task.id] = copy.deepcopy(task)

    def get(self, task_id: str) -> Task | None:
        t = self.tasks.get(task_id)
        return copy.deepcopy(t) if t else None

    def update(self, task: Task) -> None:
        if task.id not in self.tasks:
            raise KeyError(task.id)
        task.updated_at = time.time()
        self.tasks[task.id] = copy.deepcopy(task)

    def list(self, state: TaskState | None = None) -> list[Task]:
        return [copy.deepcopy(t) for t in self.tasks.values() if state is None or t.state == state]

    def find_by_worker_token(self, token: str) -> Task | None:
        for t in self.tasks.values():
            if t.worker_token == token:
                return copy.deepcopy(t)
        return None


class FakeGit:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.rebased: list[tuple[bool, str]] = []
        self.merges: list[tuple[bool, str]] = []
        self.cleaned: list[str] = []
        self.prepare_error: gitflow.GitError | None = None
        self.branches = {"main"}
        self.dirty: list[list[str]] = []  # successive uncommitted_changes() results; [] once used up
        self.status_calls: list[Path | None] = []
        self.forbidden: list[list[str] | None] = []
        self.on_check_rebased = None  # optional callback, run on every check_rebased call

    def repo_root(self, path: Path) -> Path:
        if not (Path(path) / ".git").exists():
            raise gitflow.GitError("not a git repository")
        return Path(path)

    def prepare_worktree(self, repo: Path, task_id: str, root: Path, base_branch: str | None) -> gitflow.WorktreeInfo:
        if self.prepare_error:
            raise self.prepare_error
        wt = root / task_id
        wt.mkdir(parents=True)
        return gitflow.WorktreeInfo(wt, f"bridge/{task_id}", f"refs/bridge/base/{task_id}", "abc123", True)

    def branch_exists(self, repo: Path, name: str) -> bool:
        return name in self.branches

    def uncommitted_changes(self, worktree: Path, *, excludes_file: Path | None = None) -> list[str]:
        self.status_calls.append(excludes_file)
        return self.dirty.pop(0) if self.dirty else []

    def check_rebased(
        self, repo: Path, task_id: str, target: str, *, forbidden_paths: list[str] | None = None
    ) -> tuple[bool, str]:
        self.forbidden.append(forbidden_paths)
        if self.on_check_rebased:
            self.on_check_rebased(task_id)
        return self.rebased.pop(0) if self.rebased else (True, "ok")

    def merge(self, repo: Path, task_id: str, target: str) -> tuple[bool, str]:
        return self.merges.pop(0) if self.merges else (True, "deadbeef")

    def cleanup(self, repo: Path, task_id: str, worktree: Path, *, delete_branch: bool) -> None:
        assert delete_branch
        self.cleaned.append(task_id)


@pytest.fixture
def env(tmp_path, bridge_home, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    git = FakeGit(tmp_path)
    ids = iter(f"t-{i:04d}" for i in range(1000))

    monkeypatch.setattr(store_mod, "new_task_id", lambda: next(ids))
    monkeypatch.setattr(store_mod, "new_worker_token", lambda: os.urandom(8).hex())
    monkeypatch.setattr(gitflow, "repo_root", git.repo_root)
    monkeypatch.setattr(gitflow, "prepare_worktree", git.prepare_worktree)
    monkeypatch.setattr(gitflow, "common_git_dir", lambda repo: repo / ".git")
    monkeypatch.setattr(gitflow, "uncommitted_instruction_text", lambda repo: "")
    monkeypatch.setattr(gitflow, "check_rebased", git.check_rebased)
    monkeypatch.setattr(gitflow, "branch_exists", git.branch_exists)
    monkeypatch.setattr(gitflow, "uncommitted_changes", git.uncommitted_changes)
    monkeypatch.setattr(gitflow, "global_excludes_text", lambda: ".DS_Store\n")
    monkeypatch.setattr(gitflow, "merge", git.merge)
    monkeypatch.setattr(gitflow, "cleanup", git.cleanup)
    profiles: list[dict[str, Any]] = []
    envs: list[dict[str, Any]] = []
    hc: dict[str, list[Any]] = {"unlinked": [], "linked": [], "cursor_dirs": [], "pi_dirs": []}

    def build_profile(**kw: Any) -> str:
        profiles.append(kw)
        return "(version 1)"

    def worker_env(
        *, base_env, harness, worker_token, cursor_config_dir=None, codex_home=None, excludes_file=None
    ):
        envs.append({"cursor_config_dir": cursor_config_dir, "excludes_file": excludes_file})
        if codex_home is not None:
            envs[-1]["codex_home"] = codex_home
        return {**base_env, "BRIDGE_TASK_TOKEN": worker_token}

    def build_cursor_config_dir(dest: Path, *, protection: bool, deny: list[str]) -> Path:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "cli-config.json").write_text('{"approvalMode": "allowlist"}')
        hc["cursor_dirs"].append(dest)
        return dest

    def build_pi_agent_dir(dest: Path, *, bridge_mcp: Any) -> Path:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "mcp.json").write_text("{}")
        hc["pi_dirs"].append((dest, bridge_mcp))
        return dest

    def link_cursor_mcp_auth(*, source_repo: Path, worktree: Path) -> Path:
        hc["linked"].append(worktree)
        return worktree / "fake-link"

    monkeypatch.setattr(sandbox, "build_profile", build_profile)
    monkeypatch.setattr(sandbox, "write_profile", lambda p, text: (p.write_text(text), p)[1])
    monkeypatch.setattr(sandbox, "wrap_argv", lambda argv, profile: list(argv))
    monkeypatch.setattr(sandbox, "worker_env", worker_env)
    monkeypatch.setattr(
        harness_config, "write_claude_settings", lambda p, *, protection, hard_deny: (p.write_text("{}"), p)[1]
    )
    monkeypatch.setattr(harness_config, "build_cursor_config_dir", build_cursor_config_dir)
    monkeypatch.setattr(harness_config, "link_cursor_mcp_auth", link_cursor_mcp_auth)
    monkeypatch.setattr(harness_config, "build_pi_agent_dir", build_pi_agent_dir)
    monkeypatch.setattr(
        harness_config,
        "write_cursor_worktree_mcp",
        lambda wt, servers: (wt / ".cursor" / "mcp.json") if servers else None,
    )
    monkeypatch.setattr(harness_config, "unlink_cursor_mcp_auth", lambda *, worktree: hc["unlinked"].append(worktree))
    monkeypatch.setattr(harness_config, "cursor_mcp_auth_link_ok", lambda *, worktree: True)
    monkeypatch.setattr(TaskService, "KILL_GRACE_S", 2.0)
    monkeypatch.setattr(TaskService, "DOCS_POLL_S", 0.1)

    class Env:
        pass

    e = Env()
    e.repo, e.script, e.git, e.store, e.tmp = repo, script, git, FakeStore(), tmp_path
    e.profiles, e.envs, e.hc = profiles, envs, hc
    e.config = Config(verify_timeout_s=10)

    def service(modes: list[str] | None = None) -> tuple[TaskService, FakeAdapter]:
        adapter = FakeAdapter(script, modes or ["ok"])
        adapters = {Harness.CLAUDE: adapter, Harness.CURSOR: adapter, Harness.PI: adapter, Harness.CODEX: adapter}
        return TaskService(e.store, e.config, adapters=adapters), adapter

    def spec(**kw: Any) -> TaskSpec:
        base: dict[str, Any] = {
            "harness": Harness.CLAUDE,
            "description": "do it",
            "success_criteria": ["it is done"],
            "verification": ["true"],
            "repo_path": str(repo),
        }
        base.update(kw)
        return TaskSpec(**base)

    e.service, e.spec = service, spec
    return e


async def finish(svc: TaskService, task: Task, timeout: float = 15) -> Task:
    t, _ = await svc.wait(task.id, timeout)
    assert t.state.terminal, t.state
    return t


async def test_happy_path_succeeds(env):
    svc, adapter = env.service(["ok"])
    task = await svc.submit(env.spec())
    assert task.state is TaskState.QUEUED  # returned immediately
    t, entries = await svc.wait(task.id, 15)
    assert t.state is TaskState.SUCCEEDED, t.error
    assert t.merged_commit == "deadbeef"
    assert t.session_id == "sess-1"
    assert t.verification_report[0]["exit_code"] == 0
    assert env.git.cleaned == [task.id]
    assert [e.title for e in entries] == ["Did the work"]
    assert (await svc.wait(task.id, 0))[1] == []  # entries are returned once
    # A caller with its own cursor sees them all, and doesn't move the shared watcher.
    entries2, counts = svc.docs_since(task.id, {})
    assert [e.title for e in entries2] == ["Did the work"] and counts["CHANGELOG.md"] == 1
    assert svc.docs_since(task.id, counts) == ([], counts)
    assert (await svc.wait(task.id, 0, poll_docs=False))[1] == []
    assert env.store.get(task.id).state is TaskState.SUCCEEDED
    launch = adapter.launches[0]
    assert launch.resume_session is None and launch.settings_path.name == "claude-settings.json"
    assert "git rebase --onto main refs/bridge/base/" in launch.prompt
    from bridge import paths

    assert b'"sess-1"' in paths.task_log_file(task.id).read_bytes()


async def test_parallel_tasks(env):
    svc, _ = env.service(["ok"])
    tasks = [await svc.submit(env.spec()) for _ in range(3)]
    done = await asyncio.gather(*(finish(svc, t) for t in tasks))
    assert all(t.state is TaskState.SUCCEEDED for t in done)
    assert len({t.worktree_path for t in done}) == 3


async def test_check_event_error_needs_user(env):
    svc, _ = env.service(["badmode"])
    start = time.monotonic()
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER
    assert t.error.kind is ErrorKind.PERMISSION_MODE_UNAVAILABLE
    assert time.monotonic() - start < 10
    assert needs_user_sentence(t) == (
        f"Task {t.id} needs the user: Claude is not in auto mode. Tell the user: Enable auto mode, then resubmit."
    )


async def test_blocked_entry_needs_user(env):
    svc, _ = env.service(["blocked"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER
    assert t.error.kind is ErrorKind.WORKER_BLOCKED and t.error.source == "worker"
    assert "needs a login" in t.error.message


async def test_blocked_entry_then_clean_exit(env):
    svc, _ = env.service(["blocked_exit"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.WORKER_BLOCKED


async def test_stale_blocked_entry_in_reused_docs_is_ignored(env):
    docs = env.tmp / "docs"
    docs.mkdir()
    (docs / "CHANGELOG.md").write_text("## 2026-01-01T00:00:00Z — BLOCKED — old task\n")
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(docs_path=str(docs))))
    assert t.state is TaskState.SUCCEEDED, t.error


async def test_timeout_stalled(env):
    svc, _ = env.service(["sleep"])
    t = await finish(svc, await svc.submit(env.spec(timeout_s=1)))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.STALLED
    pid = t.pid  # wait() wakes on the state change; the kill may still be in progress
    for _ in range(100):
        if env.store.get(t.id).pid is None:
            break
        await asyncio.sleep(0.05)
    assert env.store.get(t.id).pid is None
    if pid:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


async def test_crash_classified(env):
    svc, _ = env.service(["crash"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.CRASHED
    assert "exited 3" in t.error.message and "something exploded" in t.error.detail


async def test_result_error_text_reaches_classify_exit(env):
    svc, _ = env.service(["quota"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.QUOTA
    assert "usage limit reached" in t.error.detail


async def test_verification_failure(env):
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(verification=["true", "echo nope; exit 4"])))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.VERIFICATION_FAILED
    assert [r["exit_code"] for r in t.verification_report] == [0, 4]
    assert "nope" in t.verification_report[1]["output"]
    assert env.git.cleaned == []


async def test_rebase_retry_once_then_merge_conflict(env):
    env.git.rebased = [(False, "not rebased"), (False, "still not rebased")]
    svc, adapter = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.MERGE_CONFLICT
    assert "still not rebased" in t.error.message
    assert t.resumes == 1 and len(adapter.launches) == 2
    assert adapter.launches[1].resume_session == "sess-1"
    assert "not rebased" in adapter.launches[1].prompt
    assert env.git.cleaned == []


async def test_rebase_retry_succeeds(env):
    env.git.rebased = [(False, "not rebased"), (True, "ok")]
    svc, _ = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert t.resumes == 1


async def test_merge_refused_retry_then_success(env):
    env.git.merges = [(False, "target moved"), (True, "cafe01")]
    svc, adapter = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert t.merged_commit == "cafe01" and t.resumes == 1
    assert "target moved" in adapter.launches[1].prompt


async def test_merge_refused_twice_merge_conflict(env):
    env.git.merges = [(False, "target moved"), (False, "target moved again")]
    svc, _ = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.MERGE_CONFLICT
    assert env.git.cleaned == []  # branch kept


async def test_nothing_to_merge(env):
    env.git.rebased = [(True, "nothing to merge: no commits")]
    env.git.merges = [(False, "merge must not be called")]
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED and t.merged_commit is None
    assert any("no commits" in w for w in t.warnings)


async def test_setup_failure(env):
    env.git.prepare_error = gitflow.GitError("worktree add failed", "fatal: boom")
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.SETUP_FAILED
    assert t.error.detail == "fatal: boom" and adapter.launches == []


async def test_sandbox_failure_does_not_start_worker(env, monkeypatch):
    def boom(**kw):
        raise RuntimeError("profile won't build")

    monkeypatch.setattr(sandbox, "build_profile", boom)
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.SETUP_FAILED
    assert adapter.launches == []


async def test_worker_token_refused(env):
    svc, _ = env.service(["sleep"])
    task = await svc.submit(env.spec())
    assert svc.is_worker_token(task.worker_token) and not svc.is_worker_token(None)
    with pytest.raises(SubmitError, match="workers can't delegate"):
        await svc.submit(env.spec(), caller_token=task.worker_token)
    await svc.cancel(task.id)


async def test_invalid_spec_refused(env):
    svc, _ = env.service()
    with pytest.raises(SubmitError, match="description is empty"):
        await svc.submit(env.spec(description=" "))
    with pytest.raises(SubmitError, match="must be an absolute path"):
        await svc.submit(env.spec(repo_path="relative/path"))
    not_repo = env.tmp / "plain"
    not_repo.mkdir()
    with pytest.raises(SubmitError, match="not a git repo"):
        await svc.submit(env.spec(repo_path=str(not_repo)))
    assert env.store.tasks == {}


async def test_cancel(env):
    svc, _ = env.service(["sleep"])
    task = await svc.submit(env.spec())
    for _ in range(100):
        if svc.get(task.id).pid:
            break
        await asyncio.sleep(0.05)
    pid = svc.get(task.id).pid
    assert pid
    t = await svc.cancel(task.id)
    assert t.state is TaskState.CANCELLED and t.error is None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    await asyncio.sleep(0.2)
    assert env.store.get(task.id).state is TaskState.CANCELLED
    assert env.git.cleaned == []  # worktree and branch kept


async def test_report_issue(env):
    svc, _ = env.service(["sleep"])
    task = await svc.submit(env.spec())
    res = await svc.report_issue(
        task.worker_token, kind="mcp", message="one cluster timed out", user_action=None, blocking=False
    )
    assert res["ok"] and svc.get(task.id).warnings == ["[mcp] one cluster timed out"]
    await svc.report_issue(
        task.worker_token,
        kind="mcp_auth",
        message="MCP needs login",
        user_action="Log in to the MCP server",
        blocking=True,
    )
    t = await finish(svc, task)
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.WORKER_BLOCKED
    assert t.error.source == "worker" and t.warnings == ["[mcp] one cluster timed out"]
    assert needs_user_sentence(t).endswith("Tell the user: Log in to the MCP server")
    with pytest.raises(PermissionError):
        await svc.report_issue("bogus", kind="", message="x", user_action=None, blocking=True)


async def test_restart_recovery(env):
    spec = env.spec()
    for i, state in enumerate([TaskState.RUNNING, TaskState.VERIFYING, TaskState.SUCCEEDED]):
        env.store.create(Task(id=f"old-{i}", spec=spec, state=state, worker_token=f"tok{i}"))
    svc, _ = env.service()
    assert svc.get("old-0").state is TaskState.FAILED
    assert svc.get("old-0").error.kind is ErrorKind.CRASHED
    assert "restarted" in svc.get("old-1").error.message
    assert svc.get("old-2").state is TaskState.SUCCEEDED


async def test_unknown_task_and_read_docs(env):
    svc, _ = env.service(["ok"])
    with pytest.raises(KeyError):
        svc.get("nope")
    with pytest.raises(KeyError):
        await svc.wait("nope", 0)
    t = await finish(svc, await svc.submit(env.spec()))
    assert "Did the work" in svc.read_docs(t.id, "CHANGELOG")
    assert svc.read_docs(t.id, "decisions.md") == ""
    with pytest.raises(ValueError):
        svc.read_docs(t.id, "README")


async def test_shutdown_kills_workers(env):
    svc, _ = env.service(["sleep"])
    task = await svc.submit(env.spec())
    for _ in range(100):
        if svc.get(task.id).pid:
            break
        await asyncio.sleep(0.05)
    pid = svc.get(task.id).pid
    await svc.shutdown()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert env.store.get(task.id).state is TaskState.FAILED


def test_needs_user_sentence_fallback():
    spec = TaskSpec(Harness.CURSOR, "d", ["c"], ["true"], "/tmp")
    t = Task(id="t-42", spec=spec, state=TaskState.NEEDS_USER, error=ErrorInfo(ErrorKind.QUOTA, "Usage limit reached."))
    s = needs_user_sentence(t)
    assert s.startswith("Task t-42 needs the user: Usage limit reached. Tell the user")
    assert "retry" in s


# ------------------------------------------------------------------ review fixes


async def test_runtime_files_rewritten_before_every_launch_and_verification(env):
    """B-1: the run dir is never worker-writable, and the profile/settings are regenerated before
    each launch (incl. the resume) and before verification, so tampering doesn't carry over."""
    from bridge import paths

    def tamper(task_id: str) -> None:
        run = paths.task_runtime_dir(task_id)
        (run / "profile.sb").write_text("(version 1)(allow default)")
        (run / "claude-settings.json").write_text('{"permissions": {"defaultMode": "bypassPermissions"}}')

    env.git.on_check_rebased = tamper
    env.git.rebased = [(False, "not rebased"), (True, "ok")]
    svc, adapter = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert len(adapter.runtime_seen) == 2
    for seen in adapter.runtime_seen:
        assert seen["profile.sb"] == "(version 1)" and seen["claude-settings.json"] == "{}"
    assert len(env.profiles) == 3  # first launch, resume, verification
    run = paths.task_runtime_dir(t.id)
    for kw in env.profiles:
        assert "runtime_dir" not in kw and kw["runtime_write_paths"] == []
        assert {run / "profile.sb", run / "claude-settings.json", run / "worker.jsonl"} <= set(kw["protected_files"])
    assert (run / "profile.sb").read_text() == "(version 1)"  # rewritten after the last tamper, before verify


async def test_cursor_task_runtime_files_excludes_and_forbidden_paths(env):
    """B-1 + I-3 + I-6 for a Cursor task with a W3 worktree MCP server."""
    from bridge import paths

    env.config.cursor_worktree_mcp_servers = {"docs": {"url": "http://127.0.0.1:9/mcp"}}
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.CURSOR)))
    assert t.state is TaskState.SUCCEEDED, t.error
    run = paths.task_runtime_dir(t.id)
    assert all(kw["runtime_write_paths"] == [run / "cursor-config"] for kw in env.profiles)
    assert len(env.hc["cursor_dirs"]) == 2  # before the launch and before verification
    excludes = run / "git-excludes"
    assert env.envs[-1] == {"cursor_config_dir": run / "cursor-config", "excludes_file": excludes}
    assert excludes.read_text().startswith(".DS_Store\n") and "/.cursor/mcp.json\n" in excludes.read_text()
    assert env.git.forbidden == [[".cursor/mcp.json"]]
    assert env.git.status_calls and set(env.git.status_calls) == {excludes}
    assert env.hc["unlinked"] == [Path(t.worktree_path)]


async def test_claude_task_has_no_forbidden_paths(env):
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED
    assert env.git.forbidden == [None]
    from bridge import paths

    assert "mcp.json" not in (paths.task_runtime_dir(t.id) / "git-excludes").read_text()
    assert env.hc["unlinked"] == []


@pytest.mark.parametrize(
    ("mode", "state"),
    [("crash", TaskState.FAILED), ("blocked", TaskState.NEEDS_USER), ("sleep", TaskState.CANCELLED)],
)
async def test_cursor_auth_link_removed_on_every_terminal_state(env, mode, state):
    """I-6."""
    svc, _ = env.service([mode])
    task = await svc.submit(env.spec(harness=Harness.CURSOR))
    if state is TaskState.CANCELLED:
        for _ in range(100):
            if svc.get(task.id).pid:
                break
            await asyncio.sleep(0.05)
        await svc.cancel(task.id)
    t = await finish(svc, task)
    assert t.state is state
    for _ in range(100):
        if env.hc["unlinked"]:
            break
        await asyncio.sleep(0.05)
    assert env.hc["unlinked"] == [Path(t.worktree_path)]


async def test_cursor_auth_link_check_warns(env, monkeypatch):
    """I-6: a link the worker changed is reported after the run."""
    monkeypatch.setattr(harness_config, "cursor_mcp_auth_link_ok", lambda *, worktree: False)
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.CURSOR)))
    assert t.state is TaskState.SUCCEEDED
    assert sum("MCP auth link" in w for w in t.warnings) == 1


async def test_dirty_worktree_resumes_worker_to_commit(env):
    """I-1: uncommitted changes -> resume once with a commit-then-rebase prompt."""
    env.git.dirty = [["?? notes.txt", " M a.txt"], []]
    svc, adapter = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert t.resumes == 1 and adapter.launches[1].resume_session == "sess-1"
    resume_prompt = adapter.launches[1].prompt
    assert "uncommitted changes" in resume_prompt and "?? notes.txt" in resume_prompt
    assert "Commit your remaining work on the current branch" in resume_prompt


async def test_dirty_worktree_after_resume_fails_and_keeps_worktree(env):
    env.git.dirty = [["?? notes.txt"], ["?? notes.txt"]]
    svc, _ = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.VERIFICATION_FAILED
    assert "uncommitted" in t.error.message and "?? notes.txt" in t.error.detail
    assert t.verification_report == []  # verification never ran on the dirty tree
    assert env.git.cleaned == []


async def test_dirty_after_rebase_resume_fails(env):
    """The one resume went to a rebase retry; a dirty tree afterwards fails the task."""
    env.git.rebased = [(False, "not rebased")]
    env.git.dirty = [[], ["?? leftover.txt"]]
    svc, _ = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.VERIFICATION_FAILED
    assert t.resumes == 1 and env.git.cleaned == []


async def test_nothing_to_merge_never_deletes_a_dirty_worktree(env):
    env.git.rebased = [(True, "nothing to merge: no commits")]
    env.git.dirty = [[], ["?? build-output.txt"]]  # clean before verification, dirty after
    svc, _ = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED and env.git.cleaned == []
    assert any("kept it" in w for w in t.warnings)


async def test_submit_checks_branches_exist(env):
    """I-2."""
    svc, _ = env.service()
    with pytest.raises(SubmitError, match="target_branch 'release' does not exist"):
        await svc.submit(env.spec(target_branch="release"))
    with pytest.raises(SubmitError, match="base_branch 'feature' does not exist"):
        await svc.submit(env.spec(base_branch="feature"))
    env.git.branches.add("feature")
    t = await finish(svc, await svc.submit(env.spec(base_branch="feature")))
    assert t.state is TaskState.SUCCEEDED


async def test_exit_zero_with_error_result_is_not_success(env):
    """m-1: exit 0 + an is_error result is classified, not treated as a clean run."""
    svc, _ = env.service(["error_result_exit0"])
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.QUOTA
    assert env.git.cleaned == []


def _spawn_sleeper(*marker: str) -> Any:
    import subprocess

    code = "import time; time.sleep(60)"
    return subprocess.Popen([sys.executable, "-c", code, *marker], start_new_session=True)


async def test_restart_recovery_kills_only_the_tasks_own_worker(env, monkeypatch):
    """I-7: a live worker left by the previous process is stopped; an unrelated process that
    reuses a stored pid is not."""
    from bridge import paths

    monkeypatch.setattr(TaskService, "KILL_GRACE_S", 0.5)
    spec = env.spec()
    own = _spawn_sleeper(str(paths.task_runtime_dir("old-own") / "profile.sb"))
    other = _spawn_sleeper("unrelated")
    try:
        env.store.create(Task(id="old-own", spec=spec, state=TaskState.RUNNING, worker_token="a", pid=own.pid))
        env.store.create(Task(id="old-other", spec=spec, state=TaskState.RUNNING, worker_token="b", pid=other.pid))
        svc, _ = env.service()
        assert own.wait(timeout=5) is not None
        assert other.poll() is None  # still running
        for tid in ("old-own", "old-other"):
            t = svc.get(tid)
            assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.CRASHED and t.pid is None
    finally:
        for p in (own, other):
            if p.poll() is None:
                p.kill()
                p.wait()


async def test_restart_recovery_releases_cursor_auth(env):
    env.store.create(
        Task(id="old-c", spec=env.spec(harness=Harness.CURSOR), state=TaskState.RUNNING, worker_token="c",
             worktree_path=str(env.tmp / "wt" / "old-c"))
    )
    env.service()
    assert env.hc["unlinked"] == [env.tmp / "wt" / "old-c"]


# ------------------------------------------------------------------ Pi


async def test_pi_task_runtime_folders_and_protected_files(env):
    """Pi with prod protection off: per-task --agent-dir and --session-dir, writable through
    runtime_write_paths; the MCP config and settings in it are protected; repo skills passed."""
    from bridge import paths

    env.config.prod_protection = False
    svc, adapter = env.service(["ok"])
    task = await svc.submit(env.spec(harness=Harness.PI))
    t = await finish(svc, task)
    assert t.state is TaskState.SUCCEEDED, t.error
    run = paths.task_runtime_dir(t.id)
    (launch,) = adapter.launches
    assert (launch.config_dir, launch.session_dir, launch.policy_path) == (run / "pi-agent", run / "pi-sessions", None)
    assert all(kw["runtime_write_paths"] == [run / "pi-agent", run / "pi-sessions"] for kw in env.profiles)
    assert all(
        {run / "pi-agent" / "mcp.json", run / "pi-agent" / "settings.json", run / "pi-policy.json"}
        <= set(kw["protected_files"])
        for kw in env.profiles
    )
    assert [d for d, _ in env.hc["pi_dirs"]] == [run / "pi-agent"] * 2  # before the launch and before verify
    entry = env.hc["pi_dirs"][0][1]  # the `bridge mcp` relay: the worker gets no bearer token
    assert entry["args"] == ["mcp"] and entry["env"] == {"BRIDGE_TASK_TOKEN": "${BRIDGE_TASK_TOKEN}"}
    assert "headers" not in entry and "url" not in entry
    # Every launch's sandbox denies reading the bearer token and the task database.
    assert all(kw["unreadable_files"] == paths.secret_files() for kw in env.profiles)
    assert not (run / "pi-policy.json").exists()  # protection off: no guard, no policy


async def test_codex_task_gets_its_own_codex_home(env, monkeypatch, tmp_path):
    import tomllib

    from bridge import paths

    user = tmp_path / "user-codex"
    (user / "rules").mkdir(parents=True)
    (user / "auth.json").write_text("{}")
    (user / "rules" / "default.rules").write_text("")
    (user / "config.toml").write_text(
        'model = "gpt-5"\nprofile = "careful"\n\n[mcp_servers.k8s]\ncommand = "k8s-mcp"\n'
        '\n[mcp_servers.docs]\ncommand = "docs-mcp"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(user))
    env.config.codex_allowed_mcp_servers = ["docs"]
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.CODEX)))
    assert t.state is TaskState.SUCCEEDED, t.error
    home = paths.task_runtime_dir(t.id) / "codex-home"
    assert all(e.get("codex_home") == home for e in env.envs)
    assert all(kw["runtime_write_paths"] == [home] for kw in env.profiles)
    assert all(
        {home / "config.toml", home / "rules", home / "rules" / "bridge.rules"} <= set(kw["protected_files"])
        for kw in env.profiles
    )
    cfg = tomllib.loads((home / "config.toml").read_text())
    assert (cfg["approval_policy"], cfg["sandbox_mode"]) == ("never", "danger-full-access")
    assert "profile" not in cfg and cfg["model"] == "gpt-5"
    servers = cfg["mcp_servers"]
    assert servers["k8s"]["enabled"] is False and "enabled" not in servers["docs"]
    bridge_entry = servers["bridge"]
    assert bridge_entry["args"] == ["mcp"] and bridge_entry["env_vars"] == ["BRIDGE_TASK_TOKEN"]
    assert t.worker_token not in (home / "config.toml").read_text()  # other workers can read this file
    assert (home / "auth.json").is_symlink() and (home / "rules" / "default.rules").is_symlink()
    assert 'pattern = ["git", "push"]' in (home / "rules" / "bridge.rules").read_text()
    assert not (user / "rules" / "bridge.rules").exists()  # the user's own folder is untouched


async def test_pi_task_passes_repo_skill_dirs(env, monkeypatch):
    env.config.prod_protection = False
    prepare = env.git.prepare_worktree

    def prepare_with_skills(*args: Any) -> gitflow.WorktreeInfo:
        info = prepare(*args)
        (info.path / ".agents" / "skills" / "s1").mkdir(parents=True)
        (info.path / ".pi").mkdir()  # a bare .pi/ without skills/ is not passed
        return info

    monkeypatch.setattr(gitflow, "prepare_worktree", prepare_with_skills)
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.PI)))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert adapter.launches[0].skill_dirs == (Path(t.worktree_path) / ".agents" / "skills",)


async def test_pi_task_with_protection_fails_closed_without_the_guard(env, monkeypatch, tmp_path):
    """Pi has no permission system: while prod protection is on and the guard extension is missing,
    the worker must not start."""
    import bridge.runner as runner_mod

    monkeypatch.setattr(runner_mod, "PI_GUARD_PATH", tmp_path / "missing-guard.ts")
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.PI)))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.SETUP_FAILED
    assert "guard" in t.error.message and adapter.launches == []


def _fake_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import bridge.runner as runner_mod

    guard = tmp_path / "bridge-guard.ts"
    guard.write_text("export default function () {}\n")
    monkeypatch.setattr(runner_mod, "PI_GUARD_PATH", guard)


async def test_pi_task_with_protection_writes_the_guard_policy(env, monkeypatch, tmp_path):
    """The policy is compiled from the same deny rules as the other harnesses (Claude's
    permissions.deny plus the configured cursor_deny), written before launch and protected."""
    from bridge import paths

    _fake_guard(monkeypatch, tmp_path)
    env.config.cursor_deny = [*env.config.cursor_deny, "Mcp(acme-ops:*)", "Shell(terraform apply)"]
    env.config.extra_write_paths = [str(tmp_path / "extra")]
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.PI)))
    assert t.state is TaskState.SUCCEEDED, t.error
    run = paths.task_runtime_dir(t.id)
    policy_path = run / "pi-policy.json"
    assert adapter.launches[0].policy_path == policy_path
    policy = json.loads(adapter.runtime_seen[0]["pi-policy.json"])
    assert policy["version"] == 1
    sources = {r["source"] for r in policy["shell"]["rules"] + policy["tools"]["rules"]}
    assert {"Bash(git push *)", "mcp__*__*merge_pull_request*", "Mcp(acme-ops:*)", "Shell(terraform apply)"} <= sources
    acme = {"regex": "^mcp__acme_ops__.*$", "reason": "deny_rule", "source": "Mcp(acme-ops:*)"}
    assert acme in policy["tools"]["rules"]
    assert policy["writes"]["roots"] == [
        os.path.realpath(t.worktree_path),
        os.path.realpath(t.docs_path),
        sandbox.user_temp_dir(),
        os.path.realpath(tmp_path / "extra"),
    ]
    assert {os.path.realpath(policy_path), os.path.realpath(run / "pi-agent" / "mcp.json")} <= set(
        policy["writes"]["protected"]
    )
    assert all(policy_path in kw["protected_files"] for kw in env.profiles)


async def test_pi_policy_rewritten_before_every_launch(env, monkeypatch, tmp_path):
    """B-1 for the guard policy: a worker that got hold of it can't carry a change into the resume."""
    from bridge import paths

    _fake_guard(monkeypatch, tmp_path)

    def tamper(task_id: str) -> None:
        (paths.task_runtime_dir(task_id) / "pi-policy.json").write_text('{"version": 1, "rules": []}')

    env.git.on_check_rebased = tamper
    env.git.rebased = [(False, "not rebased"), (True, "ok")]
    svc, adapter = env.service(["ok", "ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.PI)))
    assert t.state is TaskState.SUCCEEDED, t.error
    first, second = (seen["pi-policy.json"] for seen in adapter.runtime_seen)
    assert first == second and json.loads(first)["shell"]["rules"]


async def test_pi_task_fails_closed_on_a_rule_the_guard_cant_enforce(env, monkeypatch, tmp_path):
    _fake_guard(monkeypatch, tmp_path)
    env.config.cursor_deny = [*env.config.cursor_deny, "Read(**/.env)"]
    svc, adapter = env.service(["ok"])
    t = await finish(svc, await svc.submit(env.spec(harness=Harness.PI)))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.SETUP_FAILED
    assert "Read(**/.env)" in t.error.message and adapter.launches == []


async def test_stateful_adapter_gets_a_fresh_copy_per_run(env):
    """for_run(): one copy per worker process, used for parsing, checks and exit classification."""
    env.git.rebased = [(False, "not rebased"), (True, "ok")]
    svc, adapter = env.service(["ok", "ok"])
    copies: list[FakeAdapter] = []

    def for_run() -> FakeAdapter:
        fresh = FakeAdapter(adapter.script, adapter.modes)
        fresh.launches = adapter.launches
        fresh.runtime_seen = adapter.runtime_seen
        copies.append(fresh)
        return fresh

    adapter.for_run = for_run  # type: ignore[attr-defined]
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert len(copies) == 2 and copies[0] is not copies[1]  # first run and the rebase resume


async def test_adapter_log_line_trims_the_log_but_every_line_is_parsed(env):
    from bridge import paths

    svc, adapter = env.service(["ok"])
    adapter.log_line = lambda line: None if '"init"' in line else line.replace('"result"', '"result" ')  # type: ignore[attr-defined]
    t = await finish(svc, await svc.submit(env.spec()))
    assert t.state is TaskState.SUCCEEDED, t.error
    assert t.session_id == "sess-1"  # the init line was parsed even though it wasn't logged
    logged = paths.task_log_file(t.id).read_text()
    assert '"init"' not in logged and '"result" ' in logged


# --- state_update: finishing a stuck task by hand ------------------------------------------------


async def _stuck(env, modes=("sleep",), **spec_kw):
    """A task whose worker is running and silent (the `sleep` worker), with its pid."""
    svc, adapter = env.service(list(modes))
    task = await svc.submit(env.spec(**spec_kw))
    for _ in range(100):
        if svc.get(task.id).pid and svc.get(task.id).state is TaskState.RUNNING:
            break
        await asyncio.sleep(0.05)
    pid = svc.get(task.id).pid
    assert pid
    return svc, task, pid


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def test_state_update_verifies_and_merges_a_stuck_tasks_work(env):
    svc, task, pid = await _stuck(env)
    t = await svc.state_update(task.id)
    assert _gone(pid)  # the worker is stopped before Bridge takes over
    t = await finish(svc, t)
    assert t.state is TaskState.SUCCEEDED and t.merged_commit == "deadbeef"
    assert t.verification_report[0]["exit_code"] == 0
    assert any(w.startswith("finished by hand: the worker was stopped by `bridge state-update`") for w in t.warnings)
    changelog = (Path(t.docs_path) / "CHANGELOG.md").read_text()
    assert "— Finished by state-update" in changelog and "merges it only if every check passes" in changelog
    assert env.git.cleaned == [task.id]


async def test_state_update_never_merges_failing_work(env):
    svc, task, _pid = await _stuck(env, verification=["false"])
    t = await finish(svc, await svc.state_update(task.id))
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.VERIFICATION_FAILED
    assert env.git.cleaned == [] and t.resumes == 0  # no worker to resume, nothing merged


async def test_state_update_refuses_uncommitted_work_and_changes_nothing(env):
    svc, task, pid = await _stuck(env)
    env.git.dirty = [[" M app.py", "?? notes.txt"]]
    with pytest.raises(StateUpdateError, match=r"uncommitted changes \(2 path\(s\): app.py, notes.txt\).*--commit"):
        await svc.state_update(task.id)
    assert not _gone(pid) and svc.get(task.id).state is TaskState.RUNNING and svc.get(task.id).warnings == []
    await svc.cancel(task.id)


async def test_state_update_commit_commits_then_verifies(env, monkeypatch):
    commits: list[tuple[Path, str, Path | None]] = []
    monkeypatch.setattr(gitflow, "commit_all", lambda wt, msg, *, excludes_file=None: commits.append(
        (wt, msg, excludes_file)) or "c0ffee")  # fmt: skip
    svc, task, _pid = await _stuck(env)
    env.git.dirty = [[" M app.py"], [" M app.py"]]  # the check before stopping, then the one before committing
    t = await finish(svc, await svc.state_update(task.id, commit=True))
    assert t.state is TaskState.SUCCEEDED
    ((wt, msg, excludes),) = commits
    assert wt == Path(t.worktree_path) and excludes is not None and "finished by hand" in msg
    assert "Claude" not in msg and "Co-authored" not in msg


async def test_state_update_rebases_for_the_worker(env, monkeypatch):
    rebases: list[str] = []
    monkeypatch.setattr(gitflow, "rebase_onto_target", lambda wt, tid, target: rebases.append(target) or (True, ""))
    svc, task, _pid = await _stuck(env)
    env.git.rebased = [(False, "bridge/x is not rebased onto main; run `git rebase --onto main refs/bridge/base/x`")]
    t = await finish(svc, await svc.state_update(task.id))
    assert rebases == ["main"] and t.state is TaskState.SUCCEEDED


async def test_state_update_rebase_conflict_needs_the_user(env, monkeypatch):
    failed = (False, "rebasing onto main failed (conflicts in app.py): ...")
    monkeypatch.setattr(gitflow, "rebase_onto_target", lambda wt, tid, target: failed)
    svc, task, _pid = await _stuck(env)
    env.git.rebased = [(False, "bridge/x is not rebased onto main; run `git rebase --onto main refs/bridge/base/x`")]
    t = await finish(svc, await svc.state_update(task.id))
    assert t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.MERGE_CONFLICT
    assert "conflicts in app.py" in t.error.message and env.git.cleaned == []


async def test_state_update_to_failed_and_cancelled(env):
    svc, task, pid = await _stuck(env)
    with pytest.raises(StateUpdateError, match="needs a --reason"):
        await svc.state_update(task.id, to="failed")
    t = await svc.state_update(task.id, to="failed", reason="the API it needs is down")
    assert t.state is TaskState.FAILED and t.error.kind is ErrorKind.MARKED_FAILED and _gone(pid)
    assert t.error.message == "the API it needs is down" and t.error.source == "user"
    assert "— Finished by state-update" in (Path(t.docs_path) / "CHANGELOG.md").read_text()
    svc2, task2, pid2 = await _stuck(env)
    t2 = await svc2.state_update(task2.id, to="cancelled")
    assert t2.state is TaskState.CANCELLED and _gone(pid2)
    assert any("cancelled by `bridge state-update`" in w for w in t2.warnings)


async def test_state_update_refuses_finished_and_unstarted_tasks(env):
    svc, task, _pid = await _stuck(env)
    await svc.cancel(task.id)
    with pytest.raises(StateUpdateError, match="has already ended"):
        await svc.state_update(task.id)
    queued = Task(id="t-q", spec=env.spec(), state=TaskState.QUEUED)
    env.store.create(queued)
    with pytest.raises(StateUpdateError, match="hasn't started yet"):
        await svc.state_update("t-q")
    with pytest.raises(KeyError):
        await svc.state_update("t-nope")


async def test_state_update_does_not_rebase_what_a_rebase_cant_fix(env, monkeypatch):
    rebases: list[str] = []
    monkeypatch.setattr(gitflow, "rebase_onto_target", lambda wt, tid, target: rebases.append(target) or (True, ""))
    svc, task, _pid = await _stuck(env)
    env.git.rebased = [(False, "bridge/x commits .cursor/mcp.json, which Bridge wrote ...; then run `git rebase "
                               "--onto main refs/bridge/base/x`")] * 2  # fmt: skip
    t = await finish(svc, await svc.state_update(task.id))
    assert rebases == [] and t.state is TaskState.NEEDS_USER and t.error.kind is ErrorKind.MERGE_CONFLICT
