"""Regression tests for findings from the independent Codex audit (commit 5b2e9f0)."""

import json

import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager, IterationLimitReached
from orchestrator.config import BudgetConfig, WslConfig
from orchestrator.demo import scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.lease import RepoLease
from orchestrator.models import DecisionAction, TaskDecision, WorkerRole
from orchestrator.state import StateStore
from orchestrator.supervisor import MockSupervisor
from orchestrator.workers.fake import FakeAction, FakeWorker
from orchestrator.workers.wsl import WslPathError, WslRuntime

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


def impl_calls(o, tid=None):
    return [r for w in o.workers.values() for r in w.calls
            if r.role == WorkerRole.IMPLEMENT and (tid is None or r.task_id == tid)]


def test_merge_approval_pause_does_not_repeat_work(repo, cfg, scenario):
    """Finding: DECIDED persisted before merge approval -> resume re-implemented the task."""
    cfg.approvals.policy["merge_to_integration"] = "ask"
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    for _ in range(6):
        if o.store.get_project(pid)["status"] == "completed":
            break
        for a in o.store.approvals(pid, "pending"):
            o.store.decide_approval(a["id"], True)
        run(o.resume(pid))
    assert o.store.get_project(pid)["status"] == "completed"
    assert len(impl_calls(o, "t1-max-drawdown")) == 2  # attempt 1 (deficient) + attempt 2, no repeats
    assert len(impl_calls(o, "t2-volatility")) == 1
    assert len(impl_calls(o, "t3-risk-report")) == 1
    assert o.store.events(pid, ["decision_resume"])


def test_crash_between_decision_and_merge_resumes_idempotently(repo, cfg, scenario, monkeypatch):
    o = make(repo, cfg, scenario)
    cfg.max_concurrency = 1
    from orchestrator import worktree as wtmod
    orig = wtmod.WorktreeManager.merge_into_integration
    state = {"crashed": False}

    def merge_then_crash(self, ref, message):
        sha = orig(self, ref, message)
        if not state["crashed"]:
            state["crashed"] = True
            raise KeyboardInterrupt  # dies after merging, before the task is marked accepted
        return sha
    monkeypatch.setattr(wtmod.WorktreeManager, "merge_into_integration", merge_then_crash)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed"
    assert any("already merged" in e["message"] for e in o2.store.events(pid, ["merged"]))
    per_task = {}
    for r in impl_calls(o2):
        per_task[r.task_id] = per_task.get(r.task_id, 0) + 1
    assert per_task == {"t1-max-drawdown": 2, "t2-volatility": 1, "t3-risk-report": 1}


def test_invalid_task_ids_rejected(repo, cfg, scenario):
    """Finding: lossy id->path mapping collided ('a/b' vs 'a-b') and absolute ids escaped the logs dir."""
    scenario.tasks[0].id = "/tmp/escape"
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    row = o.store.get_project(pid)
    assert row["status"] == "failed" and "invalid task id" in row["status_reason"]
    assert o.store.tasks(pid) == [] and o.store.get_plan(pid) is None


def test_plan_and_tasks_saved_atomically(tmp_path, scenario, monkeypatch):
    store = StateStore(tmp_path / "s.db")
    pid = store.create_project("x")
    calls = {"n": 0}
    real = StateStore.add_task

    def flaky(self, p, spec):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("power loss")
        return real(self, p, spec)
    monkeypatch.setattr(StateStore, "add_task", flaky)
    with pytest.raises(RuntimeError):
        store.save_plan_with_tasks(pid, scenario)
    assert store.get_plan(pid) is None and store.tasks(pid) == []


class AcceptEverything(MockSupervisor):
    async def assess_task(self, ev):
        return TaskDecision(action=DecisionAction.ACCEPT, rationale="looks great to me")


def test_supervisor_cannot_accept_failing_evidence(repo, cfg, scenario):
    """Finding: an ACCEPT was obeyed even when validation failed."""
    scenario.tasks = scenario.tasks[:1]
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario, supervisor=AcceptEverything(cfg.supervisor, scenario))
    pid = run(o.start("x"))
    a1 = json.loads(o.store.attempt(pid, "t1-max-drawdown", 1)["decision_json"])
    assert a1["action"] == "revise" and "orchestrator invariant" in a1["rationale"]
    assert o.store.get_project(pid)["status"] == "completed"  # attempt 2 genuinely passes


