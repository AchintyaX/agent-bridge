from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bridge import harness_config as hc
from bridge.protection import DEFAULT_CLAUDE_HARD_DENY, DEFAULT_CLAUDE_PERMISSION_DENY, DEFAULT_CURSOR_DENY


def test_claude_settings_protection_on(tmp_path):
    p = hc.write_claude_settings(tmp_path / "s" / "claude.json", protection=True, hard_deny=["No X"])
    data = json.loads(p.read_text())
    assert data == {
        "attribution": {"commit": "", "pr": ""},
        "autoMode": {"hard_deny": ["$defaults", "No X"]},
        "permissions": {"deny": DEFAULT_CLAUDE_PERMISSION_DENY},
    }
    assert "Bash(git push *)" in data["permissions"]["deny"]


def test_claude_settings_custom_permission_deny(tmp_path):
    p = hc.write_claude_settings(
        tmp_path / "c.json", protection=True, hard_deny=["No X"], permission_deny=["Bash(a *)", "Bash(a *)"]
    )
    assert json.loads(p.read_text())["permissions"] == {"deny": ["Bash(a *)"]}
    p = hc.write_claude_settings(tmp_path / "e.json", protection=True, hard_deny=["No X"], permission_deny=[])
    assert "permissions" not in json.loads(p.read_text())
    p = hc.write_claude_settings(tmp_path / "f.json", protection=False, hard_deny=["x"], permission_deny=["Bash(a *)"])
    assert "permissions" not in json.loads(p.read_text())


def test_claude_settings_protection_off_and_defaults(tmp_path):
    data = json.loads(hc.write_claude_settings(tmp_path / "c.json", protection=False, hard_deny=["x"]).read_text())
    assert data == {"attribution": {"commit": "", "pr": ""}}
    data = json.loads(
        hc.write_claude_settings(tmp_path / "d.json", protection=True, hard_deny=["a", "$defaults"]).read_text()
    )
    assert data["autoMode"]["hard_deny"] == ["a", "$defaults"]
    with pytest.raises(ValueError):
        hc.write_claude_settings(tmp_path / "e.json", protection=True, hard_deny=[])


def test_default_lists_are_generic():
    assert DEFAULT_CLAUDE_HARD_DENY and DEFAULT_CURSOR_DENY
    assert all(d.startswith(("Mcp(", "Shell(")) and d.endswith(")") for d in DEFAULT_CURSOR_DENY)
    assert len(set(DEFAULT_CURSOR_DENY)) == len(DEFAULT_CURSOR_DENY)
    for needed in ("Shell(git push)", "Mcp(*:*merge_merge_request*)", "Mcp(*:*k8s*scale*)", "Mcp(*helm*:*upgrade*)"):
        assert needed in DEFAULT_CURSOR_DENY


def _fake_cursor(tmp_path: Path, cfg: dict | None) -> Path:
    user = tmp_path / "user-cursor"
    (user / "projects").mkdir(parents=True)
    (user / "mcp.json").write_text('{"mcpServers": {}}')
    (user / "hooks.json").write_text("{}")
    if cfg is not None:
        (user / "cli-config.json").write_text(json.dumps(cfg))
    return user


def test_cursor_config_dir_from_user_config(tmp_path):
    user_cfg = {
        "version": 1,
        "approvalMode": "unrestricted",
        "permissions": {"allow": ["Shell(ls)"], "deny": ["Shell(rm)"]},
        "attribution": {"attributeCommitsToAgent": True, "attributePRsToAgent": True},
        "model": {"id": "m"},
    }
    user = _fake_cursor(tmp_path, user_cfg)
    original = (user / "cli-config.json").read_text()
    dest = hc.build_cursor_config_dir(tmp_path / "cfg", protection=True, deny=["Mcp(*:*x*)"], user_cursor_dir=user)

    for name in ("projects", "mcp.json", "hooks.json"):
        assert (dest / name).is_symlink() and (dest / name).resolve() == (user / name).resolve()
    cfg_path = dest / "cli-config.json"
    assert cfg_path.is_file() and not cfg_path.is_symlink()
    cfg = json.loads(cfg_path.read_text())
    assert cfg["approvalMode"] == "allowlist"
    assert cfg["attribution"] == {"attributeCommitsToAgent": False, "attributePRsToAgent": False}
    assert cfg["permissions"] == {"allow": ["Shell(ls)"], "deny": ["Shell(rm)", "Mcp(*:*x*)"]}
    assert cfg["model"] == {"id": "m"} and cfg["version"] == 1
    assert (user / "cli-config.json").read_text() == original  # user's file untouched

    # Rebuilding (resume) is idempotent.
    hc.build_cursor_config_dir(dest, protection=True, deny=["Mcp(*:*x*)"], user_cursor_dir=user)
    assert json.loads(cfg_path.read_text())["permissions"]["deny"] == ["Shell(rm)", "Mcp(*:*x*)"]


