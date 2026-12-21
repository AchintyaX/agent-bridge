"""bridge doctor with faked subprocesses, HTTP and home folder."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import bridge
from bridge import config, doctor


class Fake:
    def __init__(self) -> None:
        self.which: dict[str, str] = {
            "claude": "/x/claude",
            "agent": "/x/agent",
            "git": "/usr/bin/git",
            "sandbox-exec": "/usr/bin/sandbox-exec",
        }
        # argv tuple (without exe path dir) -> (rc, stdout)
        self.results: dict[tuple[str, ...], tuple[int, str]] = {
            ("/x/claude", "--version"): (0, "2.1.0 (Claude Code)\n"),
            ("/x/claude", "auth", "status"): (0, "{}\n"),
            ("/x/claude", "mcp", "get", "bridge"): (0, "bridge:\n"),
            ("/x/agent", "--version"): (0, "2026.01.01\n"),
            ("/x/agent", "status"): (0, "\x1b[32m✓ Logged in as someone\x1b[0m\n"),
        }
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []
        self.http_status: int | Exception = 200

    def run(self, argv: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        rc, out = self.results.get(tuple(argv), (1, ""))
        return subprocess.CompletedProcess(argv, rc, out, "")

    def http(self, url: str, headers: dict[str, str], timeout: float = 3.0) -> int:
        self.last_url, self.last_headers = url, headers
        if isinstance(self.http_status, Exception):
            raise self.http_status
        return self.http_status


@pytest.fixture
def fake(tmp_path, monkeypatch) -> Fake:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRIDGE_HOME", str(home / ".bridge"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    f = Fake()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("real subprocess"))
    monkeypatch.setattr(doctor, "_run", f.run)
    monkeypatch.setattr(doctor, "_which", lambda n: f.which.get(n))
    monkeypatch.setattr(doctor, "_http_get", f.http)
    monkeypatch.setattr(doctor, "skills_source", lambda: tmp_path / "pkg-skills")
    monkeypatch.setattr(config, "load_config", lambda path=None: config.Config())
    # A fully set-up machine:
    (home / ".bridge").mkdir()
    (home / ".bridge/token").write_text("tok\n")
    (home / ".cursor").mkdir()
    (home / ".cursor/mcp.json").write_text(
        json.dumps({"mcpServers": {"bridge": {"url": "http://127.0.0.1:7878/mcp"}}})
    )
    src = tmp_path / "pkg-skills/bridge-delegate"
    src.mkdir(parents=True)
    dest = home / ".claude/skills/bridge-delegate"
    dest.mkdir(parents=True)
    (dest / ".bridge-version").write_text(bridge.__version__ + "\n")
    return f


def by_name(checks: list[doctor.Check]) -> dict[str, doctor.Check]:
    return {c.name: c for c in checks}


def test_all_green(fake, capsys):
    checks = doctor.run_checks()
    assert doctor.failed(checks) == []
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]
    c = by_name(checks)
    assert "2.1.0 (Claude Code)" in c["Claude Code CLI"].detail
    assert "2026.01.01" in c["Cursor Agent CLI"].detail
    assert fake.last_url == "http://127.0.0.1:7878/health"
    assert fake.last_headers == {"Authorization": "Bearer tok"}
    assert all(t <= 30 for t in fake.timeouts)
    assert doctor.main() == 0
    assert "❌" not in capsys.readouterr().out


def test_no_model_calls(fake):
    doctor.run_checks()
    for argv in fake.calls:
        assert "-p" not in argv and "--print" not in argv


def test_claude_logged_out_is_warning_when_cursor_works(fake):
    fake.results[("/x/claude", "auth", "status")] = (1, "")
    c = by_name(doctor.run_checks())
    assert not c["Claude Code CLI"].ok and c["Claude Code CLI"].warning
    assert "/login" in c["Claude Code CLI"].fix
    assert c["At least one harness usable"].ok


def test_agent_not_logged_in(fake):
    fake.results[("/x/agent", "status")] = (0, "Not logged in\n")
    c = by_name(doctor.run_checks())
    assert not c["Cursor Agent CLI"].ok and c["Cursor Agent CLI"].warning
    assert c["Cursor Agent CLI"].fix == "agent login"


def test_no_harness_fails(fake, capsys):
    fake.results[("/x/claude", "auth", "status")] = (1, "")
    del fake.which["agent"]
    checks = doctor.run_checks()
    c = by_name(checks)
    assert not c["At least one harness usable"].ok
    assert not c["Claude Code CLI"].warning and not c["Cursor Agent CLI"].warning
    assert doctor.main() == 1
    assert "fix:" in capsys.readouterr().out


def test_api_key_is_warning_only(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    checks = doctor.run_checks()
    c = by_name(checks)["ANTHROPIC_API_KEY"]
    assert not c.ok and c.warning
    assert doctor.failed(checks) == []
    assert "sk-test" not in c.detail


def test_server_down(fake):
    fake.http_status = ConnectionRefusedError("refused")
    c = by_name(doctor.run_checks())["Server"]
    assert not c.ok and not c.warning
    assert "bridge setup" in c.fix and "launchctl kickstart" in c.fix


def test_server_rejects_token(fake):
    fake.http_status = 401
    c = by_name(doctor.run_checks())["Server"]
    assert not c.ok and "401" in c.detail


def test_claude_mcp_entry_missing(fake):
    fake.results[("/x/claude", "mcp", "get", "bridge")] = (1, "")
    c = by_name(doctor.run_checks())["Claude MCP entry"]
    assert not c.ok and c.fix == "bridge setup"


def test_cursor_entry_missing_or_wrong(fake):
    f = Path.home() / ".cursor/mcp.json"
    f.write_text(json.dumps({"mcpServers": {}}))
    assert not by_name(doctor.run_checks())["Cursor MCP entry"].ok
    f.write_text(json.dumps({"mcpServers": {"bridge": {"url": "http://127.0.0.1:1/mcp"}}}))
    assert not by_name(doctor.run_checks())["Cursor MCP entry"].ok
    f.write_text("garbage")
    assert not by_name(doctor.run_checks())["Cursor MCP entry"].ok


def test_cursor_absent_is_warning(fake):
    del fake.which["agent"]
    (Path.home() / ".cursor/mcp.json").unlink()
    (Path.home() / ".cursor").rmdir()
    c = by_name(doctor.run_checks())["Cursor MCP entry"]
    assert c.warning


def test_skills_version_mismatch(fake):
    (Path.home() / ".claude/skills/bridge-delegate/.bridge-version").write_text("0.0.1\n")
    c = by_name(doctor.run_checks())["Skills"]
    assert not c.ok and "0.0.1" in c.detail and c.fix == "bridge setup"


def test_skills_missing(fake):
    (Path.home() / ".claude/skills/bridge-delegate/.bridge-version").unlink()
    assert not by_name(doctor.run_checks())["Skills"].ok


def test_missing_tools_and_not_macos(fake, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    del fake.which["sandbox-exec"]
    c = by_name(doctor.run_checks())
    assert not c["macOS"].ok
    assert not c["sandbox-exec"].ok
    assert c["git"].ok


def test_broken_config_reported(fake, monkeypatch):
    def boom(path=None):
        raise ValueError("bad toml")

    monkeypatch.setattr(config, "load_config", boom)
    c = by_name(doctor.run_checks())
    assert not c["Config"].ok and "bad toml" in c["Config"].detail


def test_run_handles_missing_binary_and_timeout(monkeypatch):
    def raise_fnf(*a, **k):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "run", raise_fnf)
    assert doctor._run(["nope"]).returncode == 127

    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    assert doctor._run(["slow"]).returncode == 124
