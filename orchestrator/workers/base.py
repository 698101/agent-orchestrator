"""Worker abstraction and shared subprocess runner."""

from __future__ import annotations

import asyncio
import json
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


# ---------------------------------------------------------------- process containment
#
# Windows: every child is placed in one Job Object created with KILL_ON_JOB_CLOSE. If the orchestrator dies
# (crash, kill, power-off of the console), the OS closes the job handle and terminates every worker tree.
# Processes the job cannot reach (Linux processes behind wsl.exe; POSIX sessions) are recorded in durable
# process records with a kill command; `reap_orphans` runs those commands during recovery.

_JOB = None
_JOB_FAILED = False


def _windows_job():  # pragma: no cover - exercised on Windows only
    global _JOB, _JOB_FAILED
    if _JOB is not None or _JOB_FAILED:
        return _JOB
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error())
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error())
        _JOB = (k32, wintypes.HANDLE(job))
    except Exception:
        _JOB_FAILED = True
    return _JOB


def _contain(pid: int) -> bool:
    """Put a freshly started child into the kill-on-close job. Returns False if containment failed."""
    if os.name != "nt":
        return False
    job = _windows_job()
    if job is None:
        return False
    k32, handle = job
    from ctypes import wintypes
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0100 | 0x0001, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    if not h:
        return False
    try:
        return bool(k32.AssignProcessToJobObject(handle, wintypes.HANDLE(h)))
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


def _write_record(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


async def reap_orphans(proc_dir: Path, env: dict[str, str]) -> list[str]:
    """Kill worker processes recorded by a previous (crashed) orchestrator process. Returns what was done."""
    done: list[str] = []
    if not proc_dir.exists():
        return done
    for rec in sorted(proc_dir.glob("*.json")):
        try:
            data = json.loads(rec.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            rec.unlink(missing_ok=True)
            continue
        if data.get("kill_argv"):
            kr = await run_process(data["kill_argv"], cwd=".", env=env, timeout_s=60)
            if kr.returncode != 0:
                done.append(f"KILL FAILED for {data.get('label')} (rc={kr.returncode}): {kr.stdout[-200:]} "
                            f"{kr.stderr[-200:]}; record kept")
                continue  # keep the record: recovery must not forget a process it could not stop
            done.append(f"ran kill command for {data.get('label')}")
        if os.name != "nt" and data.get("pgid"):  # pragma: no cover - posix
            try:
                os.killpg(int(data["pgid"]), 9)
                done.append(f"killed process group {data['pgid']}")
            except (ProcessLookupError, PermissionError):
                pass
        if os.name == "nt" and not data.get("contained", False):
            done.append(f"pid {data.get('pid')} was not job-contained; verify it exited")
        rec.unlink(missing_ok=True)
    return done


async def run_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout_s: float = 900,
    log_path: str | None = None,
    on_kill: Callable[[], Awaitable[None]] | None = None,
    proc_record: Path | None = None,
    kill_argv: list[str] | None = None,
    label: str = "",
    require_containment: bool = False,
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
    contained = _contain(proc.pid)
    if require_containment and not contained:
        _kill_tree(proc.pid)
        await proc.communicate()
        raise WorkerUnavailable("could not place child process in the kill-on-close job object; refusing to run "
                                "uncontained (fail closed)")
    if proc_record is not None:
        _write_record(proc_record, {"pid": proc.pid, "pgid": proc.pid if os.name != "nt" else None,
                                    "contained": contained, "kill_argv": kill_argv, "label": label,
                                    "started": time.strftime("%Y-%m-%dT%H:%M:%S")})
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
        if proc_record is not None:
            proc_record.unlink(missing_ok=True)
        raise
    if proc_record is not None:
        proc_record.unlink(missing_ok=True)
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
