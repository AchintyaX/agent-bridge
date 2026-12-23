from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bridge import sandbox
from bridge.models import Harness

TASK = "t1"
darwin_only = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("sandbox-exec") is None, reason="needs macOS sandbox-exec"
)


@pytest.fixture
def fake_user_dirs(tmp_path, monkeypatch):
    """pytest's tmp_path lives inside DARWIN_USER_TEMP_DIR, which the profile allows. Point the
    per-user temp/cache dirs elsewhere so 'outside' writes in tmp_path are really outside."""
    fake = {"DARWIN_USER_TEMP_DIR": tmp_path / "fake-T", "DARWIN_USER_CACHE_DIR": tmp_path / "fake-C"}
    for p in fake.values():
        p.mkdir()
    monkeypatch.setattr(sandbox, "_getconf", lambda name: str(fake[name]) if name in fake else None)
    return fake


def _layout(tmp_path: Path) -> dict[str, Path]:
    d = {
        "wt": tmp_path / "worktrees" / TASK,
        "docs": tmp_path / "docs",
        "common": tmp_path / "repo" / ".git",
        "runtime": tmp_path / "run" / TASK,
    }
    for p in d.values():
        p.mkdir(parents=True, exist_ok=True)
    (d["runtime"] / "cursor-config").mkdir(exist_ok=True)  # Bridge creates it before building a profile
    return d


def _profile(d: dict[str, Path], harness: Harness = Harness.CURSOR, **kw) -> str:
    kw.setdefault("runtime_write_paths", [d["runtime"] / "cursor-config"] if harness == Harness.CURSOR else [])
    kw.setdefault("protected_files", [d["runtime"] / "profile.sb", d["runtime"] / "claude-settings.json"])
    return sandbox.build_profile(
        worktree=d["wt"],
        docs_path=d["docs"],
        repo_common_dir=d["common"],
        task_id=TASK,
        harness=harness,
        **kw,
    )


# --- profile text -------------------------------------------------------------------------------


