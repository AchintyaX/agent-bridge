"""Tests for bridge.gitflow. Every repo lives under tmp_path."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from bridge import gitflow
from bridge.gitflow import GitError

TID = "t1"


def git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test User")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / ".gitignore").write_text("ignored.txt\n")
    (r / "a.txt").write_text("a1\n")
    (r / "b.txt").write_text("b1\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


@pytest.fixture
def wt_root(tmp_path) -> Path:
    return tmp_path / "worktrees"


def dirty(repo: Path) -> None:
    """Tracked edit + untracked file + ignored file."""
    (repo / "a.txt").write_text("a1\nuser edit\n")
    (repo / "new.txt").write_text("untracked\n")
    (repo / "ignored.txt").write_text("secret\n")


def commit_file(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------- basics


def test_repo_root_and_common_dir(repo):
    sub = repo / "sub"
    sub.mkdir()
    assert gitflow.repo_root(sub) == repo.resolve()
    assert gitflow.common_git_dir(repo) == (repo / ".git").resolve()


def test_non_repo_errors(tmp_path, wt_root):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError):
        gitflow.repo_root(plain)
    with pytest.raises(GitError):
        gitflow.prepare_worktree(plain, TID, wt_root, None)


def test_repo_without_commits(tmp_path, wt_root):
    r = tmp_path / "empty"
    r.mkdir()
    git(r, "init", "-q")
    with pytest.raises(GitError, match="no commits"):
        gitflow.prepare_worktree(r, TID, wt_root, None)


def test_invalid_task_id(repo, wt_root):
    with pytest.raises(GitError, match="invalid task id"):
        gitflow.prepare_worktree(repo, "../x", wt_root, None)


# ---------------------------------------------------------------------------- prepare


def test_snapshot_captures_uncommitted_without_touching_user_state(repo, wt_root):
    git(repo, "add", "b.txt")  # something staged-but-unchanged, to check the index survives
    dirty(repo)
    (repo / "b.txt").write_text("b1\nstaged\n")
    git(repo, "add", "b.txt")
    status_before = git(repo, "status", "--porcelain", "--ignored")
    index_before = (repo / ".git" / "index").read_bytes()
    head = git(repo, "rev-parse", "HEAD")

    info = gitflow.prepare_worktree(repo, TID, wt_root, None)

    assert info.snapshot is True
    assert info.path == (wt_root / TID).resolve()
    assert info.branch == f"bridge/{TID}"
    assert info.base_ref == f"refs/bridge/base/{TID}"
    assert git(repo, "rev-parse", info.base_ref) == info.base_commit
    assert git(repo, "rev-parse", f"{info.base_commit}^") == head
    assert git(repo, "log", "-1", "--format=%s", info.base_commit).startswith("bridge: snapshot")
    # Worktree has the edit, the staged change and the untracked file, not the ignored one.
    assert (info.path / "a.txt").read_text() == "a1\nuser edit\n"
    assert (info.path / "b.txt").read_text() == "b1\nstaged\n"
    assert (info.path / "new.txt").read_text() == "untracked\n"
    assert not (info.path / "ignored.txt").exists()
    assert git(info.path, "rev-parse", "--abbrev-ref", "HEAD") == info.branch
    # User's checkout is untouched.
    assert git(repo, "status", "--porcelain", "--ignored") == status_before
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert git(repo, "rev-parse", "HEAD") == head


def test_snapshot_does_not_rehash_unchanged_files(repo, wt_root):
    # The snapshot's throwaway index starts from a copy of the user's, so `add -A` trusts its stat
    # cache and only reads files that changed. A cold index would read (hash) every tracked file:
    # on a repo with gigabytes of tracked files that took ~30 s. An unreadable but unchanged file
    # proves it is never opened.
    locked = repo / "b.txt"
    old = time.time() - 60  # older than the index, so git's racy-entry check trusts the cache
    os.utime(locked, (old, old))
    git(repo, "update-index", "--refresh")  # the user's stat cache now matches the file
    dirty(repo)
    locked.chmod(0)
    try:
        info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    finally:
        locked.chmod(0o644)
    assert info.snapshot is True
    assert (info.path / "a.txt").read_text() == "a1\nuser edit\n"
    assert (info.path / "b.txt").read_text() == (repo / "b.txt").read_text()


def test_snapshot_sees_through_index_flags_and_staged_state(repo, wt_root):
    # Index flags that make `add -A` skip a file must not hide the user's edit from the snapshot.
    git(repo, "update-index", "--assume-unchanged", "a.txt")
    (repo / "a.txt").write_text("a1\nhidden edit\n")
    # Staged, then changed back in the working tree: the snapshot follows the working tree.
    (repo / "b.txt").write_text("staged only\n")
    git(repo, "add", "b.txt")
    original_b = git(repo, "show", "HEAD:b.txt") + "\n"
    (repo / "b.txt").write_text(original_b)
    index_before = (repo / ".git" / "index").read_bytes()

    info = gitflow.prepare_worktree(repo, TID, wt_root, None)

    assert info.snapshot is True
    assert (info.path / "a.txt").read_text() == "a1\nhidden edit\n"
    assert (info.path / "b.txt").read_text() == original_b
    assert (repo / ".git" / "index").read_bytes() == index_before


def test_snapshot_without_an_index_file(repo, wt_root):
    (repo / ".git" / "index").unlink()  # possible after some tools; git treats it as empty
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    assert info.snapshot is True
    assert (info.path / "a.txt").read_text() == "a1\nuser edit\n"
    assert (info.path / "b.txt").read_text() == (repo / "b.txt").read_text()
    assert (info.path / "new.txt").read_text() == "untracked\n"


def test_snapshot_without_configured_identity(repo, wt_root, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{role}_NAME")
        monkeypatch.delenv(f"GIT_{role}_EMAIL")
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    assert git(repo, "log", "-1", "--format=%an <%ae>", info.base_commit) == "Bridge <bridge@localhost>"


def test_clean_repo_uses_head(repo, wt_root):
    (repo / "ignored.txt").write_text("only ignored changes\n")
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    assert info.snapshot is False
    assert info.base_commit == git(repo, "rev-parse", "HEAD")


def test_detached_head_allowed(repo, wt_root):
    git(repo, "checkout", "-q", "--detach")
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    assert info.base_commit == git(repo, "rev-parse", "HEAD")


def test_explicit_base_branch_ignores_uncommitted(repo, wt_root):
    git(repo, "branch", "feature")
    feat_tip = commit_file(repo, "c.txt", "c\n", "on main")  # main moves past feature
    git(repo, "branch", "-f", "feature", "HEAD~1")
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, "feature")
    assert info.snapshot is False
    assert info.base_commit == git(repo, "rev-parse", "feature") != feat_tip
    assert not (info.path / "new.txt").exists()


def test_missing_base_branch(repo, wt_root):
    with pytest.raises(GitError, match="does not exist"):
        gitflow.prepare_worktree(repo, TID, wt_root, "nope")
    assert not (wt_root / TID).exists()


def test_existing_branch_or_worktree_errors(repo, wt_root):
    gitflow.prepare_worktree(repo, TID, wt_root, None)
    with pytest.raises(GitError, match="already exists"):
        gitflow.prepare_worktree(repo, TID, wt_root, None)
    (wt_root / "t2").mkdir(parents=True)
    with pytest.raises(GitError, match="already exists"):
        gitflow.prepare_worktree(repo, "t2", wt_root, None)


# ---------------------------------------------------------------------------- instructions


def test_instruction_text(repo):
    assert gitflow.uncommitted_instruction_text(repo) == ""
    # Tracked CLAUDE.md: excluded.
    commit_file(repo, "CLAUDE.md", "committed rules\n", "add claude")
    assert gitflow.uncommitted_instruction_text(repo) == ""
    # Untracked AGENTS.md: included.
    (repo / "AGENTS.md").write_text("untracked rules\n")
    text = gitflow.uncommitted_instruction_text(repo)
    assert "AGENTS.md" in text and "untracked rules" in text
    assert "committed rules" not in text


def test_instruction_text_ignored_file(repo):
    (repo / ".gitignore").write_text("ignored.txt\nCLAUDE.md\n")
    (repo / "CLAUDE.md").write_text("ignored rules\n")
    (repo / "AGENTS.md").write_text("agents rules\n")
    text = gitflow.uncommitted_instruction_text(repo)
    assert "CLAUDE.md" in text and "ignored rules" in text
    assert "agents rules" in text
    assert text.index("CLAUDE.md") < text.index("AGENTS.md")


# ---------------------------------------------------------------------------- worker flow


def test_rebase_onto_then_ff_merge_into_dirty_checkout(repo, wt_root):
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    worker = commit_file(info.path, "feature.txt", "work\n", "worker change")
    commit_file(repo, "b.txt", "b1\nuser commit\n", "user commit on main")  # main moves on
    assert gitflow.check_rebased(repo, TID, "main")[0] is False

    git(info.path, "rebase", "-q", "--onto", "main", info.base_ref)
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert ok, msg
    assert git(info.path, "rev-parse", "HEAD") != worker

    status_before = git(repo, "status", "--porcelain")
    ok, sha = gitflow.merge(repo, TID, "main")
    assert ok, sha
    assert sha == git(repo, "rev-parse", "main") == git(repo, "rev-parse", f"bridge/{TID}")
    assert (repo / "feature.txt").read_text() == "work\n"
    # The user's uncommitted work is still uncommitted and intact.
    assert (repo / "a.txt").read_text() == "a1\nuser edit\n"
    assert (repo / "new.txt").read_text() == "untracked\n"
    assert git(repo, "status", "--porcelain") == status_before
    assert "user edit" not in git(repo, "show", "main:a.txt")


def test_check_rebased_false_when_snapshot_carried_along(repo, wt_root):
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    commit_file(info.path, "feature.txt", "work\n", "worker change")
    commit_file(repo, "b.txt", "b1\nuser commit\n", "user commit on main")
    git(info.path, "rebase", "-q", "main")  # wrong: keeps (a rebased copy of) the snapshot
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert not ok
    assert "snapshot" in msg
    ok, msg = gitflow.merge(repo, TID, "main")
    assert not ok and "snapshot" in msg


def test_check_rebased_false_when_snapshot_kept_unrebased(repo, wt_root):
    dirty(repo)
    gitflow.prepare_worktree(repo, TID, wt_root, None)
    info_path = wt_root / TID
    commit_file(info_path, "feature.txt", "work\n", "worker change")  # no rebase, main unchanged
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert not ok and "snapshot" in msg


def test_check_rebased_nothing_to_merge(repo, wt_root):
    dirty(repo)
    gitflow.prepare_worktree(repo, TID, wt_root, None)
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert ok and msg.startswith("nothing to merge")


def test_check_rebased_refuses_forbidden_paths(repo, wt_root):
    info = gitflow.prepare_worktree(repo, TID, wt_root, "main")
    (info.path / ".cursor").mkdir()
    (info.path / ".cursor" / "mcp.json").write_text('{"mcpServers": {}}\n')
    commit_file(info.path, "feature.txt", "work\n", "worker change")
    assert gitflow.check_rebased(repo, TID, "main", forbidden_paths=[".cursor/mcp.json"])[0]  # not committed
    git(info.path, "add", "-A")
    git(info.path, "commit", "-q", "-m", "oops, committed the MCP file")
    ok, msg = gitflow.check_rebased(repo, TID, "main", forbidden_paths=[".cursor/mcp.json"])
    assert not ok and ".cursor/mcp.json" in msg and "git rm --cached" in msg
    assert gitflow.check_rebased(repo, TID, "main")[0]  # only checked when asked
    git(info.path, "rm", "-q", "--cached", ".cursor/mcp.json")
    git(info.path, "commit", "-q", "-m", "drop it again")
    assert gitflow.check_rebased(repo, TID, "main", forbidden_paths=[".cursor/mcp.json"])[0]


def test_branch_exists(repo):
    git(repo, "branch", "feature/x")
    assert gitflow.branch_exists(repo, "main")
    assert gitflow.branch_exists(repo, "feature/x")
    assert not gitflow.branch_exists(repo, "nope")
    assert not gitflow.branch_exists(repo, "")
    assert not gitflow.branch_exists(repo, "--all")


def test_uncommitted_changes(repo, wt_root, tmp_path):
    info = gitflow.prepare_worktree(repo, TID, wt_root, "main")
    assert gitflow.uncommitted_changes(info.path) == []
    (info.path / "ignored.txt").write_text("ignored by .gitignore\n")
    assert gitflow.uncommitted_changes(info.path) == []
    (info.path / ".cursor").mkdir()
    (info.path / ".cursor" / "mcp.json").write_text("{}\n")
    assert gitflow.uncommitted_changes(info.path) == ["?? .cursor/mcp.json"]
    excludes = tmp_path / "git-excludes"
    excludes.write_text("/.cursor/mcp.json\n")
    assert gitflow.uncommitted_changes(info.path, excludes_file=excludes) == []
    (info.path / "a.txt").write_text("changed\n")
    assert gitflow.uncommitted_changes(info.path, excludes_file=excludes) == [" M a.txt"]
    git(info.path, "add", "a.txt")
    assert gitflow.uncommitted_changes(info.path, excludes_file=excludes) == ["M  a.txt"]


def test_global_excludes_text(tmp_path, monkeypatch):
    home = Path.home()  # the autouse fixture points HOME and GIT_CONFIG_GLOBAL at tmp_path
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert gitflow.global_excludes_text() == ""
    default = home / ".config" / "git" / "ignore"
    default.parent.mkdir(parents=True)
    default.write_text(".DS_Store\n")
    assert gitflow.global_excludes_text() == ".DS_Store\n"
    custom = tmp_path / "my-ignore"
    custom.write_text("*.swp\n")
    git(tmp_path, "config", "--global", "core.excludesFile", str(custom))
    assert gitflow.global_excludes_text() == "*.swp\n"


def test_check_rebased_missing_refs(repo):
    assert gitflow.check_rebased(repo, TID, "main") == (False, f"branch bridge/{TID} does not exist")


def test_merge_refused_when_worker_touches_users_uncommitted_file(repo, wt_root):
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)  # clean: base = HEAD
    commit_file(info.path, "a.txt", "a1\nworker edit\n", "worker edits a")
    (repo / "a.txt").write_text("a1\nuser edit\n")  # user starts editing the same file
    assert gitflow.check_rebased(repo, TID, "main")[0]
    main_before = git(repo, "rev-parse", "main")
    ok, msg = gitflow.merge(repo, TID, "main")
    assert not ok
    assert "a.txt" in msg
    assert git(repo, "rev-parse", "main") == main_before
    assert (repo / "a.txt").read_text() == "a1\nuser edit\n"


def test_merge_into_branch_not_checked_out(repo, wt_root):
    git(repo, "branch", "release")
    info = gitflow.prepare_worktree(repo, TID, wt_root, "release")
    worker = commit_file(info.path, "feature.txt", "work\n", "worker change")
    main_before = git(repo, "rev-parse", "main")
    ok, sha = gitflow.merge(repo, TID, "release")
    assert ok and sha == worker
    assert git(repo, "rev-parse", "release") == worker
    assert git(repo, "rev-parse", "main") == main_before
    assert not (repo / "feature.txt").exists()


def test_merge_not_fast_forward_without_checkout(repo, wt_root):
    git(repo, "branch", "release")
    info = gitflow.prepare_worktree(repo, TID, wt_root, "release")
    commit_file(info.path, "feature.txt", "work\n", "worker change")
    git(repo, "checkout", "-q", "release")
    moved = commit_file(repo, "r.txt", "r\n", "release moves")
    git(repo, "checkout", "-q", "main")
    ok, msg = gitflow.merge(repo, TID, "release")
    assert not ok and "fast-forward" in msg
    assert git(repo, "rev-parse", "release") == moved


def test_merge_missing_target(repo, wt_root):
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    commit_file(info.path, "feature.txt", "work\n", "worker change")
    ok, msg = gitflow.merge(repo, TID, "nope")
    assert not ok and "does not exist" in msg


# ---------------------------------------------------------------------------- cleanup


def test_cleanup_idempotent(repo, wt_root):
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    (info.path / "scratch.txt").write_text("uncommitted in worktree\n")
    gitflow.cleanup(repo, TID, info.path, delete_branch=True)
    assert not info.path.exists()
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", info.base_ref]).returncode != 0
    assert git(repo, "branch", "--list", info.branch) == ""
    assert str(info.path) not in git(repo, "worktree", "list")
    gitflow.cleanup(repo, TID, info.path, delete_branch=True)  # again: no error
    # User's files untouched.
    assert (repo / "new.txt").exists() and (repo / "ignored.txt").exists()


def test_cleanup_keep_branch_and_already_deleted_dir(repo, wt_root):
    import shutil

    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    shutil.rmtree(info.path)
    gitflow.cleanup(repo, TID, info.path, delete_branch=False)
    assert git(repo, "branch", "--list", info.branch) != ""
    assert str(info.path) not in git(repo, "worktree", "list")


# ---------------------------------------------------------------------------- state-update helpers


def test_commit_all_commits_what_status_lists(repo, wt_root, tmp_path):
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    excludes = tmp_path / "excludes"
    excludes.write_text("bridge-written.json\n")
    (info.path / "a.txt").write_text("a1\nworker edit\n")
    (info.path / "new.txt").write_text("new\n")
    (info.path / "ignored.txt").write_text("ignored by the repo\n")
    (info.path / "bridge-written.json").write_text("{}\n")
    sha = gitflow.commit_all(info.path, "Commit leftover work", excludes_file=excludes)
    assert sha == git(info.path, "rev-parse", "HEAD")
    assert git(info.path, "show", "--name-only", "--format=", sha).split() == ["a.txt", "new.txt"]
    assert git(info.path, "log", "-1", "--format=%B").strip() == "Commit leftover work"  # no trailer
    assert gitflow.uncommitted_changes(info.path, excludes_file=excludes) == []


def test_rebase_onto_target_leaves_the_snapshot_out(repo, wt_root):
    dirty(repo)
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    commit_file(info.path, "feature.txt", "work\n", "worker change")
    commit_file(repo, "b.txt", "b1\nuser commit\n", "user commit on main")
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert not ok and gitflow.rebase_fixes(msg)
    assert gitflow.rebase_onto_target(info.path, TID, "main") == (True, "")
    ok, msg = gitflow.check_rebased(repo, TID, "main")
    assert ok, msg
    assert "user edit" not in git(info.path, "show", "HEAD:a.txt")


def test_rebase_onto_target_conflict_leaves_the_branch_as_it_was(repo, wt_root):
    info = gitflow.prepare_worktree(repo, TID, wt_root, None)
    before = commit_file(info.path, "b.txt", "b1\nworker\n", "worker change")
    commit_file(repo, "b.txt", "b1\nuser\n", "user commit on main")
    ok, msg = gitflow.rebase_onto_target(info.path, TID, "main")
    assert not ok and "conflicts in b.txt" in msg
    assert git(info.path, "rev-parse", "HEAD") == before
    assert git(info.path, "status", "--porcelain") == ""  # rebase aborted, nothing in progress


def test_rebase_fixes_only_rebase_problems():
    assert gitflow.rebase_fixes("x is not rebased onto main; run `git rebase --onto main refs/bridge/base/t`")
    assert gitflow.rebase_fixes("x still contains the snapshot of the user's uncommitted work; run `...`")
    assert not gitflow.rebase_fixes(
        "x commits .cursor/mcp.json, which Bridge wrote into the worktree and must not be merged; remove it from "
        "the branch (...), then run `git rebase --onto main refs/bridge/base/t`"
    )
