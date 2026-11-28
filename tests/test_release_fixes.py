"""Release-candidate regression tests: review checkpointing (S5), bounded output (S6), budget protection."""

import asyncio
import json
import os
import sys

import pytest

from orchestrator.demo import scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.models import WorkerRole
from orchestrator.state import StateStore
from orchestrator.workers.base import run_process
from orchestrator.workers.fake import FakeAction, FakeWorker

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


def one_task(scenario):
    scenario.tasks = scenario.tasks[1:2]  # t2: claude implements, codex reviews; passes first time
    scenario.project_hidden_files = {}
    return scenario


def review_calls(o, tid="t2-volatility"):
    return [r for w in o.workers.values() for r in w.calls if r.role == WorkerRole.REVIEW and r.task_id == tid]


# ------------------------------------------------ S5: review checkpointing


def test_crash_after_review_completed_does_not_repeat_review(repo, cfg, scenario, monkeypatch):
    """Crash in the post-review checks (after the review is persisted) -> resume reuses the review."""
    one_task(scenario)
    o = make(repo, cfg, scenario)
    real = o.integrity.verify
    calls = {"n": 0}

    def verify_then_crash():
        calls["n"] += 1
        if calls["n"] == 2:  # 1st = implementer post-check, 2nd = reviewer post-check
            raise KeyboardInterrupt
        return real()
    monkeypatch.setattr(o.integrity, "verify", verify_then_crash)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    assert len(review_calls(o)) == 1 and o.store.attempts(pid)[0]["phase"] == "validated"
    assert o.store.review_checkpoint(pid, "t2-volatility", 1) is not None
    workers = {"codex": o.workers["codex"], "claude": o.workers["claude"]}
    o2 = make(repo, cfg, scenario, workers)
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed"
    assert len(review_calls(o2)) == 1, "review was repeated after a crash"
    assert o2.store.events(pid, ["review_resume"])
    assert o2.store.count_ledger(pid, "worker:codex:review") == 1  # usage counted exactly once


def test_crash_before_review_checkpoint_reruns_review_without_double_counting(repo, cfg, scenario, monkeypatch):
    """Crash between the reviewer returning and the checkpoint commit -> the review is re-run (nothing was
    persisted), and the transaction guarantees its usage was not recorded twice."""
    one_task(scenario)
    o = make(repo, cfg, scenario)
    real = StateStore.save_review_checkpoint
    state = {"armed": True}

    def boom(self, *a, **k):
        if state["armed"] and a[-1] is not None:
            state["armed"] = False
            raise KeyboardInterrupt
        return real(self, *a, **k)
    monkeypatch.setattr(StateStore, "save_review_checkpoint", boom)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    assert o.store.count_ledger(pid, "worker:codex:review") == 0  # rolled back with the checkpoint
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed"
    assert len(review_calls(o2)) == 2 and o2.store.count_ledger(pid, "worker:codex:review") == 1


def test_crash_after_reviewed_phase_does_not_repeat_review(repo, cfg, scenario, monkeypatch):
    one_task(scenario)
    o = make(repo, cfg, scenario)
    from orchestrator.supervisor import MockSupervisor
    real = MockSupervisor.assess_task
    state = {"armed": True}

    async def crash_at_decision(self, ev):
        if state["armed"]:
            state["armed"] = False
            raise KeyboardInterrupt
        return await real(self, ev)
    monkeypatch.setattr(MockSupervisor, "assess_task", crash_at_decision)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    assert o.store.attempts(pid)[0]["phase"] == "reviewed"
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed" and len(review_calls(o2)) == 1


def test_stale_review_checkpoint_is_invalidated_when_config_changes(repo, cfg, scenario, monkeypatch):
    one_task(scenario)
    o = make(repo, cfg, scenario)
    real = o.integrity.verify
    calls = {"n": 0}

    def verify_then_crash():
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return real()
    monkeypatch.setattr(o.integrity, "verify", verify_then_crash)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    monkeypatch.setattr(o2, "_review_config_hash", lambda reviewer, prompt: "different-config")
    run(o2.resume(pid))
    assert o2.store.events(pid, ["review_invalidated"])
    assert len(review_calls(o2)) == 2  # stale review discarded, reviewed again under the new configuration


def test_stale_review_for_a_different_commit_is_invalidated(repo, cfg, scenario, monkeypatch):
    """A REVIEWED attempt whose review was bound to another commit is reviewed again."""
    one_task(scenario)
    o = make(repo, cfg, scenario)
    from orchestrator.supervisor import MockSupervisor
    real = MockSupervisor.assess_task
    state = {"armed": True}

    async def crash(self, ev):
        if state["armed"]:
            state["armed"] = False
            raise KeyboardInterrupt
        return await real(self, ev)
    monkeypatch.setattr(MockSupervisor, "assess_task", crash)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    a = o.store.attempts(pid)[0]
    ev = json.loads(a["evidence_json"])
    ev["review"]["reviewed_sha"] = "0" * 40  # the review no longer matches the implementation commit
    from orchestrator.models import TaskEvidence
    o.store.update_attempt(pid, a["task_id"], a["attempt"], evidence=TaskEvidence.model_validate(ev))
    cp = o.store.review_checkpoint(pid, a["task_id"], a["attempt"])
    cp["binding"]["reviewed_sha"] = "0" * 40  # ...and neither does its checkpoint
    o.store.save_review_checkpoint(pid, a["task_id"], a["attempt"], cp)
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert o2.store.events(pid, ["review_invalidated"]) and len(review_calls(o2)) == 2
    assert o2.store.get_project(pid)["status"] == "completed"


