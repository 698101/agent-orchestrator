"""Live check: each worker independently completes a tiny implement task and a
read-only structured review, through the same adapters the orchestrator uses.

Uses your Claude / ChatGPT subscriptions via the official CLIs. No API keys.
Usage: py examples/verify_workers.py [claude] [codex]
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator.config import load_config  # noqa: E402
from orchestrator.factory import build_workers  # noqa: E402
from orchestrator.models import ReviewReport, WorkerRequest, WorkerRole  # noqa: E402
from orchestrator.prompts import REVIEW_SCHEMA  # noqa: E402

TASK = ("Create a file `mathutil.py` containing a function `add(a, b)` that returns a + b, and a pytest "
        "file `test_mathutil.py` with one test for it. Do not create any other files. Then run `git status --short` "
        "and include its exact output in your one-sentence reply.")


async def verify(name: str, worker) -> bool:
    ok, info = await worker.check_available()
    print(f"[{name}] availability: {ok} ({info})")
    if not ok:
        return False
    # Run inside a git *worktree* created by Windows git, exactly like the orchestrator does.
    root = Path(tempfile.mkdtemp(prefix=f"orch-verify-{name}-")).resolve()
    repo, work = root / "repo", root / "wt"
    repo.mkdir()
    g = ["git", "-c", "user.name=v", "-c", "user.email=v@localhost", "-c", "core.autocrlf=false"]
    subprocess.run(g + ["init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "README.md").write_text("verify\n")
    subprocess.run(g + ["add", "-A"], cwd=repo, check=True)
    subprocess.run(g + ["commit", "-q", "-m", "init"], cwd=repo, check=True)
    subprocess.run(g + ["worktree", "add", "-q", "-b", "task", str(work)], cwd=repo, check=True)
    res = await worker.run(WorkerRequest(task_id="verify", attempt=1, role=WorkerRole.IMPLEMENT, prompt=TASK,
                                         workdir=str(work), timeout_s=600, log_path=str(work.parent / f"{work.name}-impl.log")))
    files = sorted(p.name for p in work.iterdir() if p.is_file() and p.name != ".git")
    print(f"[{name}] implement ok={res.ok} {res.duration_s:.0f}s tokens={res.usage.total} files={files} "
          f"msg={res.final_message[:120]!r} err={res.error and res.error[:200]!r}")
    if not res.ok:
        return False
    test = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=work,
                          capture_output=True, text=True)
    print(f"[{name}] pytest exit={test.returncode}: {test.stdout.strip().splitlines()[-1] if test.stdout.strip() else test.stderr[-200:]}")
    status = subprocess.run(["git", "status", "--short"], cwd=work, capture_output=True, text=True).stdout.split()
    print(f"[{name}] windows git sees: {status}")
    before = {p.name: p.read_bytes() for p in work.iterdir() if p.is_file()}
    rev = await worker.run(WorkerRequest(
        task_id="verify", attempt=1, role=WorkerRole.REVIEW, read_only=True, output_schema=REVIEW_SCHEMA,
        prompt="Review mathutil.py and test_mathutil.py for correctness. Do not modify files. Respond with JSON "
               "matching the schema.", workdir=str(work), timeout_s=600))
    after = {p.name: p.read_bytes() for p in work.iterdir() if p.is_file()}
    report = None
    try:
        report = ReviewReport.model_validate(rev.structured) if rev.structured else None
    except Exception as exc:  # noqa: BLE001
        print(f"[{name}] review schema invalid: {exc}")
    print(f"[{name}] review ok={rev.ok} {rev.duration_s:.0f}s structured={report.model_dump() if report else None} "
          f"unchanged={before == after}")
    return res.ok and test.returncode == 0 and report is not None and before == after


async def main(names: list[str]) -> int:
    from orchestrator.subscription import require_attestation
    cfg = load_config(None)
    workers = build_workers(cfg)  # includes local.toml machine profile
    results = {}
    for n in names or list(workers):
        require_attestation(cfg.zero_spend, n)
        results[n] = await verify(n, workers[n])
    print("RESULT", results)
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
