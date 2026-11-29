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
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    output_limit_exceeded: bool = False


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
DEFAULT_STDOUT_LIMIT = 4_000_000  # bytes retained (head + tail)
DEFAULT_STDERR_LIMIT = 1_000_000
HARD_LIMIT_FACTOR = 4  # a process producing more than limit * factor bytes is terminated

_REGISTRY = None  # orchestrator.registry.ProcessRegistry, installed by the engine / CLI


def set_registry(registry) -> None:
    global _REGISTRY
    _REGISTRY = registry


def get_registry():
    return _REGISTRY


class BoundedBuffer:
    """Keeps the first and last `limit/2` bytes of a stream; counts everything. Never grows past `limit`."""

    def __init__(self, limit: int):
        self.limit = max(int(limit), 64)
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, data: bytes) -> None:
        self.total += len(data)
        half = self.limit // 2
        if len(self.head) < half:
            take = data[: half - len(self.head)]
            self.head += take
            data = data[len(take):]
        if data:
            self.tail += data
            if len(self.tail) > half:
                del self.tail[: len(self.tail) - half]

    @property
    def truncated(self) -> bool:
        return self.total > self.limit

    def text(self) -> str:
        if not self.truncated:
            return (bytes(self.head) + bytes(self.tail)).decode("utf-8", errors="replace")
        skipped = self.total - len(self.head) - len(self.tail)
        return (bytes(self.head).decode("utf-8", errors="replace")
                + f"\n...[TRUNCATED: {skipped} of {self.total} bytes omitted]...\n"
                + bytes(self.tail).decode("utf-8", errors="replace"))


