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
    orphans_killed: int = 0


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:  # pragma: no cover - posix
        # The child was started in its own session, so its pid IS the original process-group id; never look
        # it up again (getpgid fails once the leader has exited while descendants live on).
        try:
            os.killpg(pid, 9)
        except Exception:
            pass


# ---------------------------------------------------------------- process containment
#
# Windows: each run gets its OWN Job Object (KILL_ON_JOB_CLOSE). When the direct child exits -- normally, on
# timeout or on cancel -- the job is terminated, so descendants that detached their streams cannot outlive the
# run; if the orchestrator itself dies, the OS closes the handle and kills the tree. POSIX: each run is its own
# session/process group, killed by its original pgid after the child exits. Processes neither mechanism can
# reach (Linux processes behind wsl.exe) are handled by a caller-supplied, *verified* cleanup command, and
# durable process records let recovery retry cleanup after a crash.


class _Job:  # pragma: no cover - Windows only
    _k32 = None

    @classmethod
    def _kernel32(cls):
        if cls._k32 is None:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.OpenProcess.restype = wintypes.HANDLE
            cls._k32 = k32
        return cls._k32

    def __init__(self) -> None:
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

        class ACCOUNTING(ctypes.Structure):
            _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                        ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                        ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                        ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

        self._ctypes, self._wt, self._ACCOUNTING = ctypes, wintypes, ACCOUNTING
        k32 = self._kernel32()
        h = k32.CreateJobObjectW(None, None)
        if not h:
            raise OSError(ctypes.get_last_error())
        self.handle = wintypes.HANDLE(h)
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(self.handle)
            raise OSError(ctypes.get_last_error())

    def assign(self, pid: int) -> bool:
        k32, wt = self._kernel32(), self._wt
        h = k32.OpenProcess(0x0100 | 0x0001, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not h:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(self.handle, wt.HANDLE(h)))
        finally:
            k32.CloseHandle(wt.HANDLE(h))

    def active(self) -> int:
        info = self._ACCOUNTING()
        ok = self._kernel32().QueryInformationJobObject(self.handle, 1, self._ctypes.byref(info),
                                                        self._ctypes.sizeof(info), None)
        return int(info.ActiveProcesses) if ok else -1

    def terminate(self) -> None:
        self._kernel32().TerminateJobObject(self.handle, 1)

    def terminate_and_close(self) -> int:
        """Kill everything still in the job; returns how many processes were still alive (-1 = unknown)."""
        left = self.active()
        k32 = self._kernel32()
        k32.TerminateJobObject(self.handle, 1)
        k32.CloseHandle(self.handle)
        return left


def _new_job():
    if os.name != "nt":
        return None
    try:
        return _Job()
    except Exception:
        return None


def _contain(pid: int) -> bool:
    """Back-compat probe used by tests: can a process be placed in a fresh kill-on-close job?"""
    job = _new_job()
    if job is None:
        return False
    try:
        return job.assign(pid)
    finally:
        job._kernel32().CloseHandle(job.handle)  # pragma: no cover


def _kill_group(pgid: int) -> None:  # pragma: no cover - posix
    try:
        os.killpg(pgid, 9)
    except (ProcessLookupError, PermissionError):
        pass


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


CLEANUP_FAILED = "CLEANUP FAILED"
DRAIN_TIMEOUT_S = 15.0


async def run_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout_s: float = 900,
    log_path: str | None = None,
    on_kill: Callable[[], Awaitable[bool | None]] | None = None,
    proc_record: Path | None = None,
    kill_argv: list[str] | None = None,
    label: str = "",
    require_containment: bool = False,
    cleanup: Callable[[], Awaitable[bool]] | None = None,
) -> ProcResult:
    """Run a child process without a shell and capture its output.

    On every exit path the whole process tree is terminated (per-run job / process group), and an optional
    `cleanup` coroutine (e.g. verified WSL process-group kill) must report success. If termination cannot be
    confirmed, the durable `proc_record` is KEPT for recovery and WorkerUnavailable is raised (or the
    cancellation propagates), so no caller proceeds while an old process may still be running."""
    start = time.monotonic()
    kwargs: dict = {}
    if os.name != "nt":  # pragma: no cover
        kwargs["start_new_session"] = True
    job = _new_job()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    contained = bool(job and job.assign(proc.pid))
    if require_containment and not contained:
        _kill_tree(proc.pid)
        await proc.communicate()
        if job:
            job.terminate_and_close()
        raise WorkerUnavailable("could not place child process in a kill-on-close job object; refusing to run "
                                "uncontained (fail closed)")
    if proc_record is not None:
        _write_record(proc_record, {"pid": proc.pid, "pgid": proc.pid if os.name != "nt" else None,
                                    "contained": contained, "kill_argv": kill_argv, "label": label,
                                    "started": time.strftime("%Y-%m-%dT%H:%M:%S")})

    async def finish() -> tuple[bool, int]:
        """Terminate descendants and run the verified cleanup. Returns (confirmed, orphans_killed)."""
        orphans = 0
        if job is not None:
            orphans = max(job.terminate_and_close(), 0)
        elif os.name != "nt":  # pragma: no cover
            _kill_group(proc.pid)
        ok = True
        if cleanup is not None:
            try:
                ok = bool(await cleanup())
            except Exception:
                ok = False
        return ok, orphans

    timed_out = False
    drain_stuck = False
    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None), timeout=timeout_s
        )
    except asyncio.TimeoutError:
        timed_out = True
        if on_kill:  # e.g. kill the Linux process group behind wsl.exe
            await on_kill()
        # Kill the whole tree (job / original process group) BEFORE draining, then drain with a bound: a
        # descendant holding the pipes open must not hang the orchestrator before cleanup runs.
        if job is not None:
            job.terminate()
        _kill_tree(proc.pid)
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=DRAIN_TIMEOUT_S)
        except asyncio.TimeoutError:
            out_b, err_b = b"", b"[output pipes still held open after kill; cleanup unconfirmed]"
            drain_stuck = True
    except asyncio.CancelledError:
        if on_kill:
            await asyncio.shield(on_kill())
        _kill_tree(proc.pid)
        confirmed, _ = await asyncio.shield(finish())
        if proc_record is not None and confirmed:
            proc_record.unlink(missing_ok=True)
        raise
    confirmed, orphans = await finish()
    if drain_stuck:
        confirmed = False  # something still holds the child's pipes: we cannot claim the tree is gone
    if not confirmed:
        raise WorkerUnavailable(f"{CLEANUP_FAILED}: could not confirm that all processes of {label or argv[0]} "
                                f"terminated; process record kept for recovery ({proc_record})")
    if proc_record is not None:
        proc_record.unlink(missing_ok=True)
    res = ProcResult(
        proc.returncode,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        time.monotonic() - start,
        timed_out,
        orphans,
    )
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"$ {' '.join(argv)}\n# cwd={cwd} rc={res.returncode} timed_out={timed_out} "
                     f"duration={res.duration_s:.1f}s orphans_killed={orphans}\n")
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
