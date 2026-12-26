"""Git flow: snapshot -> worktree -> (worker commits + rebases) -> check -> ff-merge -> cleanup.

See spec "Git flow: snapshot, rebase, merge" and AGENTS.md "Git flow". All git calls via subprocess.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class GitError(Exception):
    """A git step failed. str(e) is a message fit for the user; .detail has git's stderr."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


@dataclass
class WorktreeInfo:
    path: Path
    branch: str  # bridge/<id>
    base_ref: str  # refs/bridge/base/<id>
    base_commit: str
    snapshot: bool  # True if uncommitted work was captured


SNAPSHOT_PREFIX = "bridge: snapshot"
_FALLBACK_NAME = "Bridge"
_FALLBACK_EMAIL = "bridge@localhost"
_INSTRUCTION_FILES = ("CLAUDE.md", "AGENTS.md")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Inherited env vars that would point git at some other repo/index than the one we pass with -C.
_GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


# ---------------------------------------------------------------------------- helpers


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"  # stable, parseable messages
    if extra:
        env.update(extra)
    return env


def _run(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            env=env if env is not None else _env(),
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as e:  # git binary missing
        raise GitError("git is not installed or not on PATH", str(e)) from e


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None, what: str | None = None) -> str:
    """Run git, return stripped stdout; GitError on non-zero exit."""
    p = _run(cwd, *args, env=env)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise GitError(f"{what or 'git ' + args[0]} failed: {_first_line(detail)}", detail)
    return p.stdout.strip()


def _ok(cwd: Path, *args: str) -> bool:
    return _run(cwd, *args).returncode == 0


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return "unknown error"


