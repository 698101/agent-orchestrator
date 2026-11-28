"""Worker abstraction and shared subprocess runner."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from ..models import WorkerRequest, WorkerResult

RATE_LIMIT_RE = re.compile(
    r"(usage limit|rate limit|rate_limit|too many requests|\b429\b|quota exceeded|limit reached|try again (later|in))",
    re.IGNORECASE,
)
AUTH_RE = re.compile(r"(401 unauthorized|not logged in|please (log|sign) in|token_expired|refresh token)", re.IGNORECASE)


class WorkerUnavailable(Exception):
    """Worker cannot run (not installed, not authenticated, or provider usage limit)."""


@dataclass
class ProcResult:
    returncode: int | None
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:  # pragma: no cover - posix
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            pass


async def run_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout_s: float = 900,
    log_path: str | None = None,
    on_kill: Callable[[], Awaitable[None]] | None = None,
) -> ProcResult:
    """Run a child process without a shell; capture output; kill the whole tree on timeout/cancel."""
    start = time.monotonic()
    kwargs: dict = {}
    if os.name != "nt":  # pragma: no cover
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    timed_out = False
    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None), timeout=timeout_s
        )
    except asyncio.TimeoutError:
        timed_out = True
        if on_kill:  # e.g. kill the Linux process group behind wsl.exe
            await on_kill()
        _kill_tree(proc.pid)
        out_b, err_b = await proc.communicate()
    except asyncio.CancelledError:
        if on_kill:
            await asyncio.shield(on_kill())
        _kill_tree(proc.pid)
        raise
    res = ProcResult(
        proc.returncode,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        time.monotonic() - start,
        timed_out,
    )
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"$ {' '.join(argv)}\n# cwd={cwd} rc={res.returncode} timed_out={timed_out} "
                     f"duration={res.duration_s:.1f}s\n")
            if stdin_text:
                fh.write("----- stdin -----\n" + stdin_text + "\n")
            fh.write("----- stdout -----\n" + res.stdout + "\n----- stderr -----\n" + res.stderr)
    return res


class Worker(ABC):
    """A coding agent that can implement or review a task inside a directory."""

    name: str
    capabilities: tuple[str, ...] = ("implement", "review")
    test_hint: str | None = None  # how this worker can run tests in its own environment

    @abstractmethod
    async def run(self, req: WorkerRequest) -> WorkerResult: ...

    async def check_available(self) -> tuple[bool, str]:
        return True, "ok"
