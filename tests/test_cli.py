"""bridge CLI argument parsing and dispatch (all backends faked)."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import bridge
from bridge import cli, config, doctor, install, server
from bridge import store as store_mod
from bridge.models import Harness, Task, TaskSpec, TaskState


@pytest.fixture
def recorded(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(install, "setup", lambda **k: calls.append(("setup", k)) or 0)
    monkeypatch.setattr(install, "uninstall", lambda **k: calls.append(("uninstall", k)) or 0)
    monkeypatch.setattr(doctor, "main", lambda: calls.append(("doctor",)) or 3)
    return calls


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["setup"], ("setup", {"start_service": True, "rotate": False})),
        (["setup", "--no-start"], ("setup", {"start_service": False, "rotate": False})),
        (["setup", "--rotate-token"], ("setup", {"start_service": True, "rotate": True})),
        (["uninstall"], ("uninstall", {"purge": False})),
        (["uninstall", "--purge"], ("uninstall", {"purge": True})),
    ],
)
def test_dispatch(recorded, argv, expected):
    assert cli.main(argv) == 0
    assert recorded == [expected]


def test_doctor_exit_code_passes_through(recorded):
    assert cli.main(["doctor"]) == 3


def test_version(capsys):
    assert cli.main(["version"]) == 0
    assert bridge.__version__ in capsys.readouterr().out


def test_no_command_and_bad_flag_are_usage_errors(capsys):
    assert cli.main([]) == 2
    assert cli.main(["setup", "--bogus"]) == 2
    assert cli.main(["--help"]) == 0


def test_serve(monkeypatch):
    cfg = config.Config(port=1234)
    seen = []
    monkeypatch.setattr(config, "load_config", lambda path=None: cfg)
    monkeypatch.setattr(server, "serve", lambda c: seen.append(c))
    assert cli.main(["serve"]) == 0
    assert seen == [cfg]


def _task(tid: str, state: TaskState, desc: str, age_s: float) -> Task:
    spec = TaskSpec(
        harness=Harness.CURSOR,
        description=desc,
        success_criteria=["x"],
        verification=["true"],
        repo_path="/tmp",
    )
    return Task(id=tid, spec=spec, state=state, created_at=time.time() - age_s)


@pytest.fixture
def fake_store(bridge_home, monkeypatch):
    tasks = [
        _task("t-run", TaskState.RUNNING, "Add a flag\nsecond line " + "x" * 100, 125),
        _task("t-done", TaskState.SUCCEEDED, "Old work", 7200),
    ]
    opened = []

    class FakeStore:
        def __init__(self, path):
            opened.append(path)

        def list(self, state=None):
            return list(tasks)

    monkeypatch.setattr(store_mod, "TaskStore", FakeStore)
    (bridge_home / "bridge.db").write_bytes(b"")
    return SimpleNamespace(opened=opened)


def test_status_active_only(fake_store, bridge_home, capsys):
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert fake_store.opened == [bridge_home / "bridge.db"]
    assert "t-run" in out and "cursor" in out and "running" in out and "2m" in out
    assert "Add a flag second line" in out and "…" in out
    assert "t-done" not in out


def test_status_all(fake_store, capsys):
    assert cli.main(["status", "--all"]) == 0
    out = capsys.readouterr().out
    assert "t-done" in out and "succeeded" in out and "2h" in out


def test_status_without_db(bridge_home, capsys):
    assert cli.main(["status"]) == 0
    assert "no tasks" in capsys.readouterr().out
