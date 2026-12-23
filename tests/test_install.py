"""bridge setup / uninstall against a fake home folder and fake subprocesses."""

from __future__ import annotations

import json
import plistlib
import stat
import subprocess
from pathlib import Path

import pytest

import bridge
from bridge import config, doctor, install

BRIDGE_EXE = "/fake/tools/bin/bridge"


class FakeSystem:
    def __init__(self, tmp: Path) -> None:
        self.calls: list[list[str]] = []
        self.which: dict[str, str] = {
            "claude": "/fake/claude-bin/claude",
            "agent": "/fake/cursor-bin/agent",
            "git": "/usr/bin/git",
            "sandbox-exec": "/usr/bin/sandbox-exec",
            "bridge": "/fake/tools/bin/bridge",
        }
        self.fail_prefixes: list[list[str]] = []
        self.skills_src = tmp / "pkg-skills"

    def run(self, argv: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        for prefix in self.fail_prefixes:
            if argv[: len(prefix)] == prefix:
                return subprocess.CompletedProcess(argv, 1, "", "nope")
        if argv[1:] == ["status"]:
            return subprocess.CompletedProcess(argv, 0, "✓ Logged in as someone\n", "")
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    def calls_starting(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


@pytest.fixture
def fake(tmp_path, monkeypatch) -> FakeSystem:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRIDGE_HOME", str(home / ".bridge"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    fs = FakeSystem(tmp_path)

    def no_real_subprocess(*a, **k):
        raise AssertionError(f"real subprocess attempted: {a}")

    monkeypatch.setattr(subprocess, "run", no_real_subprocess)
    monkeypatch.setattr(subprocess, "Popen", no_real_subprocess)
    monkeypatch.setattr(doctor, "_run", fs.run)
    monkeypatch.setattr(doctor, "_which", lambda name: fs.which.get(name))
    monkeypatch.setattr(doctor, "_http_get", lambda url, headers, timeout=3.0: 200)
    monkeypatch.setattr(doctor, "skills_source", lambda: fs.skills_src)
    monkeypatch.setattr(install, "_sleep", lambda s: None)
    monkeypatch.setattr(config, "load_config", lambda path=None: config.Config())
    monkeypatch.setattr(config, "default_config_toml", lambda: "# bridge config\nport = 7878\n")
    assert Path.home() == home
    return fs


def make_skills(src: Path, *names: str) -> None:
    for name in names:
        d = src / name
        (d / "references").mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\n---\nbody\n")
        (d / "references" / "x.md").write_text("ref\n")


def home() -> Path:
    return Path.home()


def token() -> str:
    return (home() / ".bridge" / "token").read_text().strip()


# --- setup -------------------------------------------------------------------------------------


def test_setup_creates_home_files(fake):
    assert install.setup() == 0
    b = home() / ".bridge"
    for d in ("tasks", "worktrees", "run", "logs"):
        assert (b / d).is_dir()
    assert (b / "config.toml").read_text().startswith("# bridge config")
    tok = b / "token"
    assert stat.S_IMODE(tok.stat().st_mode) == 0o600
    assert len(token()) >= 32


def test_setup_keeps_existing_config_and_token(fake):
    b = home() / ".bridge"
    b.mkdir()
    (b / "config.toml").write_text("port = 9999\n")
    (b / "token").write_text("existing-token\n")
    install.setup()
    assert (b / "config.toml").read_text() == "port = 9999\n"
    assert token() == "existing-token"


def test_launchd_plist_and_bootstrap(fake):
    assert install.setup() == 0
    plist = home() / "Library/LaunchAgents/io.github.achintyax.agent-bridge.plist"
    data = plistlib.loads(plist.read_bytes())
    assert data["Label"] == "io.github.achintyax.agent-bridge"
    assert data["ProgramArguments"] == ["/fake/tools/bin/bridge", "serve"]
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["StandardOutPath"].startswith(str(home() / ".bridge" / "logs"))
    assert data["StandardErrorPath"].startswith(str(home() / ".bridge" / "logs"))
    path_dirs = data["EnvironmentVariables"]["PATH"].split(":")
    for d in ("/fake/claude-bin", "/fake/cursor-bin", "/usr/bin"):
        assert d in path_dirs
    assert len(path_dirs) == len(set(path_dirs))
    lc = fake.calls_starting("launchctl")
    assert lc[0][:2] == ["launchctl", "print"] and lc[0][2].endswith("/io.github.achintyax.agent-bridge")
    assert lc[1][:2] == ["launchctl", "bootout"]  # fake `print` says loaded, plist is new
    assert lc[2][:2] == ["launchctl", "bootstrap"] and lc[2][2].startswith("gui/")
    assert lc[2][3] == str(plist)


def test_rerun_leaves_running_server_alone(fake):
    assert install.setup() == 0
    fake.calls.clear()
    assert install.setup() == 0  # same plist, service loaded: no restart (running tasks survive)
    assert [c[1] for c in fake.calls_starting("launchctl")] == ["print"]


def test_rerun_restarts_when_plist_changed(fake):
    assert install.setup() == 0
    fake.which["claude"] = "/elsewhere/bin/claude"  # PATH in the plist changes
    fake.calls.clear()
    assert install.setup() == 0
    assert [c[1] for c in fake.calls_starting("launchctl")] == ["print", "bootout", "bootstrap"]


def test_rerun_starts_service_that_is_not_loaded(fake):
    assert install.setup() == 0
    fake.fail_prefixes.append(["launchctl", "print"])
    fake.calls.clear()
    assert install.setup() == 0
    assert [c[1] for c in fake.calls_starting("launchctl")] == ["print", "bootstrap"]  # no bootout


def test_setup_no_start_skips_launchctl(fake, monkeypatch):
    monkeypatch.setattr(doctor, "_http_get", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    assert install.setup(start_service=False) == 0  # server check ignored with --no-start
    assert fake.calls_starting("launchctl") == []
    assert (home() / "Library/LaunchAgents/io.github.achintyax.agent-bridge.plist").exists()


def test_bootstrap_failure_is_reported(fake):
    fake.fail_prefixes.append(["launchctl", "bootstrap"])
    assert install.setup() == 1
    assert len(fake.calls_starting("launchctl", "bootstrap")) == 2  # one retry


def test_claude_mcp_add_exact_argv(fake):
    install.setup()
    claude = "/fake/claude-bin/claude"
    assert [claude, "mcp", "remove", "--scope", "user", "bridge"] in fake.calls
    adds = fake.calls_starting(claude, "mcp", "add-json")
    assert len(adds) == 1
    assert adds[0][:6] == [claude, "mcp", "add-json", "--scope", "user", "bridge"]
    assert json.loads(adds[0][6]) == {
        "type": "stdio",
        "command": BRIDGE_EXE,
        "args": ["mcp"],
        "env": {"BRIDGE_TASK_TOKEN": "${BRIDGE_TASK_TOKEN:-}"},  # literal: Claude expands it per process
    }
    assert token() not in " ".join(adds[0])
    remove_i = fake.calls.index([claude, "mcp", "remove", "--scope", "user", "bridge"])
    assert remove_i < fake.calls.index(adds[0])


def test_claude_skipped_when_not_installed(fake, capsys):
    del fake.which["claude"]
    install.setup()
    assert not any("mcp" in c for c in fake.calls)
    assert "Claude Code" in capsys.readouterr().out


def test_cursor_mcp_merge_preserves_and_backs_up(fake):
    cursor = home() / ".cursor"
    cursor.mkdir()
    original = {
        "mcpServers": {"other": {"command": "npx", "args": ["x"]}, "bridge": {"url": "old"}},
        "someKey": {"keep": True},
    }
    (cursor / "mcp.json").write_text(json.dumps(original))
    install.setup()
    data = json.loads((cursor / "mcp.json").read_text())
    assert data["someKey"] == {"keep": True}
    assert data["mcpServers"]["other"] == {"command": "npx", "args": ["x"]}
    assert data["mcpServers"]["bridge"] == {
        "command": BRIDGE_EXE,
        "args": ["mcp"],
        "env": {"BRIDGE_TASK_TOKEN": "${env:BRIDGE_TASK_TOKEN}"},
    }
    assert token() not in (cursor / "mcp.json").read_text()
    backups = list(cursor.glob("mcp.json.bak-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text()) == original


def test_cursor_mcp_created_when_missing(fake):
    (home() / ".cursor").mkdir()
    install.setup()
    data = json.loads((home() / ".cursor/mcp.json").read_text())
    assert list(data["mcpServers"]) == ["bridge"]
    assert list((home() / ".cursor").glob("mcp.json.bak-*")) == []


def test_cursor_created_when_only_agent_installed(fake):
    install.setup()
    assert (home() / ".cursor/mcp.json").exists()


def test_cursor_skipped_when_absent(fake):
    del fake.which["agent"]
    install.setup()
    assert not (home() / ".cursor").exists()


def test_cursor_invalid_json_untouched(fake):
    (home() / ".cursor").mkdir()
    (home() / ".cursor/mcp.json").write_text("{not json")
    assert install.setup() == 1
    assert (home() / ".cursor/mcp.json").read_text() == "{not json"


def test_skills_copied_with_version(fake):
    make_skills(fake.skills_src, "bridge-delegate", "bridge-status")
    (fake.skills_src / "not-ours").mkdir(parents=True)
    skills = home() / ".claude/skills"
    (skills / "user-skill").mkdir(parents=True)
    (skills / "user-skill/SKILL.md").write_text("mine")
    (skills / "bridge-delegate").mkdir()
    (skills / "bridge-delegate/stale.md").write_text("old")

    assert install.setup() == 0
    for name in ("bridge-delegate", "bridge-status"):
        assert (skills / name / "SKILL.md").exists()
        assert (skills / name / "references/x.md").exists()
        assert (skills / name / ".bridge-version").read_text().strip() == bridge.__version__
    assert not (skills / "bridge-delegate/stale.md").exists()
    assert not (skills / "not-ours").exists()
    assert (skills / "user-skill/SKILL.md").read_text() == "mine"


def test_setup_is_idempotent(fake):
    make_skills(fake.skills_src, "bridge-delegate")
    (home() / ".cursor").mkdir()
    (home() / ".cursor/mcp.json").write_text(json.dumps({"mcpServers": {"x": {"url": "u"}}}))
    assert install.setup() == 0
    tok = token()
    snapshot = {
        p: p.read_bytes() for p in home().rglob("*") if p.is_file() and "bak-" not in p.name
    }
    assert install.setup() == 0
    assert token() == tok
    after = {p: p.read_bytes() for p in home().rglob("*") if p.is_file() and "bak-" not in p.name}
    assert after == snapshot
    assert len(list((home() / ".cursor").glob("mcp.json.bak-*"))) == 1  # no backup when unchanged


# --- uninstall ---------------------------------------------------------------------------------


def test_uninstall_reverses_setup(fake):
    make_skills(fake.skills_src, "bridge-delegate")
    (home() / ".cursor").mkdir()
    (home() / ".cursor/mcp.json").write_text(json.dumps({"mcpServers": {"x": {"url": "u"}}, "k": 1}))
    user_skill = home() / ".claude/skills/bridge-mine"  # no .bridge-version: not ours
    user_skill.mkdir(parents=True)
    install.setup()
    fake.calls.clear()

    assert install.uninstall() == 0
    assert not (home() / "Library/LaunchAgents/io.github.achintyax.agent-bridge.plist").exists()
    assert fake.calls_starting("launchctl", "bootout")
    assert ["/fake/claude-bin/claude", "mcp", "remove", "--scope", "user", "bridge"] in fake.calls
    data = json.loads((home() / ".cursor/mcp.json").read_text())
    assert data == {"mcpServers": {"x": {"url": "u"}}, "k": 1}
    assert len(list((home() / ".cursor").glob("mcp.json.bak-*"))) == 2  # setup + uninstall
    assert not (home() / ".claude/skills/bridge-delegate").exists()
    assert user_skill.exists()
    assert (home() / ".bridge/token").exists()  # kept without --purge


def test_uninstall_when_nothing_installed(fake):
    assert install.uninstall() == 0


def test_uninstall_purge_deletes_home(fake):
    install.setup()
    assert install.uninstall(purge=True) == 0
    assert not (home() / ".bridge").exists()


@pytest.mark.parametrize("target", ["/", "outside", "home"])
def test_purge_refuses_unsafe_bridge_home(fake, monkeypatch, tmp_path, target):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("x")
    path = {"/": "/", "outside": str(outside), "home": str(home())}[target]
    monkeypatch.setenv("BRIDGE_HOME", path)
    deleted: list = []
    monkeypatch.setattr(install.shutil, "rmtree", lambda p, *a, **k: deleted.append(p))
    assert install.uninstall(purge=True) == 1
    assert deleted == []
    assert (outside / "precious").exists()


# --- Pi ----------------------------------------------------------------------------------------

@pytest.fixture
def pi(fake) -> FakeSystem:
    fake.which.update({"pi": "/fake/pi-bin/pi", "node": "/fake/node-bin/node"})
    return fake


def test_pi_skipped_when_absent(fake, capsys):
    make_skills(fake.skills_src, "bridge-delegate")
    assert install.setup() == 0
    assert not (home() / ".pi").exists()
    assert "Pi: not installed" in capsys.readouterr().out


def test_pi_mcp_created_private_without_task_header(pi):
    assert install.setup() == 0
    f = home() / ".pi/agent/mcp.json"
    assert json.loads(f.read_text()) == {
        "mcpServers": {"bridge": {"command": BRIDGE_EXE, "args": ["mcp"], "exposure": "direct"}}
    }
    assert stat.S_IMODE(f.stat().st_mode) == 0o600  # new file: private, like other servers' secrets
    assert list(f.parent.glob("mcp.json.bak-*")) == []


def test_pi_mcp_merge_preserves_and_backs_up(pi):
    agent = home() / ".pi/agent"
    agent.mkdir(parents=True)
    original = {"mcpServers": {"gh": {"command": "gh-mcp"}, "bridge": {"url": "old"}}, "settings": {"x": 1}}
    (agent / "mcp.json").write_text(json.dumps(original))
    (agent / "mcp.json").chmod(0o640)
    install.setup()
    data = json.loads((agent / "mcp.json").read_text())
    assert data["settings"] == {"x": 1}
    assert data["mcpServers"]["gh"] == {"command": "gh-mcp"}
    assert data["mcpServers"]["bridge"]["exposure"] == "direct"
    assert "env" not in data["mcpServers"]["bridge"]  # Pi refuses unset variables
    assert stat.S_IMODE((agent / "mcp.json").stat().st_mode) == 0o640  # the user's mode is kept
    backups = list(agent.glob("mcp.json.bak-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text()) == original


def test_pi_config_folder_without_cli_still_configured(fake):
    (home() / ".pi/agent").mkdir(parents=True)
    install.setup()
    assert (home() / ".pi/agent/mcp.json").exists()


def test_pi_invalid_mcp_json_untouched(pi):
    agent = home() / ".pi/agent"
    agent.mkdir(parents=True)
    (agent / "mcp.json").write_text("{nope")
    assert install.setup() == 1
    assert (agent / "mcp.json").read_text() == "{nope"


def test_pi_skills_installed_next_to_the_users(pi):
    make_skills(pi.skills_src, "bridge-delegate", "bridge-status")
    mine = home() / ".pi/agent/skills/grill-me"
    mine.mkdir(parents=True)
    assert install.setup() == 0
    skills = home() / ".pi/agent/skills"
    for name in ("bridge-delegate", "bridge-status"):
        assert (skills / name / "SKILL.md").exists()
        assert (skills / name / ".bridge-version").read_text().strip() == bridge.__version__
    assert mine.is_dir()
    assert (home() / ".claude/skills/bridge-delegate/SKILL.md").exists()  # Claude's copy too


def test_launchd_path_has_pi_and_node(pi):
    install.setup()
    plist = plistlib.loads((home() / "Library/LaunchAgents/io.github.achintyax.agent-bridge.plist").read_bytes())
    path = plist["EnvironmentVariables"]["PATH"].split(":")
    assert "/fake/pi-bin" in path and "/fake/node-bin" in path


def test_pi_setup_is_idempotent(pi):
    make_skills(pi.skills_src, "bridge-delegate")
    assert install.setup() == 0
    snapshot = {p: p.read_bytes() for p in (home() / ".pi").rglob("*") if p.is_file()}
    assert install.setup() == 0
    assert {p: p.read_bytes() for p in (home() / ".pi").rglob("*") if p.is_file()} == snapshot


def test_uninstall_removes_pi_entry_and_skills_only(pi):
    make_skills(pi.skills_src, "bridge-delegate")
    agent = home() / ".pi/agent"
    agent.mkdir(parents=True)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"gh": {"command": "gh-mcp"}}}))
    mine = agent / "skills/bridge-mine"  # no .bridge-version: not Bridge's
    mine.mkdir(parents=True)
    install.setup()

    assert install.uninstall() == 0
    assert json.loads((agent / "mcp.json").read_text()) == {"mcpServers": {"gh": {"command": "gh-mcp"}}}
    assert not (agent / "skills/bridge-delegate").exists()
    assert mine.is_dir()


def test_uninstall_without_pi_leaves_no_pi_folder(fake):
    assert install.uninstall() == 0
    assert not (home() / ".pi").exists()


# --- token kept out of harness configs, rotation -----------------------------------------------


def test_setup_migrates_old_entries_and_rotates_exposed_token(fake, capsys):
    b = home() / ".bridge"
    b.mkdir()
    (b / "token").write_text("old-exposed-token\n")
    (home() / ".cursor").mkdir()
    old = {"mcpServers": {"bridge": {"url": "http://127.0.0.1:7878/mcp",
                                     "headers": {"Authorization": "Bearer old-exposed-token"}}}}  # fmt: skip
    (home() / ".cursor/mcp.json").write_text(json.dumps(old))
    assert install.setup() == 0
    new = token()
    assert new != "old-exposed-token" and len(new) >= 32
    assert stat.S_IMODE((b / "token").stat().st_mode) == 0o600
    assert "old-exposed-token" not in (home() / ".cursor/mcp.json").read_text()
    out = capsys.readouterr().out
    assert "rotated the Bridge token" in out and str(home() / ".cursor/mcp.json") in out
    assert new not in out and "old-exposed-token" not in out
    assert doctor.token_exposures(new) == []


def test_clean_rerun_keeps_the_token(fake, capsys):
    install.setup()
    first = token()
    capsys.readouterr()
    install.setup()
    assert token() == first
    assert "rotated" not in capsys.readouterr().out


def test_setup_rotates_a_token_found_only_in_claude_config(fake, capsys):
    """An older Claude Code entry (an http URL entry with the bearer header) in ~/.claude.json."""
    b = home() / ".bridge"
    b.mkdir()
    (b / "token").write_text("old-claude-token\n")
    old = {"mcpServers": {"bridge": {"type": "http", "url": "http://127.0.0.1:7878/mcp",
                                     "headers": {"Authorization": "Bearer old-claude-token"}}}}  # fmt: skip
    (home() / ".claude.json").write_text(json.dumps(old))
    assert install.setup() == 0
    new = token()
    assert new != "old-claude-token"
    claude = "/fake/claude-bin/claude"
    assert [claude, "mcp", "remove", "--scope", "user", "bridge"] in fake.calls  # the old entry goes
    add = fake.calls_starting(claude, "mcp", "add-json")[0]
    assert new not in " ".join(add) and "old-claude-token" not in " ".join(add)
    out = capsys.readouterr().out
    assert str(home() / ".claude.json") in out and "Restart open" in out
    assert doctor.token_exposures(new) == []


def test_setup_rotates_a_token_left_in_a_backup(fake, capsys):
    """An old entry survives in a .bak-* copy (e.g. from an uninstall before upgrading)."""
    b = home() / ".bridge"
    b.mkdir()
    (b / "token").write_text("old-backed-up-token\n")
    (home() / ".cursor").mkdir()
    (home() / ".cursor/mcp.json.bak-20261201-101010").write_text('{"Authorization": "Bearer old-backed-up-token"}')
    assert install.setup() == 0
    assert token() != "old-backed-up-token"
    assert ".cursor/mcp.json.bak-20261201-101010" in capsys.readouterr().out


def test_rotate_token_flag(fake, capsys):
    install.setup()
    first = token()
    capsys.readouterr()
    assert install.setup(rotate=True) == 0
    assert token() != first
    out = capsys.readouterr().out
    assert "rotated the Bridge token" in out
    assert "Restart open" not in out  # every entry already reads the token per request
    assert not list((home() / ".bridge").glob(".token.tmp-*"))


def test_no_config_holds_the_token_after_setup(fake):
    (home() / ".cursor").mkdir()
    fake.which.update({"pi": "/fake/pi-bin/pi", "node": "/fake/node-bin/node"})
    install.setup()
    for f in (home() / ".cursor/mcp.json", home() / ".pi/agent/mcp.json"):
        assert token() not in f.read_text()
    claude_add = fake.calls_starting("/fake/claude-bin/claude", "mcp", "add-json")[0]
    assert token() not in " ".join(claude_add)
