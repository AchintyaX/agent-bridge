"""Which build of agent-bridge this is: the version, plus the git commit when it was installed from
a git URL (`uv tool install git+https://...`), which is how two installs of 0.1.0 differ."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

DIST = "agent-bridge"


@dataclass(frozen=True)
class Build:
    version: str
    commit: str | None = None  # full sha, for an install from git
    local: bool = False  # installed from a folder (a checkout), possibly editable

    @property
    def id(self) -> str:
        """What tells two builds apart: the commit when known, else the version."""
        return self.commit or self.version

    @property
    def label(self) -> str:
        if self.commit:
            return f"{self.version} @ {self.commit[:10]}"
        return f"{self.version} (local checkout)" if self.local else self.version


def _from(dist: metadata.Distribution) -> Build:
    try:
        info = json.loads(dist.read_text("direct_url.json") or "{}")
    except ValueError:
        info = {}
    info = info if isinstance(info, dict) else {}
    vcs = info.get("vcs_info")
    commit = str(vcs["commit_id"]) if isinstance(vcs, dict) and vcs.get("commit_id") else None
    local = commit is None and str(info.get("url", "")).startswith("file:")
    return Build(dist.version or "unknown", commit, local)


def current() -> Build:
    """This process's build. Read it once at startup: an upgrade rewrites the metadata on disk."""
    try:
        return _from(metadata.distribution(DIST))
    except metadata.PackageNotFoundError:
        import bridge

        return Build(bridge.__version__, local=True)


def at(dist_info: Path) -> Build:
    """The build installed at a `agent_bridge-*.dist-info` folder (another environment's)."""
    return _from(metadata.Distribution.at(dist_info))
