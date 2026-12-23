"""bridge CLI argument parsing and dispatch (all backends faked)."""

from __future__ import annotations

import pytest

import bridge
from bridge import cli, config, doctor, install, server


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
