"""Repository-wide execution lease: at most one orchestrator process runs or
recovers a repository at a time (prevents two `resume`s driving the same attempt)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


class LeaseHeld(RuntimeError):
    pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:  # pragma: no cover - posix
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class RepoLease:
    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "run.lock"
        self.held = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    info = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    info = {}
                pid = int(info.get("pid", 0))
                if pid == os.getpid() or pid_alive(pid):
                    raise LeaseHeld(f"repository is being orchestrated by pid {pid} since {info.get('since')}")
                self.path.unlink(missing_ok=True)  # stale: owner process is gone
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "since": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh)
            self.held = True
            return
        raise LeaseHeld("could not acquire repository lease")

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False
