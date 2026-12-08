"""Independent audit: one worker (default Codex, built by neither) reviews the orchestrator's
own source read-only, through the same adapter and JSON review schema the engine uses.

The audit runs in a throwaway git worktree of HEAD, so the working copy cannot be touched.
Usage: py examples/independent_audit.py [worker] [--out report.json]
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.config import load_config  # noqa: E402
from orchestrator.factory import build_workers  # noqa: E402
from orchestrator.models import ReviewReport, WorkerRequest, WorkerRole  # noqa: E402
from orchestrator.prompts import REVIEW_SCHEMA  # noqa: E402

PROMPT = """You are an independent security and correctness auditor. Audit this Python repository: a multi-agent
orchestration framework (package `orchestrator/`) that delegates coding tasks to CLI agents in git worktrees,
cross-reviews them, validates with hidden acceptance tests, and enforces budget and security controls.
Read README.md first, then the code under orchestrator/ and tests/. Do NOT modify any file.

Focus on concrete, verifiable defects:
1. Ways a worker could escape its worktree, modify protected controls (code, config, budget, hidden tests),
   leak credentials, or trigger paid API usage.
2. Recovery bugs: states where pause/crash/resume loses work, repeats a completed worker run, or corrupts state.
3. Concurrency bugs between parallel tasks (git, SQLite, merges).
4. Places where untrusted worker or supervisor output is trusted or executed.
5. WSL adapter issues (path translation, process cleanup, environment isolation, git worktree handling).
Cite file and function for every issue. Severity: critical/high = exploitable or data-losing; medium = real but
constrained; low = hardening/nit. Set approved=true only if you find no high/critical issues.
Respond ONLY with JSON matching the provided schema."""


async def main(worker_name: str, out: Path | None, prompt_file: Path | None = None) -> int:
    prompt = prompt_file.read_text(encoding="utf-8") if prompt_file else PROMPT
    cfg = load_config(None)
    from orchestrator.subscription import require_attestation
    require_attestation(cfg.zero_spend, worker_name)
    worker = build_workers(cfg)[worker_name]
    ok, info = await worker.check_available()
    print(f"[{worker_name}] {info}")
    if not ok:
        return 2
    wt = Path(tempfile.mkdtemp(prefix="orch-audit-")).resolve() / "src"
    # autocrlf=false: byte-identical LF checkout, so Linux git (Codex) sees a clean tree, not every file "modified"
    subprocess.run(["git", "-c", "core.autocrlf=false", "worktree", "add", "-q", "--detach", str(wt), "HEAD"], cwd=ROOT,
                   check=True)
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        res = await worker.run(WorkerRequest(task_id="audit", attempt=1, role=WorkerRole.REVIEW, read_only=True,
                                             prompt=prompt, workdir=str(wt), output_schema=REVIEW_SCHEMA,
                                             timeout_s=3600, log_path=str(wt.parent / "audit.log")))
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True).stdout.strip()
        print(f"audit of {head}: ok={res.ok} {res.duration_s:.0f}s tokens={res.usage.total} worktree_unchanged={not dirty}")
        if not res.ok:
            print(res.error)
            return 1
        report = ReviewReport.model_validate(res.structured or json.loads(res.final_message))
        data = {"commit": head, "auditor": worker_name, **report.model_dump()}
        if out:
            out.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(json.dumps(data, indent=2))
        return 0
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=ROOT, capture_output=True)


if __name__ == "__main__":
    argv = sys.argv[1:]
    out = Path(argv[argv.index("--out") + 1]) if "--out" in argv else None
    pf = Path(argv[argv.index("--prompt") + 1]) if "--prompt" in argv else None
    args = [a for a in argv if not a.startswith("--") and a not in (str(out), str(pf))]
    sys.exit(asyncio.run(main(args[0] if args else "codex", out, pf)))