def test_profile_structure_and_order(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    text = _profile(d)
    wt = os.path.realpath(d["wt"])
    common = os.path.realpath(d["common"])
    assert text.startswith("(version 1)\n(allow default)\n(deny file-write*)\n(allow file-write*")
    runtime = os.path.realpath(d["runtime"])
    for p in (wt, os.path.realpath(d["docs"]), f"{common}/objects",
              f"{common}/worktrees/{TASK}", "/dev", os.path.realpath(fake_user_dirs["DARWIN_USER_TEMP_DIR"])):
        assert f'(subpath "{p}")' in text
    assert f'(subpath "{runtime}")' not in text  # the run dir itself is never writable
    assert f'(subpath "{runtime}/cursor-config")' not in text  # only its contents, never the dir entry
    assert "/cursor-config/" in text
    esc = common.replace(".", "\\\\.")
    assert f'(regex "^{esc}/refs/heads/bridge/{TASK}(\\\\.lock)?$")' in text
    assert f'(regex "^{esc}/logs/refs/heads/bridge/{TASK}$")' in text
    allow_i = text.index("(allow file-write*")
    deny_i = text.index(f'(deny file-write*\n  (subpath "{wt}/.cursor")')
    carve_i = text.rindex("(allow file-write*")
    assert allow_i < deny_i < carve_i
    assert f'(subpath "{wt}/.claude")' in text[deny_i:carve_i]
    for sub in (".cursor/hooks/events", ".cursor/hooks/state", ".cursor/plans", ".claude/hooks/events",
                ".claude/hooks/state", ".claude/hooks/logs", ".claude/plans"):
        assert f'(subpath "{wt}/{sub}")' in text[carve_i:]
    assert ".mytool" not in text
    protect_i = text.index(";; Bridge's own files")
    assert carve_i < protect_i
    for name in ("profile.sb", "claude-settings.json"):
        assert f'(literal "{runtime}/{name}")' in text[protect_i:]


def test_profile_harness_specific(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    home = os.path.realpath(Path.home())
    cursor, claude = _profile(d, Harness.CURSOR), _profile(d, Harness.CLAUDE)
    assert f'(subpath "{os.path.realpath(home + "/.cursor")}")' in cursor
    assert ".claude\\\\.json" not in cursor and f"/private/tmp/claude-{os.getuid()}" not in cursor
    assert f'(subpath "{os.path.realpath(home + "/.claude")}")' in claude
    assert f"/private/tmp/claude-{os.getuid()}" in claude
    assert '"^/private/tmp/claude-[0-9a-f]+-cwd$"' in claude
    assert f'(subpath "{os.path.realpath(home + "/.cursor")}")' not in claude
    persist = f'(subpath "/private/tmp/cursor-agent-persist-{os.getuid()}")'
    assert persist in cursor and persist not in claude and persist not in _profile(d, Harness.PI)


def test_profile_resolves_and_escapes(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    real = tmp_path / 'we"ird.dir'
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    text = _profile(d, extra_write_paths=[str(link), "/tmp"])
    assert f'(subpath "{os.path.realpath(real)}")'.replace('we"ird', 'we\\"ird') in text
    assert '(subpath "/private/tmp")' in text
    with pytest.raises(ValueError):
        sandbox.build_profile(worktree=d["wt"], docs_path=d["docs"], repo_common_dir=d["common"],
                              task_id="../x", harness=Harness.CLAUDE)


def test_wrap_and_write(tmp_path):
    p = sandbox.write_profile(tmp_path / "a" / "t.sb", "(version 1)\n")
    assert p.read_text() == "(version 1)\n"
    assert sandbox.wrap_argv(["claude", "-p", "x"], p) == ["sandbox-exec", "-f", str(p), "claude", "-p", "x"]


def test_worker_env(tmp_path, fake_user_dirs):
    base = {"ANTHROPIC_API_KEY": "k", "PATH": "/bin", "CURSOR_CONFIG_DIR": "/old"}
    env = sandbox.worker_env(base_env=base, harness=Harness.CLAUDE, worker_token="tok")
    assert "ANTHROPIC_API_KEY" not in env and "CURSOR_CONFIG_DIR" not in env
    assert env["BRIDGE_TASK_TOKEN"] == "tok" and env["PATH"] == "/bin"
    assert (env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("1", "gc.auto", "0")
    assert env["TMPPREFIX"] == os.path.realpath(fake_user_dirs["DARWIN_USER_TEMP_DIR"]) + "/zsh"
    assert base["ANTHROPIC_API_KEY"] == "k"  # input untouched

    base2 = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "1",
             "GIT_CONFIG_KEY_1": "c.d", "GIT_CONFIG_VALUE_1": "2"}
    env = sandbox.worker_env(base_env=base2, harness=Harness.CURSOR, worker_token="t",
                             cursor_config_dir=tmp_path / "cfg")
    assert env["GIT_CONFIG_COUNT"] == "3" and env["GIT_CONFIG_KEY_2"] == "gc.auto"
    assert env["GIT_CONFIG_KEY_0"] == "a.b" and env["CURSOR_CONFIG_DIR"] == str(tmp_path / "cfg")
    with pytest.raises(ValueError):
        sandbox.worker_env(base_env={}, harness=Harness.CURSOR, worker_token="t")

    env = sandbox.worker_env(base_env={}, harness=Harness.CLAUDE, worker_token="t",
                             excludes_file=tmp_path / "git-excludes")
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("core.excludesFile", str(tmp_path / "git-excludes"))


# --- real sandbox-exec ----------------------------------------------------------------------------


def _run_sandboxed(profile: str, tmp_path: Path, argv: list[str], **kw) -> subprocess.CompletedProcess:
    p = sandbox.write_profile(tmp_path / "prof" / "t.sb", profile)
    return subprocess.run(sandbox.wrap_argv(argv, p), capture_output=True, text=True, **kw)


def _sh_write(profile: str, tmp_path: Path, target: Path) -> bool:
    r = _run_sandboxed(profile, tmp_path, ["/bin/sh", "-c", 'echo hi > "$1"', "sh", str(target)])
    return r.returncode == 0 and target.exists()


@darwin_only
def test_sandbox_write_boundary(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    for sub in (".cursor/rules", ".cursor/hooks/state", ".claude/plans"):
        (d["wt"] / sub).mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    profile = _profile(d)
    assert _sh_write(profile, tmp_path, d["wt"] / "file.txt")
    assert _sh_write(profile, tmp_path, d["docs"] / "CHANGELOG.md")
    assert not _sh_write(profile, tmp_path, outside / "x")
    assert not _sh_write(profile, tmp_path, d["wt"] / ".cursor" / "rules" / "x")
    assert not _sh_write(profile, tmp_path, d["wt"] / ".claude" / "settings.json")
    assert _sh_write(profile, tmp_path, d["wt"] / ".cursor" / "hooks" / "state" / "x")
    assert _sh_write(profile, tmp_path, d["wt"] / ".claude" / "plans" / "p.md")


def _git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env, check=True)


@darwin_only
def test_sandbox_git_own_branch_only(tmp_path, fake_user_dirs):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo, env=env)
    (repo / "a.txt").write_text("a\n")
    _git("add", "a.txt", cwd=repo, env=env)
    _git("commit", "-q", "-m", "init", cwd=repo, env=env)
    wt = tmp_path / "worktrees" / TASK
    _git("worktree", "add", "-q", "-b", f"bridge/{TASK}", str(wt), cwd=repo, env=env)
    main_before = _git("rev-parse", "main", cwd=repo, env=env).stdout

    docs, runtime = tmp_path / "docs", tmp_path / "run"
    docs.mkdir()
    runtime.mkdir()
    profile = sandbox.build_profile(worktree=wt, docs_path=docs, repo_common_dir=repo / ".git", task_id=TASK,
                                    harness=Harness.CLAUDE)
    wenv = sandbox.worker_env(base_env=env, harness=Harness.CLAUDE, worker_token="tok")

    (wt / "b.txt").write_text("b\n")
    script = "git add b.txt && git commit -q -m 'worker change'"
    r = _run_sandboxed(profile, tmp_path, ["/bin/sh", "-c", script], cwd=wt, env=wenv)
    assert r.returncode == 0, r.stderr
    log = _git("log", "--format=%s", "-1", f"bridge/{TASK}", cwd=repo, env=env).stdout.strip()
    assert log == "worker change"

    r = _run_sandboxed(profile, tmp_path, ["git", "update-ref", "refs/heads/main", "HEAD"], cwd=wt, env=wenv)
    assert r.returncode != 0
    assert _git("rev-parse", "main", cwd=repo, env=env).stdout == main_before


@darwin_only
@pytest.mark.parametrize("harness", [Harness.CURSOR, Harness.CLAUDE])
def test_sandbox_worker_cannot_rewrite_its_own_profile_or_settings(tmp_path, fake_user_dirs, harness):
    d = _layout(tmp_path)
    runtime = d["runtime"]
    (runtime / "cursor-config").mkdir(exist_ok=True)
    settings = runtime / "claude-settings.json"
    settings.write_text("{}")
    profile_path = runtime / "profile.sb"
    for extra in ([], [str(runtime)]):  # the literal denies win even when an allow rule covers the run dir
        sandbox.write_profile(profile_path, _profile(d, harness, extra_write_paths=extra))
        before = profile_path.read_text()

        def run(script: str, *args: str) -> subprocess.CompletedProcess:
            argv = sandbox.wrap_argv(["/bin/sh", "-c", script, "sh", *map(str, args)], profile_path)
            return subprocess.run(argv, capture_output=True, text=True)

        assert run('echo "(version 1)(allow default)" > "$1"', profile_path).returncode != 0
        assert run('rm -f "$1"', profile_path).returncode != 0
        assert run('echo x > "$1"', settings).returncode != 0
        assert run('mv "$1" "$1.bak"', settings).returncode != 0
        assert profile_path.read_text() == before and settings.read_text() == "{}"
        if not extra:
            assert run('echo x > "$1"', runtime / "worker.jsonl").returncode != 0
        if harness == Harness.CURSOR:
            r = run('echo "{}" > "$1"', runtime / "cursor-config" / "cli-config.json")
            assert r.returncode == 0, r.stderr


@darwin_only
def test_worker_cannot_swap_cursor_config_dir_for_a_link(tmp_path, fake_user_dirs):
    """A Cursor worker must not be able to replace its config dir with a symlink, which would widen
    the next launch's profile to the link target."""
    d = _layout(tmp_path)
    cfg = d["runtime"] / "cursor-config"
    target = tmp_path / "target"
    target.mkdir()
    profile_path = sandbox.write_profile(d["runtime"] / "profile.sb", _profile(d))

    def run(script: str, *args: str) -> subprocess.CompletedProcess:
        argv = sandbox.wrap_argv(["/bin/sh", "-c", script, "sh", *map(str, args)], profile_path)
        return subprocess.run(argv, capture_output=True, text=True)

    assert run('echo x > "$1"', cfg / "cli-config.json").returncode == 0  # contents stay writable
    assert run('mv "$1" "$2"', cfg, d["docs"] / "stash").returncode != 0  # the dir itself can't move
    assert run('rm -rf "$1"', cfg).returncode != 0 or cfg.is_dir()
    assert cfg.is_dir() and not cfg.is_symlink()


def test_profile_refuses_symlinked_runtime_write_path(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    (d["runtime"] / "cursor-config").rmdir()
    (d["runtime"] / "cursor-config").symlink_to(target)
    with pytest.raises(ValueError, match="real directory"):
        _profile(d)


def test_profile_grants_runtime_dir_contents_not_the_dir(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    text = _profile(d)
    real = os.path.realpath(d["runtime"]) + "/cursor-config"
    assert f'(subpath "{real}")' not in text
    assert "/cursor-config/" in text


# --- Pi ---------------------------------------------------------------------------------------


def _pi_layout(tmp_path: Path, monkeypatch) -> dict[str, Path]:
    """A fake home with ~/.pi/agent, and the per-task Pi folders Bridge creates before a launch."""
    home = tmp_path / "home"
    agent = home / ".pi" / "agent"
    (agent / "extensions").mkdir(parents=True)
    (agent / "auth.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    d = _layout(tmp_path)
    d["agent"] = agent
    d["pi_dir"] = d["runtime"] / "pi-agent"
    d["pi_sessions"] = d["runtime"] / "pi-sessions"
    for p in (d["pi_dir"], d["pi_sessions"]):
        p.mkdir()
    (d["pi_dir"] / "mcp.json").write_text("{}")
    (d["pi_dir"] / "auth.json").symlink_to(agent / "auth.json")
    return d


def _pi_profile(d: dict[str, Path]) -> str:
    return _profile(
        d,
        Harness.PI,
        runtime_write_paths=[d["pi_dir"], d["pi_sessions"]],
        protected_files=[d["runtime"] / "profile.sb", d["pi_dir"] / "mcp.json", d["pi_dir"] / "settings.json"],
    )


def test_pi_profile_grants_only_the_shared_login_files(tmp_path, fake_user_dirs, monkeypatch):
    d = _pi_layout(tmp_path, monkeypatch)
    text = _pi_profile(d)
    agent = os.path.realpath(d["agent"])
    assert "(auth|mcp-auth)" in text and "json(" in text
    assert f'(subpath "{agent}")' not in text and f'(subpath "{os.path.realpath(d["agent"].parent)}")' not in text
    assert "/.cursor\")" not in text.split(";; Lock")[0] and "/.claude\")" not in text.split(";; Lock")[0]
    assert "/pi-agent/" in text and "/pi-sessions/" in text


def test_worker_env_for_pi(tmp_path, fake_user_dirs):
    base = {"ANTHROPIC_API_KEY": "k", "PI_CODING_AGENT_DIR": "/elsewhere", "PI_CODING_AGENT_SESSION_DIR": "/x"}
    env = sandbox.worker_env(base_env=base, harness=Harness.PI, worker_token="tok")
    assert env["PI_OFFLINE"] == "1" and env["BRIDGE_TASK_TOKEN"] == "tok"
    assert env["ANTHROPIC_API_KEY"] == "k"  # Pi's Anthropic provider may read it
    assert "PI_CODING_AGENT_DIR" not in env and "PI_CODING_AGENT_SESSION_DIR" not in env
    assert "PI_OFFLINE" not in sandbox.worker_env(base_env={}, harness=Harness.CLAUDE, worker_token="t")


@darwin_only
def test_pi_worker_sandbox(tmp_path, fake_user_dirs, monkeypatch):
    """A Pi worker writes its task folders and the shared login file (through the per-task
    link), but not the rest of ~/.pi/agent, its protected MCP config, or the folder entries."""
    d = _pi_layout(tmp_path, monkeypatch)
    profile = _pi_profile(d)
    assert _sh_write(profile, tmp_path, d["pi_sessions"] / "s.jsonl")
    assert _sh_write(profile, tmp_path, d["pi_dir"] / "trust.json")
    assert _sh_write(profile, tmp_path, d["pi_dir"] / "auth.json")  # lands in ~/.pi/agent/auth.json
    assert (d["agent"] / "auth.json").read_text() == "hi\n"
    lock = _run_sandboxed(profile, tmp_path, ["/bin/mkdir", str(d["agent"] / "auth.json.lock")])
    assert lock.returncode == 0, lock.stderr  # proper-lockfile's lock folder
    assert not _sh_write(profile, tmp_path, d["agent"] / "extensions" / "evil.ts")
    assert not _sh_write(profile, tmp_path, d["agent"] / "settings.json")
    assert not _sh_write(profile, tmp_path, d["pi_dir"] / "mcp.json")
    assert (d["pi_dir"] / "mcp.json").read_text() == "{}"
    moved = _run_sandboxed(profile, tmp_path, ["/bin/mv", str(d["pi_dir"]), str(d["docs"] / "stash")])
    assert moved.returncode != 0 and d["pi_dir"].is_dir()


# --- Bridge's secrets ------------------------------------------------------------------------------


def test_profile_denies_reading_secret_files_last(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    secret_dir = tmp_path / "bridge-home"
    secret_dir.mkdir()
    link_dir = tmp_path / "link-home"
    link_dir.symlink_to(secret_dir)
    secrets = [link_dir / "token", link_dir / "bridge.db"]
    text = _profile(d, unreadable_files=secrets)
    deny_i = text.index(";; Bridge's secrets")
    assert deny_i > text.index(";; Bridge's own files")  # after every allow rule
    block = text[deny_i:]
    assert block.splitlines()[1] == "(deny file-read* file-write*"
    for f in secrets:  # both the path as given and where it really is
        assert f'(literal "{f}")' in block
        assert f'(literal "{os.path.realpath(f)}")' in block
    # the temp file a rotation writes before its atomic rename
    escaped = sandbox._re_escape(os.path.realpath(secret_dir)).replace("\\", "\\\\")
    assert f'(regex "^{escaped}/\\\\.token\\\\.tmp-")' in block
    assert f'(regex "^{escaped}/\\\\.bridge\\\\.db\\\\.tmp-")' in block


@darwin_only
def test_sandboxed_worker_cannot_read_secret_files(tmp_path, fake_user_dirs):
    d = _layout(tmp_path)
    home = tmp_path / "bridge-home"
    home.mkdir()
    token, db, other = home / "token", home / "bridge.db", home / "config.toml"
    temp = home / ".token.tmp-123"  # what rotate_token writes before renaming it over the token
    for f in (token, db, other, temp):
        f.write_text(f"{f.name}-contents\n")
    profile = _profile(d, unreadable_files=[token, db])
    for f in (token, db, temp):
        r = _run_sandboxed(profile, tmp_path, ["/bin/cat", str(f)])
        assert r.returncode != 0 and "contents" not in r.stdout, f
        assert not _sh_write(profile, tmp_path, f)
    r = _run_sandboxed(profile, tmp_path, ["/bin/cat", str(other)])  # the rest stays readable
    assert r.returncode == 0 and r.stdout == "config.toml-contents\n"
    # Python (what `bridge mcp` runs on) gets a plain PermissionError, which the relay treats as
    # "no bearer token".
    code = (
        "import sys; from pathlib import Path\n"
        "try:\n    Path(sys.argv[1]).read_text()\nexcept OSError as e:\n    print(type(e).__name__)"
    )
    r = _run_sandboxed(profile, tmp_path, [sys.executable, "-I", "-c", code, str(token)])
    assert r.stdout.strip() == "PermissionError", r.stderr
