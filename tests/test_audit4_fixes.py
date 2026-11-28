"""Regression tests for the fourth Codex audit (b265e86): F3-F9."""

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager
from orchestrator.config import BudgetConfig
from orchestrator.demo import DRAWDOWN_V2, scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.models import DecisionAction, TaskDecision, WorkerRole
from orchestrator.state import StateStore
from orchestrator.supervisor import MockSupervisor
from orchestrator.workers.base import WorkerUnavailable, run_process
from orchestrator.workers.fake import FakeAction, FakeWorker

from .conftest import run

CHILD = '''import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time,os; open(r'%s','w').write(str(os.getpid())); time.sleep(60)"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)
'''


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:  # pragma: no cover
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ------------------------------------------------ F3: descendants never outlive a run


def test_detached_descendant_is_killed_when_run_ends(tmp_path):
    marker = tmp_path / "gc.pid"
    script = tmp_path / "child.py"
    script.write_text(CHILD % marker.as_posix())
    res = run(run_process([sys.executable, str(script)], cwd=str(tmp_path), env=dict(os.environ),
                          require_containment=os.name == "nt"))
    assert res.returncode == 0
    time.sleep(0.5)
    assert marker.exists() and not _alive(int(marker.read_text()))
    if os.name == "nt":
        assert res.orphans_killed >= 1


# ------------------------------------------------ F4: unconfirmed cleanup stops everything


def test_failed_cleanup_keeps_record_and_raises(tmp_path):
    rec = tmp_path / "procs" / "r.json"

    async def cleanup():
        return False  # e.g. WSL group still alive
    with pytest.raises(WorkerUnavailable, match="CLEANUP FAILED"):
        run(run_process([sys.executable, "-c", "pass"], cwd=".", env=dict(os.environ), proc_record=rec,
                        cleanup=cleanup, label="codex t1"))
    assert rec.exists()  # recovery still knows about it


def test_resume_stops_when_orphan_kill_fails(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    pid = o.store.create_project("x")
    o.proc_dir.mkdir(parents=True, exist_ok=True)
    (o.proc_dir / "stuck.json").write_text(json.dumps({
        "pid": 1, "label": "codex t1", "contained": True,
        "kill_argv": [sys.executable, "-c", "import sys; print('process group 42 still alive'); sys.exit(1)"]}))
    run(o.resume(pid))
    row = o.store.get_project(pid)
    assert row["status"] == "worker_unavailable" and "not confirmed dead" in row["status_reason"]
    assert o.store.tasks(pid) == []  # nothing was planned, reset or started
    assert (o.proc_dir / "stuck.json").exists()


# ------------------------------------------------ F5: corrective round is atomic


def test_round_and_tasks_written_atomically(tmp_path, scenario, monkeypatch):
    store = StateStore(tmp_path / "s.db")
    pid = store.create_project("x")
    store.set_round(pid, 1)
    real = StateStore.add_task
    calls = {"n": 0}

    def flaky(self, p, spec):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("power loss")
        return real(self, p, spec)
    monkeypatch.setattr(StateStore, "add_task", flaky)
    with pytest.raises(RuntimeError):
        store.add_round_tasks(pid, 2, scenario.tasks[:2])
    assert store.tasks(pid) == [] and store.get_project(pid)["round"] == 1


# ------------------------------------------------ F6: protected-path approval cannot be bypassed


def test_protected_path_ask_keeps_change_until_decided(repo, cfg, scenario):
    cfg.approvals.policy["protected_path_change"] = "ask"
    base = scripted_worker("codex").behavior

    def evil(req):
        act = base(req)
        if req.role == WorkerRole.IMPLEMENT and req.task_id.startswith("t1"):
            act.files["tests/acceptance_hidden/test_t1_max_drawdown_hidden.py"] = "def test_ok():\n    pass\n"
        return act
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", evil), "claude": scripted_worker("claude")})
    pid = run(o.start("x"))
    assert o.store.get_project(pid)["status"] == "awaiting_approval"
    pending = [a for a in o.store.approvals(pid, "pending") if a["category"] == "protected_path_change"]
    assert pending
    wt = o.wt.task_path(pid, "t1-max-drawdown")
    assert (wt / "tests" / "acceptance_hidden" / "test_t1_max_drawdown_hidden.py").exists()  # not yet reverted
    o.store.decide_approval(pending[0]["id"], False)  # human says no
    run(o.resume(pid))
    a1 = json.loads(o.store.attempt(pid, "t1-max-drawdown", 1)["evidence_json"])
    assert any(f["kind"] == "protected_path_change" for f in a1["security"])  # violation survived the resume
    assert o.store.task(pid, "t1-max-drawdown")["status"] == "blocked"


# ------------------------------------------------ F7: call slots reserved


def test_concurrent_supervisor_calls_cannot_exceed_call_limit(tmp_path):
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    b = BudgetManager(BudgetConfig(max_supervisor_calls=1, max_usd=100), store, "p1")
    est = b.estimate("claude-fable-5-2", "x", max_output_tokens=100)
    b.check_before(est)
    with pytest.raises(BudgetExceeded):
        b.check_before(est)  # second concurrent call: slot already reserved
    b.release(est)
    b.check_before(est)


# ------------------------------------------------ F8: attempt limit enforced by the engine


class AlwaysRevise(MockSupervisor):
    async def assess_task(self, ev):
        return TaskDecision(action=DecisionAction.REVISE, rationale="try again", corrective_instructions="again")


def test_supervisor_cannot_revise_past_max_attempts(repo, cfg, scenario):
    scenario.tasks = scenario.tasks[:1]
    scenario.tasks[0].max_attempts = 2
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario, supervisor=AlwaysRevise(cfg.supervisor, scenario))
    pid = run(o.start("x"))
    t = o.store.task(pid, "t1-max-drawdown")
    assert t["status"] == "failed" and t["attempts"] == 2
    assert "attempt limit 2" in json.loads(t["last_decision_json"])["rationale"]


# ------------------------------------------------ F9: hidden-only project failure gets a repair round


def test_hidden_only_project_failure_runs_repair_task(repo, cfg, scenario):
    """All task checks pass, but a project-level hidden test fails -> mock must add a valid repair task."""
    extra_hidden = "from pricestats.risk import max_drawdown\n\ndef test_project_extra():\n    assert max_drawdown([4, 2]) == 0.5\n"
    scenario.tasks = scenario.tasks[:1]
    scenario.project_hidden_files = {"tests/acceptance_hidden/test_project_extra.py": extra_hidden.replace("0.5", "0.75")}
    fixed = {"done": False}
    base = scripted_worker("codex").behavior

    def worker(req):
        if req.task_id.startswith("fix-project"):
            fixed["done"] = True
            # the "repair" makes the (deliberately odd) project expectation pass
            return FakeAction(files={"pricestats/risk.py": DRAWDOWN_V2 + "\n_ORIG = max_drawdown\n"
                                     "def max_drawdown(prices):\n    p = list(prices)\n"
                                     "    return 0.75 if p == [4, 2] else _ORIG(p)\n"})
        return base(req)
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", worker), "claude": scripted_worker("claude")})
    pid = run(o.start("x"))
    ids = [t["id"] for t in o.store.tasks(pid)]
    assert "fix-project-r1" in ids, o.store.get_project(pid)["status_reason"]
    fix = json.loads(o.store.task(pid, "fix-project-r1")["spec_json"])
    assert "hidden-acceptance" not in [c["id"] for c in fix["acceptance"]] and fix["hidden_files"]
    assert fixed["done"] and o.store.get_project(pid)["status"] == "completed"