# ------------------------------------------------ S6: bounded output


def test_stdout_flood_is_terminated_with_bounded_memory():
    code = "import sys\nsys.stdout.write('START\\n')\nwhile True: sys.stdout.write('x' * 65536)\n"
    r = run(run_process([sys.executable, "-c", code], cwd=".", env=dict(os.environ), stdout_limit=200_000,
                        timeout_s=60))
    assert r.output_limit_exceeded and r.stdout_truncated
    assert len(r.stdout.encode()) < 200_000 + 200 and r.stdout.startswith("START")  # head kept
    assert "TRUNCATED" in r.stdout


def test_stderr_limit_is_separate_and_tail_is_preserved():
    code = ("import sys\nfor i in range(6000): sys.stderr.write(f'noise {i}\\n')\n"
            "sys.stderr.write('FINAL ERROR: something specific\\n'); sys.exit(3)\n")
    r = run(run_process([sys.executable, "-c", code], cwd=".", env=dict(os.environ), stderr_limit=20_000,
                        stdout_limit=1000))
    assert r.returncode == 3 and r.stderr_truncated and not r.output_limit_exceeded
    assert len(r.stderr) < 21_000 and "FINAL ERROR: something specific" in r.stderr  # essential failure info kept


def test_malformed_binary_output_is_handled():
    code = "import sys, os\nos.write(1, bytes(range(256)) * 100)\nos.write(2, b'\\xff\\xfe\\x00bad')\n"
    r = run(run_process([sys.executable, "-c", code], cwd=".", env=dict(os.environ)))
    assert r.returncode == 0 and isinstance(r.stdout, str) and "�" in r.stdout


def test_diagnostic_log_is_bounded(tmp_path):
    log = tmp_path / "run.log"
    code = "import sys\nwhile True: sys.stdout.write('y' * 65536)\n"
    run(run_process([sys.executable, "-c", code], cwd=".", env=dict(os.environ), stdout_limit=100_000,
                    log_path=str(log)))
    assert log.stat().st_size < 150_000


def test_worker_adapter_handles_huge_output(tmp_path, monkeypatch):
    """Claude adapter: a giant/garbled JSON result must not exhaust memory or crash the orchestrator."""
    from orchestrator.config import ClaudeWorkerConfig, SecurityConfig
    from orchestrator.models import WorkerRequest
    from orchestrator.workers import claude_code
    from orchestrator.workers.base import ProcResult

    async def fake(argv, **kw):
        assert kw["stdout_limit"] == SecurityConfig().worker_stdout_bytes  # limits are passed through
        return ProcResult(0, '{"result": "' + "z" * 1000, "", 1.0, False, stdout_truncated=True)
    monkeypatch.setattr(claude_code, "run_process", fake)
    monkeypatch.setattr(claude_code.shutil, "which", lambda x: "claude")
    res = run(claude_code.ClaudeCodeWorker(ClaudeWorkerConfig(), SecurityConfig()).run(
        WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p", workdir=str(tmp_path))))
    assert not res.ok and res.error  # failed cleanly, did not raise


# ------------------------------------------------ budget: routine work costs no supervisor calls


def _simulated_fable(cfg, max_usd=25.0):
    cfg.supervisor.kind = "anthropic"
    cfg.supervisor.anthropic.transport = "simulated"
    cfg.budget.max_usd = max_usd
    return cfg


def test_routine_corrections_make_no_supervisor_calls(repo, cfg, scenario):
    _simulated_fable(cfg)
    cfg.supervisor.routine_local_decisions = True
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert o.store.get_project(pid)["status"] == "completed"
    sources = [r["source"] for r in o.store.ledger_rows(pid) if r["billable"]]
    # 1 plan + 3 acceptances + 1 project assessment; t1's deficient first attempt was revised locally
    assert sources.count("supervisor:assess_task") == 3, sources
    assert sources == ["supervisor:plan", *(["supervisor:assess_task"] * 3), "supervisor:assess_project"] or \
        sorted(sources) == sorted(["supervisor:plan", "supervisor:assess_task", "supervisor:assess_task",
                                   "supervisor:assess_task", "supervisor:assess_project"])
    assert any("routine revise" in e["message"] for e in o.store.events(pid, ["decision"]))


def test_simulated_25_dollar_budget_is_enforced(repo, cfg, scenario):
    """With the real $25 limit the demo fits comfortably; a request that would cross the limit is refused
    BEFORE it is sent (estimated at the full max_tokens ceiling)."""
    _simulated_fable(cfg, 25.0)
    cfg.supervisor.routine_local_decisions = True
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    spent = o.store.ledger_totals(pid, billable=True)["cost_usd"]
    assert o.store.get_project(pid)["status"] == "completed" and 0 < spent < 1.0
    from orchestrator.budget import BudgetExceeded, BudgetManager
    from orchestrator.models import TokenUsage
    b = BudgetManager(cfg.budget, o.store, pid)
    b.record("supervisor:simulated-heavy", "claude-fable-5-2", TokenUsage(output_tokens=580_000), billable=True,
             simulated=True)  # ~$23.2 more
    est = b.estimate("claude-fable-5-2", "x" * 4000, max_output_tokens=16_000)
    with pytest.raises(BudgetExceeded):
        b.check_before(est)  # would cross 95% of $25
    assert b.spent()["cost_usd"] < 25.0
