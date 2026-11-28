"""Repository-wide execution lease: at most one orchestrator process runs or
recovers a repository at a time (prevents two `resume`s driving the same attempt).

The lease is an OS-held lock on `.orch/run.lock` (msvcrt on Windows, flock on
POSIX). The OS releases it when the owning process exits for any reason, so
there is no PID-file staleness logic and no check-then-unlink race. The lock
file is never deleted; its JSON content is informational only.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

_LOCK_OFFSET = 1 << 20  # Windows locks are mandatory: lock a byte past the info text so it stays readable


class LeaseHeld(RuntimeError):
    pass


class RepoLease:
    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "orchestrator-run.lock"
        self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def _owner_info(self) -> str:
        try:
            info = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            return f"pid {info.get('pid')} since {info.get('since')}"
        except (OSError, json.JSONDecodeError):
            return "another process"

    def acquire(self) -> None:
        if self._fh is not None:
            raise LeaseHeld("lease already held by this RepoLease")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(_LOCK_OFFSET)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - posix
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise LeaseHeld(f"repository is being orchestrated by {self._owner_info()}") from None
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "since": time.strftime("%Y-%m-%dT%H:%M:%S")}))
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(_LOCK_OFFSET)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
