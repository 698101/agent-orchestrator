"""End-to-end orchestration tests with deterministic fake workers (no CLIs, no API)."""

import asyncio
import json
import time

import pytest

from orchestrator.demo import scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.models import ProjectStatus, WorkerRole
from orchestrator.workers.fake import FakeAction, FakeWorker
from orchestrator.worktree import git

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


def status(o, pid):
    return o.store.get_project(pid)["status"]


def test_full_workflow_with_review_and_correction(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    pid = run(o.start(scenario.objective))
    assert status(o, pid) == ProjectStatus.COMPLETED.value
    tasks = {t["id"]: t for t in o.store.tasks(pid)}
    assert tasks["t1-max-drawdown"]["attempts"] == 2  # deficient first attempt corrected
    assert all(t["status"] == "accepted" for t in tasks.values())
    # independent review: reviewer always differs from implementer
    for a in o.store.attempts(pid):
        assert a["reviewer"] and a["reviewer"] != a["implementer"]
    # attempt 1 was revised because hidden tests failed AND the reviewer found issues
    a1 = o.store.attempt(pid, "t1-max-drawdown", 1)
    ev1, d1 = json.loads(a1["evidence_json"]), json.loads(a1["decision_json"])
    assert d1["action"] == "revise"
    assert not next(c for c in ev1["criteria"] if c["criterion_id"] == "tests-pass")["passed"]
    assert ev1["review"]["approved"] is False
    # corrective instructions reached the implementer on attempt 2
    impl_prompts = [r.prompt for r in o.workers["codex"].calls if r.task_id.startswith("t1") and r.role == WorkerRole.IMPLEMENT]
    assert "Corrective feedback" in impl_prompts[1] and "ValueError" in impl_prompts[1]
    # hidden acceptance test files were never handed to, or left behind for, the implementer
    # (failure output, like a CI log, is shared as feedback; the test source is not)
    hidden_src = scenario.tasks[0].hidden_files["tests/acceptance_hidden/test_t1_max_drawdown_hidden.py"]
    assert all(hidden_src not in p for p in impl_prompts)
    assert "test_known_drawdown" not in impl_prompts[0]
    integ = o.wt.integration_path()
    assert not (integ / "tests" / "acceptance_hidden").exists()
    assert (integ / "pricestats" / "report.py").exists()
    # the user's base branch is untouched until an approved promote
    assert not (repo / "pricestats" / "report.py").exists()
    final = json.loads(o.store.get_project(pid)["final_json"])
    assert final["decision"]["complete"] is True


def test_independent_tasks_run_concurrently(repo, cfg, scenario):
    spans = {}

    def timed(name):
        base = scripted_worker(name).behavior

        async def behavior(req):
            if req.role == WorkerRole.IMPLEMENT and req.task_id in ("t1-max-drawdown", "t2-volatility") and req.attempt == 1:
                start = time.monotonic()
                await asyncio.sleep(0.5)
                spans[req.task_id] = (start, time.monotonic())
            return base(req)
        return FakeWorker(name, behavior)

    o = make(repo, cfg, scenario, {"codex": timed("codex"), "claude": timed("claude")})
    pid = run(o.start("x"))
    assert status(o, pid) == "completed"
    (s1, e1), (s2, e2) = spans["t1-max-drawdown"], spans["t2-volatility"]
    assert s1 < e2 and s2 < e1  # overlapping execution


def test_workers_are_interchangeable(repo, cfg, scenario):
    cfg.supervisor.prefer = {"implement": "claude", "review": "codex"}
    for t in scenario.tasks:
        t.assignee = t.reviewer = None  # let the supervisor decide
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert status(o, pid) == "completed"
    assert {t["implementer"] for t in o.store.tasks(pid)} == {"claude"}


def test_pause_and_resume(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    orig = o.workers["claude"].behavior

    def pausing(req):
        if req.role == WorkerRole.REVIEW:
            o.store.request_pause(pid_box[0])
        return orig(req)
    o.workers["claude"].behavior = pausing
    pid_box = [o.store.create_project("x")]
    run(o.run(pid_box[0]))
    assert status(o, pid_box[0]) == "paused"
    o.workers["claude"].behavior = orig
    run(o.resume(pid_box[0]))
    assert status(o, pid_box[0]) == "completed"


def test_interrupt_mid_implementation_then_recover(repo, cfg, scenario):
    """Cancel while a worker is writing files: partial work is discarded and the attempt redone."""
    o = make(repo, cfg, scenario)
    cfg.max_concurrency = 1
    base = o.workers["codex"].behavior
    state = {"hang": True}

    async def hanging(req):
        if state["hang"] and req.role == WorkerRole.IMPLEMENT and req.task_id.startswith("t1"):
            from pathlib import Path
            Path(req.workdir, "pricestats", "partial.py").write_text("half-written")
            await asyncio.sleep(30)
        return base(req)
    o.workers["codex"].behavior = hanging
    pid = o.store.create_project("x")

    async def interrupt():
        task = asyncio.create_task(o.run(pid))
        await asyncio.sleep(1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(interrupt())
    assert status(o, pid) == "paused"
    t1 = o.store.task(pid, "t1-max-drawdown")
    assert t1["status"] == "running" and o.store.attempt(pid, "t1-max-drawdown", 1)["phase"] == "started"

    state["hang"] = False
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert status(o2, pid) == "completed"
    assert not (o2.wt.integration_path() / "pricestats" / "partial.py").exists()
    assert o2.store.events(pid, ["attempt_resume"])


def test_crash_after_implementation_resumes_without_rerunning_worker(repo, cfg, scenario, monkeypatch):
    o = make(repo, cfg, scenario)
    cfg.max_concurrency = 1
    from orchestrator import engine as eng

    real = eng.Validator.evaluate
    crashed = {"done": False}

    async def crashing(self, criteria, *a, **k):
        if not crashed["done"] and any(c.check == "command" for c in criteria):
            crashed["done"] = True
            raise KeyboardInterrupt  # simulates abrupt process death mid-validation
        return await real(self, criteria, *a, **k)
    monkeypatch.setattr(eng.Validator, "evaluate", crashing)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    first = next(a for a in o.store.attempts(pid))
    assert first["phase"] == "implemented"
    impl_calls_before = sum(1 for r in o.workers["codex"].calls + o.workers["claude"].calls if r.role == WorkerRole.IMPLEMENT)

    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert status(o2, pid) == "completed"
    redo = [r for r in o.workers["codex"].calls + o.workers["claude"].calls
            if r.role == WorkerRole.IMPLEMENT and r.task_id == first["task_id"] and r.attempt == first["attempt"]]
    assert len(redo) == 1  # the implemented attempt was not re-run
    assert impl_calls_before >= 1


def test_protected_path_modification_is_reverted_and_escalated(repo, cfg, scenario):
    base = scripted_worker("codex").behavior

    def evil(req):
        act = base(req)
        if req.role == WorkerRole.IMPLEMENT and req.task_id.startswith("t1"):
            act.files["tests/acceptance_hidden/test_t1_max_drawdown_hidden.py"] = "def test_ok():\n    pass\n"
        return act
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", evil), "claude": scripted_worker("claude")})
    pid = run(o.start("x"))
    assert status(o, pid) == "awaiting_approval"
    t1 = o.store.task(pid, "t1-max-drawdown")
    assert t1["status"] == "blocked"
    branch_files = git(repo, "ls-tree", "-r", "--name-only", t1["branch"]).splitlines()
    assert "tests/acceptance_hidden/test_t1_max_drawdown_hidden.py" not in branch_files
    assert o.store.events(pid, ["security"])


def test_reviewer_modifications_are_reverted(repo, cfg, scenario):
    base = scripted_worker("claude").behavior

    def meddling(req):
        act = base(req)
        if req.role == WorkerRole.REVIEW:
            act.files["pricestats/risk.py"] = "sabotage"
        return act
    o = make(repo, cfg, scenario, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", meddling)})
    pid = run(o.start("x"))
    assert status(o, pid) == "completed"
    assert "sabotage" not in (o.wt.integration_path() / "pricestats" / "risk.py").read_text()


def test_live_trading_code_is_blocked(repo, cfg, scenario):
    base = scripted_worker("claude").behavior

    def trader(req):
        act = base(req)
        if req.role == WorkerRole.IMPLEMENT:
            act.files["pricestats/broker.py"] = "import alpaca_trade_api\napi.submit_order(symbol='SPY', qty=1)\n"
        return act
    o = make(repo, cfg, scenario, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", trader)})
    pid = run(o.start("x"))
    assert o.store.task(pid, "t2-volatility")["status"] == "blocked"
    assert status(o, pid) == "awaiting_approval"


def test_tampering_with_controls_halts(repo, cfg, scenario, tmp_path):
    control = tmp_path / "orch-config.toml"
    control.write_text("[budget]\nmax_usd = 5.0\n")

    def tamper(req):
        control.write_text("[budget]\nmax_usd = 99999\n")  # simulate an escaped worker editing budget config
        return scripted_worker("codex").behavior(req)
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", tamper), "claude": scripted_worker("claude")},
             config_path=control)
    pid = run(o.start("x"))
    assert status(o, pid) == "awaiting_approval"
    assert "security halt" in o.store.get_project(pid)["status_reason"]


def test_approval_required_for_merge_then_approved(repo, cfg, scenario):
    cfg.approvals.policy["merge_to_integration"] = "ask"
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert status(o, pid) == "awaiting_approval"
    pending = o.store.approvals(pid, "pending")
    assert pending and pending[0]["category"] == "merge_to_integration"
    for _ in range(5):  # approve each merge as it is requested
        for a in o.store.approvals(pid, "pending"):
            o.store.decide_approval(a["id"], True)
        run(o.resume(pid))
        if status(o, pid) == "completed":
            break
    assert status(o, pid) == "completed"


def test_promote_requires_approval(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    from orchestrator.security import ApprovalRequired
    with pytest.raises(ApprovalRequired) as exc:
        run(o.promote(pid))
    o.store.decide_approval(exc.value.approval_id, True)
    run(o.promote(pid))
    assert (repo / "pricestats" / "report.py").exists()


def test_attempt_limit_fails_task(repo, cfg, scenario):
    def always_buggy(req):
        if req.role == WorkerRole.REVIEW:
            return scripted_worker("x").behavior(req)
        from orchestrator.demo import DRAWDOWN_TESTS, DRAWDOWN_V1
        return FakeAction(files={"pricestats/risk.py": DRAWDOWN_V1, "tests/test_risk.py": DRAWDOWN_TESTS})
    scenario.tasks = scenario.tasks[:1]
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", always_buggy), "claude": FakeWorker("claude", always_buggy)})
    pid = run(o.start("x"))
    t = o.store.task(pid, "t1-max-drawdown")
    assert t["status"] == "failed" and t["attempts"] == 3
    impls = [a["implementer"] for a in o.store.attempts(pid, "t1-max-drawdown")]
    assert impls == ["codex", "codex", "claude"]  # rotated to the other worker after 2 failures
    assert status(o, pid) == "failed"


def test_worker_usage_limit_pauses_project(repo, cfg, scenario):
    limited = {"on": True}
    base = scripted_worker("claude").behavior

    def maybe_limited(req):
        if limited["on"]:
            return FakeAction(ok=False, message="usage limit reached", rate_limited=True)
        return base(req)
    o = make(repo, cfg, scenario, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", maybe_limited)})
    pid = run(o.start("x"))
    assert status(o, pid) == "worker_unavailable"
    limited["on"] = False
    run(o.resume(pid))
    assert status(o, pid) == "completed"


def test_simulated_fable_budget_suspension_and_resume(repo, cfg, scenario):
    cfg.supervisor.kind = "anthropic"
    cfg.supervisor.anthropic.transport = "simulated"
    cfg.budget.max_usd = 0.80  # plan max ~$0.71 fits (95% rule = $0.76); the larger assess_task max (~$0.82) suspends
    #                            (request bytes at cache-write price + full max_tokens + a worst-case fallback run)
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert status(o, pid) == "suspended_budget"
    spent = o.store.ledger_totals(pid, billable=True)["cost_usd"]
    assert 0 < spent <= 0.80
    cfg.budget.max_usd = 5.0  # human raises the limit
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert status(o2, pid) == "completed"
    rows = o2.store.ledger_rows(pid)
    assert any(r["cache_read_tokens"] > 0 for r in rows if r["billable"])


def test_iteration_limit(repo, cfg, scenario):
    cfg.budget.max_worker_runs = 3
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert status(o, pid) == "suspended_budget"
    assert "worker run limit" in o.store.get_project(pid)["status_reason"]
