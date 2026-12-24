"""bridge doctor with faked subprocesses, HTTP and home folder."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import bridge
from bridge import config, doctor

RELAY_ENTRY = {"command": "/x/bridge", "args": ["mcp"], "env": {"BRIDGE_TASK_TOKEN": "${env:BRIDGE_TASK_TOKEN}"}}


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
        self.api_status: int | None = None  # /api/* answer, when it differs from /health's
        self.urls: list[tuple[str, dict[str, str]]] = []

    def run(self, argv: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        rc, out = self.results.get(tuple(argv), (1, ""))
        return subprocess.CompletedProcess(argv, rc, out, "")

    def http(self, url: str, headers: dict[str, str], timeout: float = 3.0) -> int:
        self.last_url, self.last_headers = url, headers
        self.urls.append((url, headers))
        if "/api/" in url and self.api_status is not None:
            return self.api_status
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
    monkeypatch.delenv("CODEX_HOME", raising=False)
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
        json.dumps({"mcpServers": {"bridge": RELAY_ENTRY}})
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
    # Pi and Codex are optional: this machine has neither, which is only a warning.
    not_ok = {c.name for c in checks if not c.ok}
    assert not_ok == {"Pi coding agent", "Pi MCP entry", "Codex CLI", "Codex MCP entry"}, [
        c for c in checks if not c.ok
    ]
    assert "Codex skills" not in by_name(checks)
    assert all(c.warning for c in checks if not c.ok)
    assert "Pi skills" not in by_name(checks)
    c = by_name(checks)
    assert "2.1.0 (Claude Code)" in c["Claude Code CLI"].detail
    assert "2026.01.01" in c["Cursor Agent CLI"].detail
    assert fake.urls[:2] == [
        ("http://127.0.0.1:7878/health", {}),  # open: is anything there?
        ("http://127.0.0.1:7878/api/tasks?scope=active", {"Authorization": "Bearer tok"}),  # token accepted?
    ]
    assert c["Token"].ok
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
    fake.api_status = 401  # alive, but started with another token (e.g. before a rotation)
    c = by_name(doctor.run_checks())["Server"]
    assert not c.ok and "401" in c.detail and "older token" in c.detail
    assert "launchctl kickstart -k" in c.fix and "fails running tasks" in c.fix


@pytest.mark.parametrize("status", [404, 500])
def test_server_api_error_fails(fake, status):
    """/health alone can be another program on the port, or a Bridge whose task API is broken."""
    fake.api_status = status
    c = by_name(doctor.run_checks())["Server"]
    assert not c.ok and f"/api/tasks returned HTTP {status}" in c.detail


def test_http_get_never_follows_a_redirect_with_the_token() -> None:
    """Something else answering on the port must not be able to bounce the bearer token onward."""
    import http.server
    import threading

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Bounce(Target):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

    bounce = http.server.HTTPServer(("127.0.0.1", 0), Bounce)
    for srv in (target, bounce):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        auth = {"Authorization": "Bearer s3cret"}
        status = doctor._http_get(f"http://127.0.0.1:{bounce.server_port}/api/tasks", auth)
        assert status == 302 and seen == []
        from bridge import cli

        req = urllib.request.Request(f"http://127.0.0.1:{bounce.server_port}/x", headers=auth)
        with pytest.raises(urllib.error.HTTPError):
            cli.local_opener().open(req, timeout=3)
        assert seen == []
    finally:
        for srv in (target, bounce):
            srv.shutdown()
            srv.server_close()


def test_urls_bracket_ipv6() -> None:
    from bridge.config import Config

    assert doctor.mcp_url(Config(host="::1", port=7878)) == "http://[::1]:7878/mcp"
    assert doctor.mcp_url(Config(host="127.0.0.1", port=9)) == "http://127.0.0.1:9/mcp"


def test_server_check_uses_bracketed_ipv6(fake, monkeypatch) -> None:
    from bridge.config import Config

    urls: list[str] = []
    monkeypatch.setattr(doctor, "_http_get", lambda url, headers, timeout=3.0: urls.append(url) or 200)
    monkeypatch.setattr(doctor, "read_token", lambda: "tok")
    assert doctor._server_check(Config(host="::1", port=7878)).ok
    assert urls == ["http://[::1]:7878/health", "http://[::1]:7878/api/tasks?scope=active"]


def test_claude_entry_type_read_through_ansi(fake):
    out = "bridge:\n  \x1b[1mType:\x1b[0m http\n"
    fake.results[("/x/claude", "mcp", "get", "bridge")] = (0, out)
    c = by_name(doctor.run_checks())["Claude MCP entry"]
    assert not c.ok and "older http entry" in c.detail


def test_server_health_error(fake):
    fake.http_status = 500
    c = by_name(doctor.run_checks())["Server"]
    assert not c.ok and "HTTP 500" in c.detail


@pytest.mark.parametrize(
    "where",
    [".claude.json", ".cursor/mcp.json", ".cursor/mcp.json.bak-20261201-101010", ".pi/agent/mcp.json.bak-1",
     ".claude.json.backup", ".claude/backups/.claude.json.backup.1766000000"],
)
def test_token_in_a_harness_config_fails(fake, where):
    """Setup's own .bak-* copies and Claude Code's backups count: workers can read them too."""
    f = Path.home() / where
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"mcpServers": {"bridge": {"headers": {"Authorization": "Bearer tok"}}}}))
    c = by_name(doctor.run_checks())["Token"]
    assert not c.ok and not c.warning and str(f) in c.detail and "rotates the token" in c.fix
    assert "tok\n" not in c.detail


def test_claude_entry_older_http_type_fails(fake):
    out = "bridge:\n  Scope: User config\n  Type: http\n  URL: http://127.0.0.1:7878/mcp\n"
    fake.results[("/x/claude", "mcp", "get", "bridge")] = (0, out)
    c = by_name(doctor.run_checks())["Claude MCP entry"]
    assert not c.ok and "older http entry" in c.detail and c.fix == "bridge setup"
    fake.results[("/x/claude", "mcp", "get", "bridge")] = (0, "bridge:\n  Type: stdio\n  Command: /x/bridge\n")
    assert by_name(doctor.run_checks())["Claude MCP entry"].ok


def test_claude_mcp_entry_missing(fake):
    fake.results[("/x/claude", "mcp", "get", "bridge")] = (1, "")
    c = by_name(doctor.run_checks())["Claude MCP entry"]
    assert not c.ok and c.fix == "bridge setup"


def test_cursor_entry_missing_or_wrong(fake):
    f = Path.home() / ".cursor/mcp.json"
    f.write_text(json.dumps({"mcpServers": {}}))
    assert not by_name(doctor.run_checks())["Cursor MCP entry"].ok
    f.write_text(json.dumps({"mcpServers": {"bridge": {"url": "http://127.0.0.1:1/mcp"}}}))
    c = by_name(doctor.run_checks())["Cursor MCP entry"]
    assert not c.ok and "older URL entry" in c.detail
    f.write_text(json.dumps({"mcpServers": {"bridge": {"command": "/x/other", "args": []}}}))
    c = by_name(doctor.run_checks())["Cursor MCP entry"]
    assert not c.ok and "expected `bridge mcp`" in c.detail
    f.write_text(json.dumps({"mcpServers": {"bridge": {"command": "/tmp/notbridge", "args": ["mcp"]}}}))
    c = by_name(doctor.run_checks())["Cursor MCP entry"]
    assert not c.ok and "expected `bridge mcp`" in c.detail  # the file must be named bridge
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


# --- Pi (optional harness) ---------------------------------------------------------------------

PI_URL = "http://127.0.0.1:7878/mcp"
PI_AUTH = ("/x/pi", "auth", "check", "--provider", "openrouter", "--json", "--no-refresh")


@pytest.fixture
def pi(fake, monkeypatch) -> Fake:
    """The fake machine plus a fully set-up Pi."""
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    fake.which.update({"pi": "/x/pi", "node": "/x/node"})
    fake.results.update(
        {
            ("/x/pi", "--version"): (0, "1.11.0\n"),
            ("/x/node", "--version"): (0, "v26.13.1\n"),
            PI_AUTH: (0, '{"status":"ready","provider":"openrouter","authType":"oauth"}\n'),
        }
    )
    agent = Path.home() / ".pi/agent"
    (agent / "skills/bridge-delegate").mkdir(parents=True)
    (agent / "skills/bridge-delegate/.bridge-version").write_text(bridge.__version__ + "\n")
    (agent / "settings.json").write_text(json.dumps({"defaultProvider": "openrouter", "defaultModel": "m"}))
    entry = {"command": "/x/bridge", "args": ["mcp"], "exposure": "direct"}
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"bridge": entry}}))
    return fake


def test_pi_all_green(pi):
    checks = doctor.run_checks()
    assert all(c.ok for c in checks if not c.name.startswith("Codex")), [c for c in checks if not c.ok]
    c = by_name(checks)
    assert c["Pi coding agent"].detail == "pi 1.11.0; openrouter ready"
    assert "Pi coding agent" in c["At least one harness usable"].detail
    assert "Pi version" not in c
    assert c["Pi skills"].ok
    assert list(PI_AUTH) in pi.calls  # --no-refresh: doctor never writes ~/.pi/agent


def test_pi_logged_out_is_warning_while_others_work(pi):
    pi.results[PI_AUTH] = (1, '{"status":"not_ready","provider":"openrouter","reason":"no_credentials"}\n')
    checks = doctor.run_checks()
    c = by_name(checks)["Pi coding agent"]
    assert not c.ok and c.warning
    assert "not_ready (no_credentials)" in c.detail
    assert c.fix == "pi auth login openrouter"
    assert doctor.failed(checks) == []


def test_pi_alone_is_enough(pi):
    del pi.which["claude"], pi.which["agent"]
    c = by_name(doctor.run_checks())
    assert c["At least one harness usable"].ok
    assert c["At least one harness usable"].detail == "Pi coding agent"
    assert c["Claude Code CLI"].warning and c["Cursor Agent CLI"].warning


def test_pi_broken_and_nothing_else_fails(pi):
    del pi.which["claude"], pi.which["agent"]
    pi.results[PI_AUTH] = (2, '{"status":"invalid","provider":"openrouter"}\n')
    checks = doctor.run_checks()
    c = by_name(checks)
    assert not c["At least one harness usable"].ok
    assert not c["Pi coding agent"].warning
    assert c["Pi coding agent"] in doctor.failed(checks)


def test_pi_old_node(pi):
    pi.results[("/x/node", "--version")] = (0, "v20.11.0\n")
    c = by_name(doctor.run_checks())["Pi coding agent"]
    assert not c.ok and "Node 20.11.0" in c.detail and "22.19" in c.fix


def test_pi_prefers_its_own_node(pi, monkeypatch, tmp_path):
    own = tmp_path / "data/pi-node/current/bin/node"
    own.parent.mkdir(parents=True)
    own.write_text("#!/bin/sh\n")
    own.chmod(0o755)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    pi.results[(str(own), "--version")] = (0, "v22.19.0\n")
    pi.results[("/x/node", "--version")] = (0, "v18.0.0\n")
    assert by_name(doctor.run_checks())["Pi coding agent"].ok


def test_pi_untested_version_is_a_warning(pi):
    pi.results[("/x/pi", "--version")] = (0, "2.0.1\n")
    checks = doctor.run_checks()
    c = by_name(checks)
    assert c["Pi coding agent"].ok
    assert not c["Pi version"].ok and c["Pi version"].warning
    assert "2.0.1" in c["Pi version"].detail
    assert doctor.failed(checks) == []


def test_pi_model_from_bridge_config(pi, monkeypatch):
    monkeypatch.setattr(config, "load_config", lambda path=None: config.Config(pi_model="anthropic/x"))
    argv = ("/x/pi", "auth", "check", "--model", "anthropic/x", "--json", "--no-refresh")
    pi.results[argv] = (0, '{"status":"ready","provider":"anthropic"}\n')
    assert by_name(doctor.run_checks())["Pi coding agent"].detail == "pi 1.11.0; anthropic ready"


def test_pi_without_default_model(pi):
    (Path.home() / ".pi/agent/settings.json").write_text("{}")
    c = by_name(doctor.run_checks())["Pi coding agent"]
    assert not c.ok and "no default model" in c.detail and "pi_model" in c.fix


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        (None, "no `bridge` server"),
        ({"url": PI_URL, "exposure": "direct"}, "older URL entry"),
        ({"command": "/x/bridge", "args": ["mcp"]}, "exposure: direct"),
        (
            {"command": "/x/bridge", "args": ["mcp"], "exposure": "direct", "env": {"BRIDGE_TASK_TOKEN": "${X}"}},
            "BRIDGE_TASK_TOKEN",
        ),
    ],
)
def test_pi_mcp_entry_problems(pi, entry, why):
    servers = {"bridge": entry} if entry else {}
    (Path.home() / ".pi/agent/mcp.json").write_text(json.dumps({"mcpServers": servers}))
    c = by_name(doctor.run_checks())["Pi MCP entry"]
    assert not c.ok and not c.warning and why in c.detail and c.fix == "bridge setup"


def test_pi_mcp_file_missing_or_garbage(pi):
    f = Path.home() / ".pi/agent/mcp.json"
    f.write_text("garbage")
    assert "unreadable" in by_name(doctor.run_checks())["Pi MCP entry"].detail
    f.unlink()
    assert "missing" in by_name(doctor.run_checks())["Pi MCP entry"].detail


def test_pi_skills_out_of_date(pi):
    (Path.home() / ".pi/agent/skills/bridge-delegate/.bridge-version").write_text("0.0.1\n")
    c = by_name(doctor.run_checks())["Pi skills"]
    assert not c.ok and "0.0.1" in c.detail


# --- Codex (optional harness) ------------------------------------------------------------------


@pytest.fixture
def codex(fake, monkeypatch) -> Fake:
    """The fake machine plus a fully set-up Codex."""
    fake.which["codex"] = "/x/codex"
    fake.results.update(
        {
            ("/x/codex", "--version"): (0, "codex-cli 0.80.0\n"),
            ("/x/codex", "login", "status"): (0, "Logged in using ChatGPT\n"),
        }
    )
    home = Path.home() / ".codex"
    (home / "skills/bridge-delegate").mkdir(parents=True)
    (home / "skills/bridge-delegate/.bridge-version").write_text(bridge.__version__ + "\n")
    (home / "config.toml").write_text(
        'model = "gpt-5"\n\n[mcp_servers.bridge]\ncommand = "/x/bridge"\nargs = ["mcp"]\n'
    )
    return fake


def test_codex_all_green(codex):
    checks = doctor.run_checks()
    c = by_name(checks)
    assert c["Codex CLI"].ok and c["Codex CLI"].detail == "codex-cli 0.80.0; logged in"
    assert c["Codex MCP entry"].ok
    assert c["Codex skills"].ok
    assert "Codex CLI" in c["At least one harness usable"].detail


def test_codex_logged_out_is_warning_while_others_work(codex):
    codex.results[("/x/codex", "login", "status")] = (1, "Not logged in\n")
    c = by_name(doctor.run_checks())["Codex CLI"]
    assert not c.ok and c.warning and c.fix == "codex login"


def test_codex_mcp_entry_problems(codex):
    f = Path.home() / ".codex/config.toml"
    f.write_text('[mcp_servers.bridge]\nurl = "http://127.0.0.1:7878/mcp"\n')
    assert "older URL entry" in by_name(doctor.run_checks())["Codex MCP entry"].detail
    f.write_text('[mcp_servers.bridge]\ncommand = "/x/bridge"\nargs = ["mcp"]\nenabled = false\n')
    assert "disabled" in by_name(doctor.run_checks())["Codex MCP entry"].detail
    f.write_text("not = [toml")
    assert "unreadable" in by_name(doctor.run_checks())["Codex MCP entry"].detail
    f.unlink()
    assert "missing" in by_name(doctor.run_checks())["Codex MCP entry"].detail


def test_codex_config_is_scanned_for_the_token(codex):
    (Path.home() / ".codex/config.toml").write_text('[mcp_servers.old]\nenv = { T = "tok" }\n')
    assert not by_name(doctor.run_checks())["Token"].ok
