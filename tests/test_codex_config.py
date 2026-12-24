"""Codex worker config: the per-task CODEX_HOME, its exec-policy rules, sandbox rules, setup."""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path

import pytest

from bridge import config, doctor, harness_config, install, protection, sandbox
from bridge.models import Harness


@pytest.fixture
def user_codex(tmp_path) -> Path:
    d = tmp_path / "user-codex"
    (d / "rules").mkdir(parents=True)
    (d / "skills").mkdir()
    (d / "auth.json").write_text('{"tokens": {}}')
    (d / "AGENTS.md").write_text("be nice\n")
    (d / "rules" / "default.rules").write_text("")
    (d / "config.toml").write_text(
        """model = "gpt-5-codex"
approval_policy = "on-request"
sandbox_mode = "workspace-write"
profile = "loose"
notify = ["say", "done"]

[profiles.loose]
approval_policy = "never"

[mcp_servers.k8s]
command = "k8s-mcp"
args = ["--ctx", "prod"]
env = { "KUBECONFIG" = "/k" }

[mcp_servers.docs]
command = "docs-mcp"
disabled_tools = ["write_page"]

[mcp_servers.bridge]
url = "http://old"

[[skills.config]]
path = "/s/one"
enabled = false
"""
    )
    return d


def build(dest: Path, user: Path, **kw) -> dict:
    kw.setdefault("bridge_mcp", harness_config.codex_bridge_mcp_entry("/x/bridge", Path("/h/.bridge")))
    kw.setdefault("protection", True)
    harness_config.build_codex_home(dest, user_codex_dir=user, **kw)
    return tomllib.loads((dest / "config.toml").read_text())


def test_codex_home_config(tmp_path, user_codex):
    dest = tmp_path / "run" / "codex-home"
    cfg = build(dest, user_codex, allowed_mcp_servers=["docs"])
    assert (cfg["approval_policy"], cfg["sandbox_mode"]) == ("never", "danger-full-access")
    assert "profile" not in cfg and "notify" not in cfg
    assert cfg["model"] == "gpt-5-codex" and cfg["profiles"] == {"loose": {"approval_policy": "never"}}
    assert cfg["skills"] == {"config": [{"path": "/s/one", "enabled": False}]}
    servers = cfg["mcp_servers"]
    assert servers["k8s"] == {"command": "k8s-mcp", "args": ["--ctx", "prod"], "env": {"KUBECONFIG": "/k"},
                              "enabled": False}  # fmt: skip
    assert servers["docs"] == {"command": "docs-mcp", "disabled_tools": ["write_page"]}
    assert servers["bridge"] == {
        "command": "/x/bridge", "args": ["mcp"], "env": {"BRIDGE_HOME": "/h/.bridge"},
        "env_vars": ["BRIDGE_TASK_TOKEN"],
    }  # fmt: skip
    assert stat.S_IMODE((dest / "config.toml").stat().st_mode) == 0o600
    for name in ("auth.json", "skills", "AGENTS.md"):
        assert (dest / name).is_symlink() and (dest / name).resolve() == (user_codex / name).resolve()
    assert (dest / "rules" / "default.rules").is_symlink()
    assert (dest / "rules" / "bridge.rules").read_text() == protection.codex_exec_rules()
    assert sorted(p.name for p in user_codex.iterdir()) == ["AGENTS.md", "auth.json", "config.toml", "rules", "skills"]
    assert sorted(p.name for p in (user_codex / "rules").iterdir()) == ["default.rules"]


def test_codex_home_protection_off(tmp_path, user_codex):
    dest = tmp_path / "codex-home"
    build(dest, user_codex)
    cfg = build(dest, user_codex, protection=False)
    assert "enabled" not in cfg["mcp_servers"]["k8s"]
    assert not (dest / "rules" / "bridge.rules").exists()


def test_codex_home_rebuild_keeps_sessions_and_replaces_planted_links(tmp_path, user_codex):
    dest = tmp_path / "codex-home"
    build(dest, user_codex)
    (dest / "sessions").mkdir()
    (dest / "sessions" / "rollout.jsonl").write_text("{}")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (dest / "config.toml").unlink()
    (dest / "config.toml").symlink_to(elsewhere / "cfg.toml")
    (dest / "rules" / "bridge.rules").unlink()
    (dest / "rules" / "bridge.rules").symlink_to(elsewhere / "r.rules")
    build(dest, user_codex)
    assert (dest / "sessions" / "rollout.jsonl").exists()  # `codex exec resume` needs it
    assert not (dest / "config.toml").is_symlink() and not (dest / "rules" / "bridge.rules").is_symlink()
    assert list(elsewhere.iterdir()) == []