def test_cursor_config_dir_minimal_and_protection_off(tmp_path):
    user = _fake_cursor(tmp_path, None)
    dest = hc.build_cursor_config_dir(tmp_path / "cfg", protection=True, deny=["Mcp(*:*x*)"], user_cursor_dir=user)
    cfg = json.loads((dest / "cli-config.json").read_text())
    assert cfg["approvalMode"] == "allowlist"
    assert cfg["permissions"] == {"allow": [], "deny": ["Mcp(*:*x*)"]}
    assert cfg["attribution"]["attributeCommitsToAgent"] is False

    dest2 = hc.build_cursor_config_dir(tmp_path / "cfg2", protection=False, deny=["Mcp(*:*x*)"],
                                       user_cursor_dir=tmp_path / "missing")
    assert json.loads((dest2 / "cli-config.json").read_text())["permissions"]["deny"] == []
    with pytest.raises(ValueError):
        hc.build_cursor_config_dir(tmp_path / "cfg3", protection=True, deny=[], user_cursor_dir=user)


@pytest.mark.parametrize(
    ("path", "slug"),
    [
        ("/Users/a.b/Documents/x", "Users-a-b-Documents-x"),
        ("/private/tmp/x", "private-tmp-x"),
        ("/Users/a/.bridge/worktrees/t_1", "Users-a-bridge-worktrees-t-1"),
    ],
)
def test_cursor_project_slug(path, slug):
    assert hc.cursor_project_slug(Path(path)) == slug


def _linked(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    home = tmp_path / "cursor-home"
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    src_dir = home / "projects" / hc.cursor_project_slug(repo)
    src_dir.mkdir(parents=True)
    target = src_dir / "mcp-auth.json"
    target.write_text('{"token": "t"}')
    link = hc.link_cursor_mcp_auth(source_repo=repo, worktree=wt, cursor_home=home)
    assert link is not None
    return home, repo, wt, target, link


def test_mcp_auth_link_and_unlink(tmp_path):
    home = tmp_path / "other-home"
    assert hc.link_cursor_mcp_auth(source_repo=tmp_path, worktree=tmp_path / "x", cursor_home=home) is None

    home, repo, wt, target, link = _linked(tmp_path)
    assert link.is_symlink() and link.resolve() == target.resolve()
    assert link.parent.name == hc.cursor_project_slug(wt)
    assert hc.link_cursor_mcp_auth(source_repo=repo, worktree=wt, cursor_home=home) == link  # idempotent
    (link.parent / "other.json").write_text("{}")  # Cursor's own files in the slug dir go too

    hc.unlink_cursor_mcp_auth(worktree=wt, cursor_home=home)
    assert not link.parent.exists()
    assert target.read_text() == '{"token": "t"}'  # the link target survives
    hc.unlink_cursor_mcp_auth(worktree=wt, cursor_home=home)  # nothing left: no error


def test_unlink_removes_slug_dir_even_with_real_file(tmp_path):
    home, _repo, wt, target, link = _linked(tmp_path)
    link.unlink()
    link.write_text('{"token": "rotated"}')  # Cursor replaced the link with a real file
    hc.unlink_cursor_mcp_auth(worktree=wt, cursor_home=home)
    assert not link.parent.exists()
    assert target.read_text() == '{"token": "t"}'


def test_unlink_symlinked_slug_dir_is_not_followed(tmp_path):
    home, repo, wt, target, link = _linked(tmp_path)
    hc.unlink_cursor_mcp_auth(worktree=wt, cursor_home=home)
    slug_dir = home / "projects" / hc.cursor_project_slug(wt)
    slug_dir.symlink_to(target.parent, target_is_directory=True)
    hc.unlink_cursor_mcp_auth(worktree=wt, cursor_home=home)
    assert not slug_dir.is_symlink() and not slug_dir.exists()
    assert target.read_text() == '{"token": "t"}'


def test_cursor_mcp_auth_link_ok(tmp_path):
    home = tmp_path / "cursor-home"
    assert hc.cursor_mcp_auth_link_ok(worktree=tmp_path / "nowhere", cursor_home=home)  # no slug dir

    home, _repo, wt, _target, link = _linked(tmp_path)
    assert hc.cursor_mcp_auth_link_ok(worktree=wt, cursor_home=home)  # still a link

    link.unlink()
    assert hc.cursor_mcp_auth_link_ok(worktree=wt, cursor_home=home)  # slug dir but no mcp-auth.json

    link.write_text('{"token": "rotated"}')
    assert not hc.cursor_mcp_auth_link_ok(worktree=wt, cursor_home=home)  # replaced by a real file


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.x",
                        "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.x"})


