"""M10: Bridge runs the task's verification commands itself, in the worktree."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

OUTPUT_TAIL_BYTES = 4096
_DRAIN_AFTER_KILL_S = 2.0
_DRAIN_AFTER_EXIT_S = 5.0


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


async def _read_tail(stream: asyncio.StreamReader, buf: bytearray) -> None:
    while chunk := await stream.read(65536):
        buf.extend(chunk)
        if len(buf) > OUTPUT_TAIL_BYTES:
            del buf[: len(buf) - OUTPUT_TAIL_BYTES]


async def _run_one(
    command: str,
    cwd: Path,
    timeout_s: int,
    env: Mapping[str, str] | None,
    wrap: Callable[[list[str]], list[str]] | None,
) -> dict[str, Any]:
    argv = ["/bin/sh", "-c", command]
    if wrap is not None:
        argv = wrap(argv)
    start = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=dict(env) if env is not None else None,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        return {
            "command": command,
            "exit_code": None,
            "output": f"could not start command: {e}",
            "duration_s": round(time.monotonic() - start, 3),
            "timed_out": False,
        }

    buf = bytearray()
    assert proc.stdout is not None
    reader = asyncio.create_task(_read_tail(proc.stdout, buf))
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout_s)
    except TimeoutError:
        timed_out = True
        _killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
    except asyncio.CancelledError:
        _killpg(proc.pid, signal.SIGKILL)
        reader.cancel()
        raise
    try:
        # A backgrounded grandchild may still hold the pipe open; don't wait forever for EOF.
        await asyncio.wait_for(reader, _DRAIN_AFTER_KILL_S if timed_out else _DRAIN_AFTER_EXIT_S)
    except TimeoutError:
        reader.cancel()
    output = bytes(buf).decode("utf-8", errors="replace")
    if timed_out:
        output += f"\n[bridge] timed out after {timeout_s}s; process group killed"
    return {
        "command": command,
        "exit_code": proc.returncode,
        "output": output,
        "duration_s": round(time.monotonic() - start, 3),
        "timed_out": timed_out,
    }


async def run_verification(
    commands: list[str],
    cwd: Path,
    *,
    timeout_s: int,
    env: Mapping[str, str] | None = None,
    wrap: Callable[[list[str]], list[str]] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Run each command with `/bin/sh -c` (wrapped, e.g. in sandbox-exec, when `wrap` is given).
    Report per command: {"command", "exit_code", "output" (tail, ~4 KB), "duration_s", "timed_out"}.
    ok = every command exited 0. Runs all commands even after a failure."""
    report: list[dict[str, Any]] = []
    for command in commands:
        if not command.strip():
            continue
        report.append(await _run_one(command, cwd, timeout_s, env, wrap))
    ok = bool(report) and all(r["exit_code"] == 0 and not r["timed_out"] for r in report)
    return ok, report
