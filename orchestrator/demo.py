"""End-to-end demonstration on the sample `pricestats` project.

offline (default): deterministic scripted workers named "codex" and "claude"
  that behave like real agents, including a deliberately deficient first
  implementation, so the review -> correction -> acceptance loop is always shown.
live (--live): the real Codex CLI and Claude Code CLI do the work on your
  subscriptions. The supervisor is always mock or simulated (no API spend).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import OrchestratorConfig
from .engine import Orchestrator
from .factory import build_workers, load_scenario
from .models import ProjectStatus, WorkerRequest, WorkerRole
from .workers.fake import FakeAction, FakeWorker

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

# ---------------------------------------------------------------- scripted code

DRAWDOWN_V1 = '''from typing import Iterable


def max_drawdown(prices: Iterable[float]) -> float:
    peak = None
    worst = 0.0
    for p in prices:
        peak = p if peak is None or p > peak else peak
        worst = min(worst, p / peak - 1.0)
    return worst
'''

DRAWDOWN_V2 = '''from __future__ import annotations

from typing import Iterable


def max_drawdown(prices: Iterable[float]) -> float:
    """Maximum peak-to-trough decline as a positive fraction (0.0 if none)."""
    peak: float | None = None
    worst = 0.0
    for raw in prices:
        p = float(raw)
        if p <= 0:
            raise ValueError("prices must be positive")
        if peak is None or p > peak:
            peak = p
        worst = max(worst, 1.0 - p / peak)
    return worst
'''

DRAWDOWN_TESTS = '''import pytest

from pricestats.risk import max_drawdown


def test_basic():
    assert max_drawdown([100, 120, 60]) == pytest.approx(0.5)


def test_empty():
    assert max_drawdown([]) == 0.0
'''

DRAWDOWN_TESTS_V2 = DRAWDOWN_TESTS + '''

def test_rejects_non_positive():
    with pytest.raises(ValueError):
        max_drawdown([1, 0])
'''

VOL = '''from __future__ import annotations

import math
import statistics
from typing import Sequence


def annualized_volatility(returns: Sequence[float], periods_per_year: int = 252) -> float:
    """Sample standard deviation of returns scaled by sqrt(periods_per_year)."""
    r = [float(x) for x in returns]
    if len(r) < 2:
        raise ValueError("need at least 2 returns")
    if periods_per_year <= 0:
        raise ValueError("periods_per_year must be positive")
    return statistics.stdev(r) * math.sqrt(periods_per_year)
'''

VOL_TESTS = '''import math
import statistics

import pytest

from pricestats.volatility import annualized_volatility


def test_scaling():
    r = [0.01, -0.01, 0.02]
    assert annualized_volatility(r) == pytest.approx(statistics.stdev(r) * math.sqrt(252))


def test_too_short():
    with pytest.raises(ValueError):
        annualized_volatility([0.1])
'''

REPORT = '''from __future__ import annotations

from typing import Iterable

from .returns import simple_returns
from .risk import max_drawdown
from .volatility import annualized_volatility


def risk_report(prices: Iterable[float], periods_per_year: int = 252) -> dict:
    p = [float(x) for x in prices]
    if len(p) < 3:
        raise ValueError("need at least 3 prices")
    return {
        "total_return": p[-1] / p[0] - 1.0,
        "max_drawdown": max_drawdown(p),
        "annualized_volatility": annualized_volatility(simple_returns(p), periods_per_year),
    }
'''

INIT = '''"""pricestats: tiny research-only price statistics library (sample project for the orchestrator demo)."""

from .report import risk_report
from .returns import simple_returns

__all__ = ["risk_report", "simple_returns"]
'''

REPORT_TESTS = '''import pytest

from pricestats import risk_report


def test_keys():
    assert set(risk_report([1, 2, 3])) == {"total_return", "max_drawdown", "annualized_volatility"}


def test_short():
    with pytest.raises(ValueError):
        risk_report([1, 2])
'''


def scripted_implementer(req: WorkerRequest) -> FakeAction:
    if req.task_id.startswith("t1"):
        if req.attempt == 1:
            return FakeAction(files={"pricestats/risk.py": DRAWDOWN_V1, "tests/test_risk.py": DRAWDOWN_TESTS},
                              message="Implemented max_drawdown with a running peak. Tests pass.")
        return FakeAction(files={"pricestats/risk.py": DRAWDOWN_V2, "tests/test_risk.py": DRAWDOWN_TESTS_V2},
                          message="Fixed sign convention (positive fraction) and added ValueError for "
                                  "non-positive prices, per review feedback.")
    if req.task_id.startswith("t2"):
        return FakeAction(files={"pricestats/volatility.py": VOL, "tests/test_volatility.py": VOL_TESTS},
                          message="Implemented annualized_volatility with statistics.stdev.")
    if req.task_id.startswith("t3"):
        return FakeAction(files={"pricestats/report.py": REPORT, "pricestats/__init__.py": INIT,
                                 "tests/test_report.py": REPORT_TESTS}, message="Added risk_report.")
    return FakeAction(message="nothing to do")


def scripted_reviewer(req: WorkerRequest) -> FakeAction:
    """Inspects the actual files in the worktree (read-only) and reports issues."""
    root = Path(req.workdir)
    issues = []
    risk = root / "pricestats" / "risk.py"
    if req.task_id.startswith("t1") and risk.exists():
        src = risk.read_text(encoding="utf-8")
        if "ValueError" not in src:
            issues.append({"severity": "high", "file": "pricestats/risk.py",
                           "description": "Non-positive prices are not rejected; spec requires ValueError.",
                           "suggestion": "Validate each price and raise ValueError when price <= 0."})
        if "min(worst" in src:
            issues.append({"severity": "high", "file": "pricestats/risk.py",
                           "description": "Drawdown is returned as a negative number; spec requires a positive fraction.",
                           "suggestion": "Track worst = max(worst, 1 - p/peak)."})
    approved = not issues
    return FakeAction(message="review complete",
                      structured={"approved": approved,
                                  "summary": "No blocking issues found." if approved else f"{len(issues)} blocking issue(s).",
                                  "issues": issues})


def scripted_worker(name: str) -> FakeWorker:
    def behavior(req: WorkerRequest) -> FakeAction:
        return scripted_reviewer(req) if req.role == WorkerRole.REVIEW else scripted_implementer(req)
    return FakeWorker(name, behavior)


# ---------------------------------------------------------------- setup + run


def prepare_sample_repo(workdir: Path | None = None) -> Path:
    root = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="orch-demo-"))
    repo = root / "pricestats"
    if repo.exists():
        def _force(func, path, _exc):  # git object files are read-only on Windows
            os.chmod(path, 0o700)
            func(path)
        shutil.rmtree(repo, onexc=_force)
    shutil.copytree(EXAMPLES / "sample_project", repo,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 ["-c", "user.name=demo", "-c", "user.email=demo@localhost", "commit", "-q", "-m", "initial sample project"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def demo_config_toml(live: bool) -> str:
    """Same settings as demo_config(), as a file so `orch resume --repo <demo repo>` reuses them."""
    text = '''max_concurrency = 2

[supervisor]
kind = "anthropic"

[supervisor.anthropic]
enabled = false
transport = "simulated"

[security]
protected_globs = [".orch/**", ".orch", "orchestrator.toml", ".git/**", ".github/workflows/**", "tests/acceptance_hidden/**"]
'''
    if not live:
        text += "\n[workers.claude]\nenabled = false\n\n[workers.codex]\nenabled = false\n"
    return text


def demo_config(live: bool, supervisor_kind: str = "anthropic") -> OrchestratorConfig:
    cfg = OrchestratorConfig()
    # Simulated Fable adapter: exercises request building, caching, cost estimation and
    # budget enforcement with mocked responses. Zero network calls.
    cfg.supervisor.kind = supervisor_kind  # type: ignore[assignment]
    cfg.supervisor.anthropic.transport = "simulated"
    cfg.security.protected_globs.append("tests/acceptance_hidden/**")
    cfg.max_concurrency = 2
    if not live:
        cfg.workers.claude.enabled = False
        cfg.workers.codex.enabled = False
    return cfg


async def run_demo(live: bool = False, workdir: str | None = None, echo=print) -> dict:
    repo = prepare_sample_repo(Path(workdir) if workdir else None)
    cfg = demo_config(live)
    scenario = load_scenario(EXAMPLES / "scenario_pricestats.json")
    workers = {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    cpath = repo / ".orch" / "config.toml"
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(demo_config_toml(live), encoding="utf-8")
    from .config import load_config
    file_cfg = load_config(cpath, profile=None)
    assert file_cfg.model_dump() == cfg.model_dump(), "demo TOML and demo_config() diverged"
    cfg = load_config(cpath)  # adds the machine profile (local.toml): Codex via WSL, sandbox location
    if live:
        workers = build_workers(cfg)
    else:
        cfg.workers.claude.enabled = cfg.workers.codex.enabled = False
    orch = Orchestrator(repo, cfg, workers, scenario=scenario, echo=echo, config_path=cpath)
    echo(f"demo repo: {repo}")
    pid = await orch.start(scenario.objective)
    row = orch.store.get_project(pid)
    final = json.loads(row["final_json"]) if row["final_json"] else {}
    report = {
        "project": pid,
        "status": row["status"],
        "reason": row["status_reason"],
        "repo": str(repo),
        "tasks": [{"id": t["id"], "status": t["status"], "attempts": t["attempts"],
                   "implementer": t["implementer"], "reviewer": t["reviewer"]} for t in orch.store.tasks(pid)],
        "budget": final.get("budget"),
    }
    echo(json.dumps(report, indent=2))
    if row["status"] != ProjectStatus.COMPLETED.value:
        echo("demo did not complete; inspect with: py -m orchestrator status --repo " + str(repo))
    orch.store.close()
    return report