def test_reviewer_commit_is_undone_and_validated_commit_merged(repo, cfg, scenario):
    """Finding: a reviewer that *commits* left a clean status; merge used the mutable branch tip."""
    base = scripted_worker("claude").behavior

    def committing_reviewer(req):
        act = base(req)
        if req.role == WorkerRole.REVIEW and req.task_id.startswith("t1"):
            import subprocess
            from pathlib import Path
            Path(req.workdir, "pricestats", "risk.py").write_text("SABOTAGE = True\n")
            subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "evil"],
                           cwd=req.workdir, check=True)
        return act
    o = make(repo, cfg, scenario, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", committing_reviewer)})
    pid = run(o.start("x"))
    assert o.store.get_project(pid)["status"] == "completed"
    assert "SABOTAGE" not in (o.wt.integration_path() / "pricestats" / "risk.py").read_text()
    assert any("moved HEAD" in e["message"] for e in o.store.events(pid, ["security"]))


def test_second_run_refused_while_lease_held(repo, cfg, scenario):
    """Finding: no inter-process lease; two resumes could drive the same attempt."""
    o = make(repo, cfg, scenario)
    pid = o.store.create_project("x")
    # Re-audit (a9612c7): the lease is now an OS-held lock, so a leftover lock *file* means nothing --
    # only a live holder blocks.
    held = RepoLease(o.lease_dir)  # lease lives in the git common dir (audit V9)
    held.acquire()  # live owner
    run(o.resume(pid))
    assert o.store.get_project(pid)["status"] == "created"  # nothing ran
    assert o.store.events(pid, ["lease_held"])
    held.release()  # owner gone (a crashed process releases the OS lock the same way)
    assert held.path.exists()  # stale file left behind on purpose: harmless
    run(o.resume(pid))
    assert o.store.get_project(pid)["status"] == "completed"


def test_budget_reservations_and_output_ceiling(tmp_path):
    """Findings: concurrent checks all passed; estimate used 4k output while requests allow 16k."""
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    b = BudgetManager(BudgetConfig(max_usd=1.0, suspend_fraction=1.0), store, "p1")
    est = b.estimate("claude-fable-5-2", "prompt", max_output_tokens=16000)
    assert est.output_tokens == 16000 and est.usd == pytest.approx(0.64, abs=0.01)
    b.check_before(est)  # reserves ~0.64
    with pytest.raises(BudgetExceeded):
        b.check_before(est)  # a concurrent second call cannot also pass
    b.release(est)
    b.check_before(est)
    w = BudgetManager(BudgetConfig(max_worker_runs=2), store, "p1")
    w.check_worker_run()
    w.check_worker_run()
    with pytest.raises(IterationLimitReached):
        w.check_worker_run()  # two in flight already
    w.release_worker_run()
    w.check_worker_run()


def test_cli_honours_custom_state_dir(repo, cfg, scenario, capsys):
    """Finding: pause/status/approvals hard-coded .orch/state.db."""
    from orchestrator import cli
    cfg.state_dir = ".custom-state"
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    o.store.close()
    conf = repo / "orch-test.toml"
    conf.write_text('state_dir = ".custom-state"\n')
    cli.main(["status", "--repo", str(repo), "--config", str(conf), "--events", "0"])
    assert pid in capsys.readouterr().out
    cli.main(["pause", "--repo", str(repo), "--config", str(conf)])
    assert StateStore(repo / ".custom-state" / "state.db").pause_requested(pid)


def test_wsl_identity_is_probed_not_guessed():
    """Finding: with no user configured HOME defaulted to /root although WSL ran as the default user."""
    rt = WslRuntime(WslConfig(distro="Ubuntu"))
    assert rt.needs_identity()
    with pytest.raises(WslPathError):
        rt.linux_env()
    assert rt.identity_probe()[:3] == ["wsl.exe", "-d", "Ubuntu"]
    rt.set_identity("boss1000\n/home/boss1000\n")
    env = rt.linux_env()
    assert env["HOME"] == "/home/boss1000" and env["USER"] == "boss1000"
    with pytest.raises(WslPathError):
        WslRuntime(WslConfig()).set_identity("garbage")