def test_worktree_mcp(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    assert hc.write_cursor_worktree_mcp(repo, {}) is None

    p = hc.write_cursor_worktree_mcp(repo, {"srv": {"url": "https://example.com/mcp", "type": "http"}})
    assert p == repo / ".cursor" / "mcp.json"
    assert json.loads(p.read_text()) == {"mcpServers": {"srv": {"url": "https://example.com/mcp"}}}

    _git("add", ".cursor/mcp.json", cwd=repo)
    _git("commit", "-q", "-m", "track", cwd=repo)
    before = p.read_text()
    assert hc.write_cursor_worktree_mcp(repo, {"other": {"url": "https://example.com/2"}}) is None
    assert p.read_text() == before


# ---------------------------------------------------------------- Pi


def _fake_pi(tmp_path: Path) -> Path:
    agent = tmp_path / "home" / ".pi" / "agent"
    (agent / "skills" / "mine").mkdir(parents=True)
    (agent / "bin").mkdir()
    (agent / "extensions").mkdir()
    (agent / "auth.json").write_text('{"openrouter": {"type": "api_key", "key": "secret"}}')
    (agent / "models-store.json").write_text('{"catalog": 1}')
    (agent / "settings.json").write_text(json.dumps({
        "defaultProvider": "openrouter", "defaultModel": "qwen/qwen4-35b-a3b",
        "packages": ["npm:something"], "extensions": ["/x.ts"], "sessionDir": "/tmp/s",
        "defaultProjectTrust": "always",
    }))
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {
        "docs": {"url": "https://example.com/mcp"},
        "bridge": {"url": "http://127.0.0.1:1/mcp", "headers": {"Authorization": "Bearer old"}},
    }}))
    return agent


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_pi_agent_dir_from_user_config(tmp_path):
    agent = _fake_pi(tmp_path)
    before = _snapshot(agent)
    dest = tmp_path / "run" / "pi-agent"
    entry = hc.pi_bridge_mcp_entry("/tools/bin/bridge")
    hc.build_pi_agent_dir(dest, bridge_mcp=entry, user_pi_dir=agent)

    for name in ("auth.json", "skills", "bin"):
        assert (dest / name).is_symlink() and (dest / name).resolve() == (agent / name).resolve()
    assert not (dest / "mcp-auth.json").exists()  # only linked when the user has one
    assert not (dest / "extensions").exists()
    assert not (dest / "models-store.json").is_symlink()  # a copy: Pi locks it
    assert (dest / "models-store.json").read_text() == '{"catalog": 1}'

    settings = json.loads((dest / "settings.json").read_text())
    assert settings == {
        "defaultProvider": "openrouter", "defaultModel": "qwen/qwen4-35b-a3b",
        "defaultProjectTrust": "never", "quietStartup": True,
    }  # fmt: skip
    mcp = json.loads((dest / "mcp.json").read_text())
    assert mcp["mcpServers"]["docs"] == {"url": "https://example.com/mcp"}
    assert mcp["mcpServers"]["bridge"] == {  # the relay: no bearer token anywhere in the file
        "command": "/tools/bin/bridge",
        "args": ["mcp"],
        "env": {"BRIDGE_TASK_TOKEN": "${BRIDGE_TASK_TOKEN}"},
        "exposure": "direct",
    }
    assert (dest / "mcp.json").stat().st_mode & 0o777 == 0o600
    assert _snapshot(agent) == before  # the user's files are untouched


def test_pi_agent_dir_rebuild_drops_worker_changes_and_links(tmp_path):
    agent = _fake_pi(tmp_path)
    dest = tmp_path / "run" / "pi-agent"
    hc.build_pi_agent_dir(dest, bridge_mcp=None, user_pi_dir=agent)
    assert "bridge" not in json.loads((dest / "mcp.json").read_text())["mcpServers"]
    (dest / "trust.json").write_text("{}")
    (dest / "planted").symlink_to(agent / "extensions")
    hc.build_pi_agent_dir(dest, bridge_mcp=None, user_pi_dir=agent)
    assert not (dest / "trust.json").exists() and not (dest / "planted").exists()
    assert (agent / "extensions").is_dir()  # the link was removed, not followed

    target = tmp_path / "elsewhere"
    target.mkdir()
    shutil.rmtree(dest)
    dest.symlink_to(target)  # a worker swapped the folder for a link
    hc.build_pi_agent_dir(dest, bridge_mcp=None, user_pi_dir=agent)
    assert dest.is_dir() and not dest.is_symlink() and list(target.iterdir()) == []


def test_pi_agent_dir_without_user_pi(tmp_path):
    dest = tmp_path / "pi-agent"
    hc.build_pi_agent_dir(dest, bridge_mcp=None, user_pi_dir=tmp_path / "missing")
    assert json.loads((dest / "settings.json").read_text()) == {"defaultProjectTrust": "never", "quietStartup": True}
    assert json.loads((dest / "mcp.json").read_text()) == {"mcpServers": {}}
    assert sorted(p.name for p in dest.iterdir()) == ["mcp.json", "settings.json"]