def _resume_suspended(pid: int) -> bool:  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if not h:
        return False
    try:
        return ctypes.WinDLL("ntdll").NtResumeProcess(wintypes.HANDLE(h)) == 0
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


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
    stdout_limit: int = DEFAULT_STDOUT_LIMIT,
    stderr_limit: int = DEFAULT_STDERR_LIMIT,
    wsl_scope: dict | None = None,
) -> ProcResult:
    """Run a child process without a shell and capture its output with bounded memory.

    * Windows: the child is created SUSPENDED, put in its own kill-on-close Job Object, registered in the global
      process registry, and only then resumed -- no descendant can start outside the job.
    * Output is streamed into head+tail buffers of `stdout_limit` / `stderr_limit` bytes; a child that keeps
      producing output past `limit * HARD_LIMIT_FACTOR` is terminated (`output_limit_exceeded`).
    * `wsl_scope` ({"units": [...], ...}) is registered BEFORE the child starts, so a crash at any point leaves a
      record recovery can act on.
    * On every exit path the whole tree is terminated and `cleanup` (e.g. verified WSL scope kill) must succeed;
      otherwise the records are kept and WorkerUnavailable("CLEANUP FAILED ...") is raised."""
    start = time.monotonic()
    registry = _REGISTRY
    scope_eid = registry.register("wsl-scope", label=label, **wsl_scope) if (registry and wsl_scope) else None
    kwargs: dict = {}
    if os.name != "nt":  # pragma: no cover
        kwargs["start_new_session"] = True
    job = _new_job()
    if os.name == "nt" and job is None and require_containment:
        # Refuse BEFORE launching: an unsuspended, uncontained child could spawn escapees before any check.
        if scope_eid:
            registry.remove(scope_eid)
        raise WorkerUnavailable("could not create a kill-on-close job object; refusing to launch (fail closed)")
    suspended = os.name == "nt" and job is not None
    if suspended:
        kwargs["creationflags"] = 0x00000004  # CREATE_SUSPENDED
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kwargs)
    except BaseException:
        if scope_eid:
            registry.remove(scope_eid)
        if job:
            job.terminate_and_close()
        raise
    contained = bool(job and job.assign(proc.pid))
    win_eid = None
    if registry is not None:
        from ..registry import process_created
        win_eid = registry.register("win" if os.name == "nt" else "posix", label=label, pid=proc.pid,
                                    created=process_created(proc.pid), contained=contained)
    if require_containment and not contained:
        _kill_tree(proc.pid)
        if job:
            job.terminate_and_close()
        await proc.wait()
        if win_eid:
            registry.remove(win_eid)
        if scope_eid:
            registry.remove(scope_eid)
        raise WorkerUnavailable("could not place child process in a kill-on-close job object; refusing to run "
                                "uncontained (fail closed)")
    if proc_record is not None:
        _write_record(proc_record, {"pid": proc.pid, "pgid": proc.pid if os.name != "nt" else None,
                                    "contained": contained, "kill_argv": kill_argv, "label": label,
                                    "started": time.strftime("%Y-%m-%dT%H:%M:%S")})
    if suspended and not _resume_suspended(proc.pid):
        _kill_tree(proc.pid)
        job.terminate_and_close()
        raise WorkerUnavailable("could not resume suspended child process")

    out = BoundedBuffer(stdout_limit)
    err = BoundedBuffer(stderr_limit)
    over = asyncio.Event()

    async def pump(stream, buf: BoundedBuffer, limit: int) -> None:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buf.add(chunk)
            if buf.total > limit * HARD_LIMIT_FACTOR:
                over.set()
                return  # stop reading; the process will be terminated

    async def feed() -> None:
        if stdin_text is None:
            return
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    readers = [asyncio.ensure_future(pump(proc.stdout, out, stdout_limit)),
               asyncio.ensure_future(pump(proc.stderr, err, stderr_limit))]
    feeder = asyncio.ensure_future(feed())

    async def finish() -> tuple[bool, int]:
        """Terminate descendants, run the verified cleanup, drain readers with a bound."""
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
        done, pending = await asyncio.wait(readers + [feeder], timeout=DRAIN_TIMEOUT_S)
        for t in pending:
            t.cancel()
        if pending:
            ok = False  # something still holds the pipes: the tree is not provably gone
        return ok, orphans

    def forget(confirmed: bool) -> None:
        if not confirmed:
            return
        if proc_record is not None:
            proc_record.unlink(missing_ok=True)
        if win_eid:
            registry.remove(win_eid)
        if scope_eid:
            registry.remove(scope_eid)

    timed_out = False
    limit_hit = False
    waiter = asyncio.ensure_future(proc.wait())
    overflow = asyncio.ensure_future(over.wait())
    try:
        done, _ = await asyncio.wait([waiter, overflow], timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        if waiter not in done:
            if overflow in done:
                limit_hit = True
            else:
                timed_out = True
            if on_kill:  # e.g. kill the Linux cgroup behind wsl.exe
                await on_kill()
            if job is not None:
                job.terminate()
            _kill_tree(proc.pid)
            try:
                await asyncio.wait_for(waiter, timeout=DRAIN_TIMEOUT_S)
            except asyncio.TimeoutError:
                pass
    except asyncio.CancelledError:
        if on_kill:
            await asyncio.shield(on_kill())
        _kill_tree(proc.pid)
        confirmed, _ = await asyncio.shield(finish())
        forget(confirmed)
        raise
    finally:
        overflow.cancel()
    confirmed, orphans = await finish()
    if not waiter.done():
        confirmed = False
    if not confirmed:
        raise WorkerUnavailable(f"{CLEANUP_FAILED}: could not confirm that all processes of {label or argv[0]} "
                                f"terminated; recovery records kept")
    forget(True)
    res = ProcResult(
        proc.returncode,
        out.text(),
        err.text(),
        time.monotonic() - start,
        timed_out,
        orphans,
        stdout_truncated=out.truncated,
        stderr_truncated=err.truncated,
        output_limit_exceeded=limit_hit,
    )
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:  # bounded: built only from the bounded buffers
            fh.write(f"$ {' '.join(argv)[:4000]}\n# cwd={cwd} rc={res.returncode} timed_out={timed_out} "
                     f"output_limit_exceeded={limit_hit} duration={res.duration_s:.1f}s orphans_killed={orphans}\n")
            if stdin_text:
                fh.write("----- stdin -----\n" + stdin_text[:200_000] + "\n")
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
