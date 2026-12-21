import dataclasses
import tomllib

import pytest

import bridge.config as config_mod
from bridge import paths
from bridge.config import Config, default_config_toml, load_config


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_gives_defaults(bridge_home):
    assert not paths.config_file().exists()
    assert load_config() == Config()


def test_reads_default_path(bridge_home):
    write(paths.config_file(), "port = 9999\n")
    assert load_config().port == 9999


def test_partial_and_unknown_keys(tmp_path):
    p = write(
        tmp_path / "c.toml",
        'port = 1234\nclaude_model = "opus"\nmystery = 1\n[other]\nx = 2\n'
        '[cursor_worktree_mcp_servers.demo]\nurl = "http://127.0.0.1:1/mcp"\n',
    )
    cfg = load_config(p)
    assert cfg.port == 1234
    assert cfg.claude_model == "opus"
    assert cfg.cursor_model is None
    assert cfg.host == Config().host
    assert cfg.cursor_worktree_mcp_servers == {"demo": {"url": "http://127.0.0.1:1/mcp"}}


def test_empty_model_means_default(tmp_path):
    assert load_config(write(tmp_path / "c.toml", 'cursor_model = ""\n')).cursor_model is None


@pytest.mark.parametrize(
    "text, key",
    [
        ('port = "80"\n', "port"),
        ("port = true\n", "port"),
        ('prod_protection = "no"\n', "prod_protection"),
        ("host = 1\n", "host"),
        ("claude_model = 3\n", "claude_model"),
        ('cursor_deny = "x"\n', "cursor_deny"),
        ("extra_write_paths = [1, 2]\n", "extra_write_paths"),
        ("cursor_worktree_mcp_servers = 5\n", "cursor_worktree_mcp_servers"),
    ],
)
def test_wrong_types_raise(tmp_path, text, key):
    with pytest.raises(ValueError, match=key):
        load_config(write(tmp_path / "c.toml", text))


def test_invalid_toml_raises(tmp_path):
    with pytest.raises(ValueError, match="TOML"):
        load_config(write(tmp_path / "c.toml", "port = = 1\n"))


def test_default_toml_mentions_every_field():
    text = default_config_toml()
    for f in dataclasses.fields(Config):
        assert f.name in text
    assert "prod_protection = true" in text
    assert "default_timeout_s = 1800" in text
    tomllib.loads(text)  # valid TOML


def test_default_toml_round_trips(tmp_path):
    p = write(tmp_path / "c.toml", default_config_toml())
    assert load_config(p) == Config()


def test_default_toml_round_trips_with_tricky_lists(tmp_path, monkeypatch):
    tricky = ['Never run "kubectl delete" on prod', "back\\slash", "tab\tand ünïcode", "a'b"]
    monkeypatch.setattr(config_mod, "DEFAULT_CLAUDE_HARD_DENY", tricky)
    monkeypatch.setattr(config_mod, "DEFAULT_CURSOR_DENY", ["Mcp(*:delete_*)", "Shell(git push)"])
    assert Config().claude_hard_deny == tricky
    p = write(tmp_path / "c.toml", default_config_toml())
    assert load_config(p) == Config()
