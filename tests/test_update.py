"""`bridge update` with fake uv, launchctl and server; the tool install is real package metadata on disk."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge import cli, paths, update, version
from bridge.models import Harness, Task, TaskSpec, TaskState
from bridge.store import TaskStore

OLD, NEW = "a" * 40, "b" * 40


def _dist_info(tool_dir: Path, commit: str | None, url: str = "https://github.com/x/agent-bridge.git") -> Path:
    d = tool_dir / "agent-bridge" / "lib" / "python3.12" / "site-packages" / "agent_bridge-0.1.0.dist-info"
    d.mkdir(parents=True, exist_ok=True)
    (d / "METADATA").write_text("Metadata-Version: 2.1\nName: agent-bridge\nVersion: 0.1.0\n")
    info = {"url": url, "vcs_info": {"vcs": "git", "commit_id": commit}} if commit else {"url": url, "dir_info": {}}
    (d / "direct_url.json").write_text(json.dumps(info))
    return d


@pytest.fixture
def fake(bridge_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.delenv("BRIDGE_TASK_TOKEN", raising=False)
    tool_dir, bin_dir = tmp_path / "tools", tmp_path / "bin"
    _dist_info(tool_dir, OLD)
    f = SimpleNamespace(
        calls=[], upgrade_to=NEW, upgrade_rc=0, setup_rc=0, health=[{"ok": True, "build": OLD}], restarts=[],
        restart_error=None, tool_dir=tool_dir,
    )

    def run(argv, **kw):
        argv = [str(a) for a in argv]
        f.calls.append(argv[1:] if argv[0] == "/usr/bin/uv" else [Path(argv[0]).name, *argv[1:]])
        out = ""
        if argv[1:] == ["tool", "dir"]:
            out = f"{tool_dir}\n"
        elif argv[1:] == ["tool", "dir", "--bin"]:
            out = f"{bin_dir}\n"
        elif argv[1:3] == ["tool", "upgrade"]:
            if f.upgrade_rc == 0:
                _dist_info(tool_dir, f.upgrade_to)
            return subprocess.CompletedProcess(argv, f.upgrade_rc, "", "network down" if f.upgrade_rc else "")
        elif argv[1:] == ["setup"]:
            f.setup_env = kw.get("env")
            return subprocess.CompletedProcess(argv, f.setup_rc)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def health(cfg, timeout=3.0):
        return f.health.pop(0) if len(f.health) > 1 else f.health[0]

    def restart(cfg, want):
        f.restarts.append(want)
        return f.restart_error

    monkeypatch.setattr(update.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(update.subprocess, "run", run)
    monkeypatch.setattr(update, "server_health", health)
    monkeypatch.setattr(update, "restart_server", restart)
    return f


def _running(tid: str) -> None:
    spec = TaskSpec(harness=Harness.CLAUDE, description="d", success_criteria=["c"], verification=["true"],
                    repo_path="/tmp/r")  # fmt: skip
    TaskStore(paths.db_file()).create(Task(id=tid, spec=spec, state=TaskState.RUNNING))


def test_upgrades_runs_setup_and_restarts_an_idle_server(fake, capsys) -> None:
    assert cli.main(["update"]) == 0
    out = capsys.readouterr().out
    assert f"agent-bridge 0.1.0 @ {OLD[:10]} -> 0.1.0 @ {NEW[:10]}" in out
    assert ["tool", "upgrade", "agent-bridge"] in fake.calls and ["bridge", "setup"] in fake.calls
    assert fake.calls.index(["tool", "upgrade", "agent-bridge"]) < fake.calls.index(["bridge", "setup"])
    assert fake.restarts == [NEW] and f"Server: restarted; it runs 0.1.0 @ {NEW[:10]}." in out
    assert "Restart open Claude Code, Cursor, Pi and Codex sessions" in out


def test_setup_finds_the_tool_bridge_first(fake, monkeypatch) -> None:
    """Under `uv run` a checkout's .venv/bin comes first on PATH; setup would point the launchd agent
    and every MCP entry at that `bridge` instead of the installed one."""
    venv_bin = str(Path(update.sys.prefix) / "bin")
    monkeypatch.setenv("PATH", f"{venv_bin}:/opt/homebrew/bin:/usr/bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(update.sys.prefix))
    assert cli.main(["update"]) == 0
    path = fake.setup_env["PATH"].split(":")
    assert path[0].endswith("/bin") and Path(path[0]) == fake.tool_dir.parent / "bin"
    assert venv_bin not in path and path[1:] == ["/opt/homebrew/bin", "/usr/bin"]
    assert "VIRTUAL_ENV" not in fake.setup_env


def test_leaves_a_busy_server_alone(fake, capsys) -> None:
    _running("t-busy")
    assert cli.main(["update"]) == 0
    out = capsys.readouterr().out
    assert fake.restarts == []
    assert f"still runs the old build ({OLD}): 1 task(s) unfinished (t-busy)" in out and "--force" in out


def test_force_restarts_a_busy_server(fake, capsys) -> None:
    _running("t-busy")
    assert cli.main(["update", "--force"]) == 0
    out = capsys.readouterr().out
    assert fake.restarts == [NEW] and "with 1 task(s) unfinished: they end as failed" in out


def test_up_to_date_with_a_current_server(fake, capsys) -> None:
    fake.upgrade_to, fake.health = OLD, [{"ok": True, "build": OLD}]
    assert cli.main(["update"]) == 0
    out = capsys.readouterr().out
    assert f"Already up to date: 0.1.0 @ {OLD[:10]}" in out and "Server: runs" in out
    assert fake.restarts == [] and ["bridge", "setup"] in fake.calls and "Restart open" not in out


def test_up_to_date_but_server_older_restarts_it(fake, capsys) -> None:
    """An earlier update that had to leave a busy server alone: running it again only restarts."""
    fake.upgrade_to, fake.health = OLD, [{"ok": True, "version": "0.1.0"}]  # a server from before `build`
    assert cli.main(["update"]) == 0
    assert fake.restarts == [OLD]


def test_failed_restart_and_failed_setup_are_errors(fake, capsys) -> None:
    fake.restart_error = "the server didn't answer within 30s"
    assert cli.main(["update"]) == 1
    assert "Server: restart failed: the server didn't answer" in capsys.readouterr().out
    fake.restart_error, fake.setup_rc = None, 1
    assert cli.main(["update"]) == 1


def test_server_down_is_reported(fake, capsys) -> None:
    fake.health = [None]
    assert cli.main(["update"]) == 1
    assert "Server: not answering" in capsys.readouterr().out and fake.restarts == []


def test_upgrade_failure_stops_before_setup(fake, capsys) -> None:
    fake.upgrade_rc = 1
    assert cli.main(["update"]) == 1
    assert "network down" in capsys.readouterr().err and ["bridge", "setup"] not in fake.calls


def test_not_a_uv_tool_install(fake, capsys) -> None:
    import shutil

    shutil.rmtree(fake.tool_dir / "agent-bridge")
    assert cli.main(["update"]) == 1
    assert "isn't installed with `uv tool install`" in capsys.readouterr().err


def test_without_uv(fake, monkeypatch, capsys) -> None:
    monkeypatch.setattr(update.shutil, "which", lambda name: None)
    assert cli.main(["update"]) == 1
    assert "`uv` isn't on PATH" in capsys.readouterr().err


def test_refused_inside_a_worker(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BRIDGE_TASK_TOKEN", "tok-w")
    assert cli.main(["update"]) == 2
    assert "workers can't update" in capsys.readouterr().err


def test_restart_server_waits_for_the_new_build(bridge_home, monkeypatch) -> None:
    launchctl: list[list[str]] = []
    monkeypatch.setattr(update, "_run", lambda argv: launchctl.append(argv) or subprocess.CompletedProcess(argv, 0))
    answers = [None, {"ok": True, "build": OLD}, {"ok": True, "build": NEW}]
    monkeypatch.setattr(update, "server_health", lambda cfg, timeout=3.0: answers.pop(0))
    monkeypatch.setattr(update.time, "sleep", lambda s: None)
    assert update.restart_server(update.config.Config(), NEW) is None
    assert launchctl[0][:3] == ["launchctl", "kickstart", "-k"] and launchctl[0][3].endswith(update.LAUNCHD_LABEL)
    answers[:] = [{"ok": True, "version": "0.1.0"}]  # a new build that predates `build` on /health
    assert update.restart_server(update.config.Config(), NEW) is None
    monkeypatch.setattr(update, "HEALTH_WAIT_S", 0.0)
    assert "didn't answer" in update.restart_server(update.config.Config(), NEW)
    monkeypatch.setattr(update, "_run", lambda argv: subprocess.CompletedProcess(argv, 5, "", "Could not find service"))
    assert "Could not find service" in update.restart_server(update.config.Config(), NEW)


def test_build_labels(tmp_path) -> None:
    assert version.at(_dist_info(tmp_path / "a", NEW)).label == f"0.1.0 @ {NEW[:10]}"
    local = version.at(_dist_info(tmp_path / "b", None, url="file:///Users/x/bridge"))
    assert local.label == "0.1.0 (local checkout)" and local.id == "0.1.0"
    assert version.current().version  # this test run's own install