def _rev(repo: Path, rev: str) -> str | None:
    """Commit sha for `rev`, or None if it doesn't resolve to a commit."""
    p = _run(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
    return p.stdout.strip() if p.returncode == 0 else None


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    p = _run(repo, "merge-base", "--is-ancestor", a, b)
    if p.returncode in (0, 1):
        return p.returncode == 0
    raise GitError("git merge-base failed", p.stderr.strip())


def _check_task_id(task_id: str) -> None:
    bad = ".." in task_id or task_id.endswith((".", ".lock"))
    if bad or not _TASK_ID_RE.match(task_id):
        raise GitError(f"invalid task id {task_id!r}: use letters, digits, '.', '-' and '_' only")


def _names(task_id: str) -> tuple[str, str]:
    """(branch name, base ref) for a task."""
    return f"bridge/{task_id}", f"refs/bridge/base/{task_id}"


def _snapshot_base(repo: Path, base_ref: str) -> str | None:
    """sha of refs/bridge/base/<id> if it is a Bridge snapshot commit, else None."""
    sha = _rev(repo, base_ref)
    if sha is None:
        return None
    msg = _git(repo, "log", "-1", "--format=%B", sha)
    return sha if msg.startswith(SNAPSHOT_PREFIX) else None


def _contains_snapshot(repo: Path, base_ref: str, target: str, tip: str) -> bool:
    """True if `tip` carries the user's snapshot beyond `target`: either the original snapshot
    commit, or a rebased copy of it (`git rebase <target>` rewrites the sha, keeps the message)."""
    snap = _snapshot_base(repo, base_ref)
    if snap is not None and _is_ancestor(repo, snap, tip) and not _is_ancestor(repo, snap, target):
        return True
    subjects = _git(repo, "log", "--format=%s", tip, f"^{target}").splitlines()
    return any(s.startswith(SNAPSHOT_PREFIX) for s in subjects)


def _identity_env(repo: Path) -> dict[str, str]:
    """Fallback author/committer for commit-tree, only for the parts git has no identity for."""
    extra: dict[str, str] = {}
    for key, fallback in (("name", _FALLBACK_NAME), ("email", _FALLBACK_EMAIL)):
        if _run(repo, "config", f"user.{key}").stdout.strip():
            continue
        for role in ("AUTHOR", "COMMITTER"):
            var = f"GIT_{role}_{key.upper()}"
            if not os.environ.get(var):
                extra[var] = fallback
    return extra


def _copy_user_index(repo: Path, dest: Path) -> bool:
    """Copy the user's index file to dest, keeping its mtime (git's racy-entry check compares
    file times with the index's). False if there is no index to copy."""
    src = _run(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip()
    if not src or not Path(src).is_file():
        return False
    try:
        shutil.copy2(src, dest)
    except OSError:
        return False
    return True


def _snapshot_tree_from_user_index(repo: Path, index: Path, env: dict[str, str]) -> str | None:
    """Tree of the working tree, from a copy of the user's index. The copy carries the user's stat
    cache, so `add -A` reads only files that changed; starting from `read-tree HEAD` instead makes
    git hash every tracked file (~30 s on a repo with gigabytes of tracked files). Entries marked
    assume-unchanged or skip-worktree are cleared first, since `add -A` would skip them. None if
    git can't use the copy (the caller then starts from HEAD)."""
    listing = _run(repo, "ls-files", "-v", "-z", env=env)
    if listing.returncode != 0:
        return None
    # `ls-files -v`: lowercase tag = assume-unchanged, "S" = skip-worktree.
    flagged = [e[2:] for e in listing.stdout.split("\0") if len(e) > 2 and (e[0].islower() or e[0] == "S")]
    if flagged:
        p = subprocess.run(
            ["git", "-C", str(repo), "update-index", "--no-assume-unchanged", "--no-skip-worktree", "-z", "--stdin"],
            input="\0".join(flagged) + "\0",
            capture_output=True,
            text=True,
            env=env,
        )
        if p.returncode != 0:
            return None
    if _run(repo, "add", "-A", env=env).returncode != 0:
        return None
    p = _run(repo, "write-tree", env=env)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _snapshot(repo: Path, task_id: str, head: str) -> tuple[str, bool]:
    """Commit the user's working tree (tracked edits + untracked, not ignored) on top of HEAD
    using a throwaway index, so the user's index and files are never touched.
    Returns (base commit, snapshot?)."""
    if _run(repo, "config", "--bool", "core.sparseCheckout").stdout.strip() == "true":
        # A fresh index has no skip-worktree bits, so `add -A` would record every file outside
        # the sparse cone as deleted.
        raise GitError(
            "sparse checkouts can't be snapshotted; pass base_branch to start from a branch tip"
        )
    with tempfile.TemporaryDirectory(prefix="bridge-index-") as tmp:
        index = Path(tmp) / "index"
        env = _env({"GIT_INDEX_FILE": str(index)})
        tree = _snapshot_tree_from_user_index(repo, index, env) if _copy_user_index(repo, index) else None
        if tree is None:
            index.unlink(missing_ok=True)
            _git(repo, "read-tree", head, env=env, what="snapshot (read-tree)")
            _git(repo, "add", "-A", env=env, what="snapshot (add -A)")
            tree = _git(repo, "write-tree", env=env, what="snapshot (write-tree)")
    if tree == _git(repo, "rev-parse", f"{head}^{{tree}}"):
        return head, False
    commit = _git(
        repo,
        "commit-tree",
        "--no-gpg-sign",
        tree,
        "-p",
        head,
        "-m",
        f"{SNAPSHOT_PREFIX} of uncommitted work ({task_id})",
        env=_env(_identity_env(repo)),
        what="snapshot (commit-tree)",
    )
    return commit, True


def _worktrees(repo: Path) -> list[dict[str, str]]:
    """Parsed `git worktree list --porcelain`: one dict per checkout (keys: worktree, HEAD,
    branch, and flags such as bare/detached/prunable mapped to "")."""
    out = _git(repo, "worktree", "list", "--porcelain")
    entries: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in out.splitlines() + [""]:
        if not line:
            if cur:
                entries.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value
    return entries


# ---------------------------------------------------------------------------- public API


def repo_root(path: Path) -> Path:
    """Top level of the git repo containing `path`. GitError if not a repo."""
    if not Path(path).is_dir():
        raise GitError(f"{path} is not a directory")
    p = _run(Path(path), "rev-parse", "--show-toplevel")
    if p.returncode != 0 or not p.stdout.strip():
        raise GitError(f"{path} is not inside a git repository (with a working tree)", p.stderr.strip())
    return Path(p.stdout.strip()).resolve()


def common_git_dir(repo: Path) -> Path:
    """Absolute path of the shared .git dir (git rev-parse --git-common-dir)."""
    out = _git(Path(repo), "rev-parse", "--git-common-dir", what=f"{repo}: not a git repository")
    p = Path(out)
    return (p if p.is_absolute() else Path(repo) / p).resolve()


def branch_exists(repo: Path, name: str) -> bool:
    """True if refs/heads/<name> exists in `repo` and points at a commit."""
    if not name or name.startswith("-"):
        return False
    return _rev(Path(repo), f"refs/heads/{name}") is not None


def uncommitted_changes(worktree: Path, *, excludes_file: Path | None = None) -> list[str]:
    """`git status --porcelain` lines for the worktree (tracked edits, staged changes, untracked
    files that aren't ignored). Empty list = clean. `excludes_file` is passed as core.excludesFile,
    the same file the worker's git uses, so a file Bridge wrote for the worker isn't counted."""
    args = ["-c", f"core.excludesFile={excludes_file}"] if excludes_file is not None else []
    p = _run(Path(worktree), *args, "status", "--porcelain", "--untracked-files=all")
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise GitError(f"git status failed: {_first_line(detail)}", detail)
    return [line for line in p.stdout.splitlines() if line.strip()]  # not stripped: column 1 matters


def global_excludes_text() -> str:
    """Text of the user's global git ignore file (core.excludesFile, else git's default
    $XDG_CONFIG_HOME/git/ignore or ~/.config/git/ignore). "" if there is none."""
    p = _run(Path("/"), "config", "--global", "--path", "core.excludesFile")
    value = p.stdout.strip() if p.returncode == 0 else ""
    if value:
        path = Path(value).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        path = (Path(xdg) if xdg else Path.home() / ".config") / "git" / "ignore"
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        return ""


def prepare_worktree(repo: Path, task_id: str, worktrees_root: Path, base_branch: str | None) -> WorktreeInfo:
    """M2. base_branch None: snapshot where the user left off (temp GIT_INDEX_FILE, add -A,
    write-tree, commit-tree -p HEAD; if nothing is uncommitted, use HEAD). Else: tip of base_branch.
    Save as refs/bridge/base/<id>; `git worktree add <root>/<id> -b bridge/<id> <base>`.
    Must not touch the user's index or files."""
    _check_task_id(task_id)
    root = repo_root(repo)
    branch, base_ref = _names(task_id)
    path = Path(worktrees_root).expanduser().resolve() / task_id

    if _rev(root, f"refs/heads/{branch}") is not None:
        raise GitError(f"branch {branch} already exists in {root}")
    if _rev(root, base_ref) is not None:
        raise GitError(f"{base_ref} already exists in {root}; clean up the old task first")
    if path.exists():
        raise GitError(f"worktree path {path} already exists")

    if base_branch is None:
        head = _rev(root, "HEAD")
        if head is None:
            raise GitError(f"{root} has no commits yet; make a first commit before delegating a task")
        base, snapshot = _snapshot(root, task_id, head)
    else:
        tip = _rev(root, f"refs/heads/{base_branch}")
        if tip is None:
            raise GitError(f"base branch {base_branch!r} does not exist in {root}")
        base, snapshot = tip, False

    # Create-only: old value "" makes update-ref fail if the ref appeared meanwhile.
    _git(root, "update-ref", "-m", f"bridge: base of task {task_id}", base_ref, base, "", what="saving base ref")
    path.parent.mkdir(parents=True, exist_ok=True)
    p = _run(root, "worktree", "add", str(path), "-b", branch, base)
    if p.returncode != 0:
        _run(root, "update-ref", "-d", base_ref)
        detail = (p.stderr or p.stdout).strip()
        raise GitError(f"git worktree add failed: {_first_line(detail)}", detail)
    return WorktreeInfo(path=path, branch=branch, base_ref=base_ref, base_commit=base, snapshot=snapshot)


def uncommitted_instruction_text(repo: Path) -> str:
    """Text of root CLAUDE.md / AGENTS.md if they exist but are NOT tracked (so absent from the
    worktree). Returned for the worker prompt; never copied into the worktree. "" if none."""
    root = repo_root(repo)
    parts: list[str] = []
    for name in _INSTRUCTION_FILES:
        f = root / name
        if not f.is_file() or _ok(root, "ls-files", "--error-unmatch", "--", name):
            continue
        text = f.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            parts.append(f"===== {name} (from the source repo; not committed) =====\n\n{text}\n")
    return "\n".join(parts)


def check_rebased(
    repo: Path, task_id: str, target_branch: str, *, forbidden_paths: list[str] | None = None
) -> tuple[bool, str]:
    """M11. True if target_branch is an ancestor of bridge/<id> AND the snapshot commit (when the
    base was a snapshot) is not in the branch AND the branch adds none of `forbidden_paths`
    (repo-relative files Bridge wrote into the worktree, e.g. `.cursor/mcp.json`) relative to
    target_branch. Message explains a False.

    Also (True, "nothing to merge: ...") when the branch has no commits of the worker's own
    beyond target_branch (and the base); the caller should then skip merge()."""
    _check_task_id(task_id)
    root = repo_root(repo)
    branch, base_ref = _names(task_id)
    tip = _rev(root, f"refs/heads/{branch}")
    if tip is None:
        return False, f"branch {branch} does not exist"
    target = _rev(root, f"refs/heads/{target_branch}")
    if target is None:
        return False, f"target branch {target_branch!r} does not exist"

    base = _rev(root, base_ref)
    excludes = [f"^{target}"] + ([f"^{base}"] if base else [])
    own = int(_git(root, "rev-list", "--count", tip, *excludes))
    if own == 0:
        return True, f"nothing to merge: {branch} has no commits beyond {target_branch}"

    rebase_cmd = f"git rebase --onto {target_branch} {base_ref}"
    if not _is_ancestor(root, target, tip):
        return False, f"{branch} is not rebased onto {target_branch}; run `{rebase_cmd}`"
    if _contains_snapshot(root, base_ref, target, tip):
        return False, (
            f"{branch} still contains the snapshot of the user's uncommitted work; "
            f"run `{rebase_cmd}` to leave it out"
        )
    if forbidden_paths:
        added = _git(
            root, "diff", "--name-only", "--no-renames", "--diff-filter=A", target, tip, "--", *forbidden_paths
        )
        if added.strip():
            files = ", ".join(added.split())
            return False, (
                f"{branch} commits {files}, which Bridge wrote into the worktree and must not be merged; "
                f"remove it from the branch (`git rm --cached -- {files}` and commit, or rewrite the commits), "
                f"then run `{rebase_cmd}`"
            )
    return True, f"{own} commit(s) on {branch}, rebased onto {target_branch}"


def commit_all(worktree: Path, message: str, *, excludes_file: Path | None = None) -> str:
    """Commit everything uncommitted in the worktree (what `uncommitted_changes` lists, with the
    same excludes file, so files Bridge wrote for the worker stay out). The repo's own identity,
    no attribution trailer. Returns the new commit's sha."""
    wt = Path(worktree)
    args = ["-c", f"core.excludesFile={excludes_file}"] if excludes_file is not None else []
    _git(wt, *args, "add", "--all", what="git add")
    _git(wt, "commit", "--quiet", "-m", message, env=_env(_identity_env(wt)), what="git commit")
    return _git(wt, "rev-parse", "HEAD")


def rebase_fixes(check_message: str) -> bool:
    """True if a check_rebased failure is one a rebase onto the target fixes (not rebased yet, or
    still carrying the snapshot), rather than e.g. a forbidden file in the branch."""
    return " is not rebased onto " in check_message or " still contains the snapshot " in check_message


def rebase_onto_target(worktree: Path, task_id: str, target_branch: str) -> tuple[bool, str]:
    """Do the worker's rebase for it: `git rebase --onto <target> refs/bridge/base/<id>` in the
    worktree, which also leaves the snapshot of the user's uncommitted work out. On a conflict the
    rebase is aborted (the branch is left as it was) and the message names the files."""
    _check_task_id(task_id)
    _branch, base_ref = _names(task_id)
    wt = Path(worktree)
    p = _run(wt, "rebase", "--onto", f"refs/heads/{target_branch}", base_ref, env=_env(_identity_env(wt)))
    if p.returncode == 0:
        return True, ""
    conflicts = _run(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
    _run(wt, "rebase", "--abort")
    files = f" (conflicts in {', '.join(conflicts[:5])}{', ...' if len(conflicts) > 5 else ''})" if conflicts else ""
    return False, f"rebasing onto {target_branch} failed{files}: {_first_line((p.stderr or p.stdout).strip())}"


def merge(repo: Path, task_id: str, target_branch: str) -> tuple[bool, str]:
    """M12. Fast-forward target_branch to bridge/<id>. If a checkout has target_branch checked out
    (git worktree list --porcelain), run `git merge --ff-only` there; else move the ref with
    update-ref after an ancestor check. Never push. Returns (ok, message or merged sha)."""
    _check_task_id(task_id)
    root = repo_root(repo)
    branch, base_ref = _names(task_id)
    target_ref = f"refs/heads/{target_branch}"
    new = _rev(root, f"refs/heads/{branch}")
    if new is None:
        return False, f"branch {branch} does not exist"
    old = _rev(root, target_ref)
    if old is None:
        return False, f"target branch {target_branch!r} does not exist"
    if _is_ancestor(root, new, old):
        return True, old  # already contained: nothing to do
    if _contains_snapshot(root, base_ref, old, new):
        return False, f"refusing to merge: {branch} still contains the snapshot of uncommitted work"

    checkout = next(
        (
            Path(w["worktree"])
            for w in _worktrees(root)
            if w.get("branch") == target_ref and "bare" not in w and "prunable" not in w
        ),
        None,
    )
    if checkout is not None:
        p = _run(checkout, "merge", "--ff-only", branch)
        if p.returncode != 0:
            return False, (p.stderr.strip() + "\n" + p.stdout.strip()).strip() or "git merge --ff-only failed"
        return True, _git(root, "rev-parse", target_ref)

    if not _is_ancestor(root, old, new):
        return False, f"not a fast-forward: {target_branch} has commits that {branch} lacks; rebase again"
    p = _run(root, "update-ref", "-m", f"bridge: fast-forward to {branch}", target_ref, new, old)
    if p.returncode != 0:
        return False, p.stderr.strip() or f"could not move {target_branch}"
    return True, new


def cleanup(repo: Path, task_id: str, worktree_path: Path, *, delete_branch: bool) -> None:
    """Remove the worktree (force), delete refs/bridge/base/<id>, and bridge/<id> if delete_branch."""
    _check_task_id(task_id)
    root = repo_root(repo)
    branch, base_ref = _names(task_id)
    _run(root, "worktree", "remove", "--force", str(worktree_path))  # fails if already gone: fine
    _git(root, "worktree", "prune")
    if _rev(root, base_ref) is not None:
        _git(root, "update-ref", "-d", base_ref, what=f"deleting {base_ref}")
    if delete_branch and _rev(root, f"refs/heads/{branch}") is not None:
        _git(root, "branch", "-D", branch, what=f"deleting branch {branch}")
