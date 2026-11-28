"""Sandboxed test runner for coding agents (replaces their host `pytest` permission).

Claude Code runs natively on Windows; letting it execute `pytest` directly would run untrusted test code on the
host. Instead it is allowed exactly this command:

    <python> -I <this file> [pytest args...]

which bundles the current worktree (tracked + untracked, never .git) and runs `python3 -m pytest` inside the same
isolated WSL sandbox used for validation. Output is bounded. The exit code is pytest's. Results are advisory for
the agent; acceptance is still decided by the orchestrator's trusted harness.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))  # -I does not add the script dir; import the orchestrator from its own checkout


def command_prefix() -> str:
    """The exact command agents are allowed to run (forward slashes for Git Bash / permission matching)."""
    return f"{Path(sys.executable).as_posix()} -I {Path(__file__).resolve().as_posix()}"


async def main(args: list[str]) -> int:
    from orchestrator.config import load_config
    from orchestrator.sandbox.backend import Limits, WslSandboxExecutor, tar_from_worktree
    cfg = load_config(None)
    if cfg.sandbox.backend != "wsl-sandbox":
        print("sandboxed test runner unavailable: sandbox backend is not wsl-sandbox (refusing to run on the host)")
        return 3
    scratch = Path(tempfile.gettempdir()) / "orch-worker-tests"
    scratch.mkdir(parents=True, exist_ok=True)
    ex = WslSandboxExecutor(cfg.sandbox, cfg.security, scratch)
    tar = tar_from_worktree(Path.cwd(), scratch / f"{uuid.uuid4().hex}.tar")
    try:
        safe = [a for a in args if not a.startswith(("-p", "--pdb", "--trace"))][:50]
        res = await ex.run([(tar, ".")], ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", *safe],
                           Limits(wall_s=min(cfg.sandbox.wall_s, 300), mem_mb=cfg.sandbox.mem_mb,
                                  tasks=cfg.sandbox.tasks, stdout_bytes=200_000, stderr_bytes=100_000),
                           label="worker-test")
    finally:
        tar.unlink(missing_ok=True)
    if res.error:
        print(f"sandbox error: {res.error}")
        return 3
    sys.stdout.write(res.stdout[-200_000:])
    if res.stderr.strip():
        sys.stdout.write("\n--- stderr ---\n" + res.stderr[-50_000:])
    for flag, msg in ((res.timed_out, "TIME LIMIT EXCEEDED"), (res.oom, "MEMORY LIMIT EXCEEDED"),
                      (res.output_limit_exceeded, "OUTPUT LIMIT EXCEEDED")):
        if flag:
            print(f"\n[sandbox: {msg}]")
    return res.exit_code if isinstance(res.exit_code, int) and 0 <= res.exit_code < 256 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
