"""Global, per-user process registry (independent of any project's state folder).

Every child the orchestrator starts -- Windows processes, and WSL cgroup scopes (workers and sandboxes) -- is
recorded here *before it can run unattended*, together with the identity of the orchestrator process that owns it.

Identity = (pid, process creation time). Creation time defeats PID reuse: a recycled pid has a different start
time, so it is never mistaken for the recorded process.

Reaping rules (`reap`):
  * owner still alive (same pid AND same creation time)  -> never touched (an active, legitimate run -- possibly
    another orchestrator instance, another repository or another state folder)
  * owner gone, child gone                                -> stale entry, removed
  * owner gone, child alive                               -> orphan: killed, verified, then removed
  * kill not confirmed                                    -> entry KEPT and reported as "KILL FAILED"
Reaping holds a registry-wide OS lock so concurrent orchestrators never race on the same entry.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

KILL_FAILED = "KILL FAILED"


def default_root() -> Path:
    env = os.environ.get("ORCH_REGISTRY_DIR")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "agent-orchestrator" / "registry"


# ---------------------------------------------------------------- process identity


def process_created(pid: int) -> int | None:
    """Opaque creation timestamp of `pid`, or None if no such process."""
    if not pid or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            if k32.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(code)) and code.value != 259:
                return None  # exited (handle still open somewhere)
            c, e, k, u = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(wintypes.HANDLE(h), ctypes.byref(c), ctypes.byref(e), ctypes.byref(k),
                                       ctypes.byref(u)):
                return None
            return (c.dwHighDateTime << 32) | c.dwLowDateTime
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    try:  # pragma: no cover - posix
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def alive(pid: int | None, created: int | None) -> bool:
    return bool(pid) and created is not None and process_created(pid) == created


def _terminate(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:  # pragma: no cover
        try:
            os.killpg(pid, 9)
        except OSError:
            pass


class _Lock:
    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        deadline = time.monotonic() + 30
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("process registry lock busy")
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()
        return False


class ProcessRegistry:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else default_root()
        self.entries_dir = self.root / "entries"
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        me = os.getpid()
        self.owner = {"pid": me, "created": process_created(me), "token": uuid.uuid4().hex}

    # ------------------------------------------------------------ entries

    def register(self, kind: str, **info) -> str:
        eid = uuid.uuid4().hex
        self._write(eid, {"id": eid, "kind": kind, "owner": self.owner, "info": info,
                          "registered": time.strftime("%Y-%m-%dT%H:%M:%S")})
        return eid

    def update(self, eid: str, **info) -> None:
        data = self.get(eid)
        if data is None:
            return
        data["info"].update(info)
        self._write(eid, data)

    def remove(self, eid: str) -> None:
        (self.entries_dir / f"{eid}.json").unlink(missing_ok=True)

    def get(self, eid: str) -> dict | None:
        try:
            return json.loads((self.entries_dir / f"{eid}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def entries(self) -> list[dict]:
        out = []
        for p in sorted(self.entries_dir.glob("*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                p.rename(p.with_suffix(".bad"))  # never silently forget: quarantine for a human
        return out

    def _write(self, eid: str, data: dict) -> None:
        tmp = self.entries_dir / f"{eid}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.entries_dir / f"{eid}.json")

    # ------------------------------------------------------------ reaping

    async def reap(self, wsl_kill: Callable[[dict], Awaitable[bool]] | None = None) -> list[str]:
        """Clean up entries whose owning orchestrator is gone. Returns a human-readable log; lines starting
        with KILL_FAILED mean a process could not be confirmed dead (its entry is kept)."""
        log: list[str] = []
        with _Lock(self.root / "registry.lock"):
            for e in self.entries():
                owner = e.get("owner") or {}
                if alive(owner.get("pid"), owner.get("created")):
                    continue  # active run (this or another orchestrator): never touch
                info = e.get("info") or {}
                label = info.get("label") or e["id"]
                if e.get("kind") == "win":
                    pid, created = info.get("pid"), info.get("created")
                    if alive(pid, created):
                        _terminate(pid)
                        for _ in range(50):
                            if not alive(pid, created):
                                break
                            time.sleep(0.1)
                        if alive(pid, created):
                            log.append(f"{KILL_FAILED} for {label} (pid {pid}); entry kept")
                            continue
                        log.append(f"killed orphan {label} (pid {pid})")
                    else:
                        log.append(f"removed stale entry {label}")
                elif e.get("kind") == "wsl-scope":
                    ok = await wsl_kill(info) if wsl_kill else False
                    if not ok:
                        log.append(f"{KILL_FAILED} for {label} (WSL units {info.get('units')}); entry kept")
                        continue
                    log.append(f"stopped orphan WSL scope(s) {info.get('units')} ({label})")
                else:
                    log.append(f"removed unknown entry {label}")
                self.remove(e["id"])
        return log