def test_codex_home_without_user_config(tmp_path):
    cfg = build(tmp_path / "codex-home", tmp_path / "missing")
    assert set(cfg["mcp_servers"]) == {"bridge"}


def test_toml_dumps_round_trips():
    data = {
        "a": 1, "b": 1.5, "c": "x\"y\\n", "d": [1, 2], "e": True, "weird key": {"in": "line"},
        "t": {"x": {"y": 1}, "z": [{"k": "v"}, {"k": "w"}]},
    }  # fmt: skip
    assert tomllib.loads(harness_config.toml_dumps(data)) == data


def test_codex_exec_rules_cover_the_vocabulary():
    text = protection.codex_exec_rules()
    assert text.count("prefix_rule(") == text.count('decision = "forbidden"')
    for pattern in ('["git", "push"]', '["gh", "pr", "merge"]', '["kubectl", "rollout", "restart"]',
                    '["helm", "upgrade"]', '["glab", "mr", "approve"]'):  # fmt: skip
        assert f"pattern = {pattern}," in text
    assert '["kubectl", "get"]' not in text  # read-only stays usable


def test_sandbox_codex_profile_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    wt, docs, common, run = (tmp_path / n for n in ("wt", "docs", "common", "codex-home"))
    for d in (wt, docs, common, run):
        d.mkdir()
    profile = sandbox.build_profile(
        worktree=wt, docs_path=docs, repo_common_dir=common, task_id="t-1", harness=Harness.CODEX,
        runtime_write_paths=[run], protected_files=[run / "config.toml"],
    )  # fmt: skip
    home = os.path.realpath(Path.home())
    escaped_home = home.replace(".", "\\\\.")  # the home path is regex-escaped too (e.g. first.last)
    assert f"{escaped_home}/\\\\.codex/auth\\\\.json$" in profile
    assert f'(subpath "{home}/.codex")' not in profile  # the rest of the user's ~/.codex stays read-only
    assert ".cursor-agent-persist" not in profile and "pi/agent" not in profile

    env = sandbox.worker_env(base_env={"CODEX_HOME": "/old", "OPENAI_API_KEY": "k"}, harness=Harness.CODEX,
                             worker_token="t", codex_home=run)  # fmt: skip
    assert env["CODEX_HOME"] == str(run) and env["OPENAI_API_KEY"] == "k" and env["BRIDGE_TASK_TOKEN"] == "t"
    with pytest.raises(ValueError):
        sandbox.worker_env(base_env={}, harness=Harness.CODEX, worker_token="t")


def test_config_has_codex_keys():
    cfg = config.Config()
    assert (cfg.codex_bin, cfg.codex_model, cfg.codex_allowed_mcp_servers) == ("codex", None, [])
    text = config.default_config_toml()
    assert 'codex_bin = "codex"' in text and "codex_allowed_mcp_servers = []" in text


def test_codex_mcp_add_argv(monkeypatch):
    monkeypatch.delenv("BRIDGE_HOME", raising=False)
    assert install.codex_mcp_add_argv("/x/codex", "/x/bridge") == ["/x/codex", "mcp", "add", "bridge", "--",
                                                                    "/x/bridge", "mcp"]  # fmt: skip
    monkeypatch.setenv("BRIDGE_HOME", "/custom/bridge")
    argv = install.codex_mcp_add_argv("/x/codex", "/x/bridge")
    assert argv[4:6] == ["--env", "BRIDGE_HOME=/custom/bridge"]


def test_setup_step_codex(monkeypatch, capsys):
    calls: list[list[str]] = []

    def run(argv, timeout=15.0):
        import subprocess

        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(doctor, "_run", run)
    monkeypatch.setattr(doctor, "_which", lambda n: "/x/codex" if n == "codex" else None)
    monkeypatch.delenv("BRIDGE_HOME", raising=False)
    s = install._Steps()
    install._step_codex(s, config.Config(), "/x/bridge")
    assert calls == [
        ["/x/codex", "mcp", "remove", "bridge"],
        ["/x/codex", "mcp", "add", "bridge", "--", "/x/bridge", "mcp"],
    ]
    assert not s.failed

    monkeypatch.setattr(doctor, "_which", lambda n: None)
    install._step_codex(s, config.Config(), "/x/bridge")
    assert "Codex: not installed" in capsys.readouterr().out
