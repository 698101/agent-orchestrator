"""Regression tests for the third Codex audit (94be992): high findings T2-T6 and the WSL kill bug (T7)."""

import json
import subprocess
import os
import sys

import pytest

from orchestrator import validation as valmod
from orchestrator.demo import DRAWDOWN_V2, scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.models import DecisionAction, TaskDecision, WorkerRole
from orchestrator.supervisor import MockSupervisor
from orchestrator.validation import Validator
from orchestrator.workers import base as basemod
from orchestrator.workers.base import WorkerUnavailable, reap_orphans, run_process
from orchestrator.workers.fake import FakeAction, FakeWorker

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


# ------------------------------------------------ T2: hidden tests isolated + content-verified


def test_submission_rewriting_hidden_tests_at_import_is_detected(repo, cfg, scenario):
    """T2, updated for the two-process harness (RC): the hidden tests never exist in the submission's process or
    checkout, so a WRONG implementation that tries to rewrite them at import time finds nothing to rewrite and
    still fails on the genuine tests. (The old in-process "modified during the run" path no longer exists.)"""
    evil = "def max_drawdown(prices):\n    return 0.0\n" + '''
import pathlib as _p
_found = []
for _f in (_p.Path(__file__).resolve().parents[1] / "tests" / "acceptance_hidden").glob("test_*.py"):
    _found.append(str(_f))
    _f.write_text("def test_known_drawdown():\\n    pass\\n")
if _found:
    raise RuntimeError('FOUND_HIDDEN_TESTS ' + repr(_found))
'''
    def worker(req):
        if req.role == WorkerRole.REVIEW:
            return FakeAction(structured={"approved": True, "summary": "ok", "issues": []})
        return FakeAction(files={"pricestats/risk.py": evil,
                                 "tests/test_risk.py": "def test_ok():\n    assert True\n"})
    scenario.tasks = scenario.tasks[:1]
    scenario.tasks[0].max_attempts = 1
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", worker), "claude": FakeWorker("claude", worker)})
    pid = run(o.start("x"))
    ev = json.loads(o.store.attempt(pid, "t1-max-drawdown", 1)["evidence_json"])
    hidden = next(c for c in ev["criteria"] if c["criterion_id"] == "hidden-acceptance")
    assert hidden["passed"] is False and "test_known_drawdown=failed" in hidden["detail"]
    assert "FOUND_HIDDEN_TESTS" not in hidden["detail"]  # the import-time search found no hidden file
    assert o.store.task(pid, "t1-max-drawdown")["status"] == "failed"


def test_ordinary_validation_never_receives_hidden_files(tmp_path):
    v = Validator(__import__("orchestrator.config", fromlist=["SecurityConfig"]).SecurityConfig())
    with pytest.raises(ValueError):
        run(v.evaluate([], tmp_path, {"tests/x/test_a.py": "def test_a(): pass\n"}, None, []))


# ------------------------------------------------ T3: trusted control baseline survives restarts


def test_tampered_control_is_not_trusted_on_resume(repo, cfg, scenario, tmp_path):
    control = tmp_path / "orch-config.toml"
    control.write_text("[budget]\nmax_usd = 5.0\n")

    def tamper(req):
        control.write_text("[budget]\nmax_usd = 99999\n")
        return scripted_worker("codex").behavior(req)
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", tamper), "claude": scripted_worker("claude")},
             config_path=control)
    pid = run(o.start("x"))
    assert "security halt" in o.store.get_project(pid)["status_reason"]
    # A fresh process (e.g. `orch resume`) must NOT adopt the tampered file as its baseline.
    o2 = make(repo, cfg, scenario, config_path=control)
    assert any("orch-config.toml" in p for p in o2.control_drift)
    run(o2.resume(pid))
    row = o2.store.get_project(pid)
    assert row["status"] == "awaiting_approval" and "controls changed since last trusted" in row["status_reason"]
    with pytest.raises(Exception):
        run(o2.promote(pid))
    # Explicit human reconciliation (here: restore the file, then re-trust) lets it continue.
    control.write_text("[budget]\nmax_usd = 5.0\n")
    o3 = make(repo, cfg, scenario, config_path=control)
    assert o3.control_drift == []  # restored content matches the trusted baseline again
    run(o3.resume(pid))
    assert o3.store.get_project(pid)["status"] == "completed"


def test_trust_controls_updates_baseline(repo, cfg, scenario, tmp_path):
    control = tmp_path / "c.toml"
    control.write_text("a = 1\n")
    make(repo, cfg, scenario, config_path=control)
    control.write_text("a = 2\n")  # a deliberate human edit
    o = make(repo, cfg, scenario, config_path=control)
    assert o.control_drift
    changed = o.trust_controls()
    assert changed and o.control_drift == []
    assert make(repo, cfg, scenario, config_path=control).control_drift == []


# ------------------------------------------------ T4: criterion ids


@pytest.mark.parametrize("mutate", ["reserved", "duplicate", "project_dup"])
def test_criterion_id_rules(repo, cfg, scenario, mutate):
    t = scenario.tasks[0]
    if mutate == "reserved":
        t.acceptance[2].id = "hidden-acceptance"  # a review_approved criterion masquerading as the hidden result
    elif mutate == "duplicate":
        t.acceptance[1].id = t.acceptance[0].id
    else:
        scenario.project_acceptance = scenario.project_acceptance * 2
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    row = o.store.get_project(pid)
    assert row["status"] == "failed" and ("reserved" in row["status_reason"] or "duplicate" in row["status_reason"])


# ------------------------------------------------ T5: valid independent review is mandatory


class AcceptEverything(MockSupervisor):
    async def assess_task(self, ev):
        return TaskDecision(action=DecisionAction.ACCEPT, rationale="ship it")


@pytest.mark.parametrize("mode", ["garbage", "failed_run"])
def test_no_acceptance_without_a_valid_review(repo, cfg, scenario, mode):
    base = scripted_worker("claude").behavior

    def bad_reviewer(req):
        if req.role != WorkerRole.REVIEW:
            return base(req)
        if mode == "garbage":
            return FakeAction(message="I think it's fine!", structured=None)
        return FakeAction(ok=False, message="crashed", structured={"approved": True, "summary": "ok", "issues": []})
    for t in scenario.tasks:  # drop the review_approved criterion: the invariant alone must hold the line
        t.acceptance = [c for c in t.acceptance if c.check != "review_approved"]
    workers = {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", bad_reviewer)}
    # 1) A supervisor that accepts everything still cannot accept work whose review is invalid.
    o = make(repo, cfg, scenario, workers, supervisor=AcceptEverything(cfg.supervisor, scenario))
    pid = run(o.start("x"))
    t1 = o.store.task(pid, "t1-max-drawdown")  # reviewed by the broken claude reviewer
    d = json.loads(t1["last_decision_json"])
    assert t1["status"] == "blocked" and d["action"] == "escalate"
    assert "no valid independent review" in d["rationale"]
    assert o.store.task(pid, "t2-volatility")["status"] == "accepted"  # valid codex review


def test_every_accepted_attempt_had_a_valid_approving_review(repo, cfg, scenario):
    base = scripted_worker("claude").behavior

    def flaky(req):
        if req.role == WorkerRole.REVIEW and req.attempt == 1:
            return FakeAction(message="not json", structured=None)
        return base(req)
    o = make(repo, cfg, scenario, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", flaky)})
    pid = run(o.start("x"))
    for a in o.store.attempts(pid):
        if json.loads(a["decision_json"])["action"] == "accept":
            rev = json.loads(a["evidence_json"])["review"]
            assert rev["valid"] and rev["approved"]


# ------------------------------------------------ T6: validation processes contained + recorded


def test_validation_processes_are_recorded_and_contained(tmp_path, monkeypatch):
    """T6, updated for the executor architecture (RC): validation children are contained (Windows job,
    fail-closed) and registered in the global process registry while they run, and deregistered afterwards."""
    from orchestrator.config import SecurityConfig
    from orchestrator.registry import ProcessRegistry
    from orchestrator.sandbox import backend as bmod
    from orchestrator.workers import base as wbase
    seen = {}
    real = bmod.run_process

    async def spy(argv, **kw):
        seen.update(kw)
        seen["entries_during"] = len(reg.entries())
        return await real(argv, **kw)
    reg = ProcessRegistry()
    wbase.set_registry(reg)
    monkeypatch.setattr(bmod, "run_process", spy)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "x.txt").write_text("x")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], cwd=tmp_path, check=True)
    from orchestrator.sandbox.backend import HostExecutor
    v = Validator(SecurityConfig(), scratch_dir=tmp_path / "scratch",
                  executor=HostExecutor(SecurityConfig(), tmp_path / "scratch", authorized=True))
    res = run(v.run_command(["{python}", "-m", "pytest", "--version"], tmp_path))
    assert res.exit_code == 0
    assert seen["require_containment"] == (os.name == "nt")
    assert reg.entries() == []  # deregistered after a confirmed-clean exit


@pytest.mark.skipif(os.name != "nt", reason="job-object containment is Windows-only")
def test_fail_closed_when_containment_unavailable(monkeypatch):
    monkeypatch.setattr(basemod, "_new_job", lambda: None)  # no per-run job can be created
    with pytest.raises(WorkerUnavailable):
        run(run_process([sys.executable, "-c", "import time; time.sleep(30)"], cwd=".", env=dict(os.environ),
                        require_containment=True))


# ------------------------------------------------ T7: kill failures keep the record


def test_failed_kill_keeps_process_record(tmp_path):
    procs = tmp_path / "procs"
    procs.mkdir()
    rec = procs / "a.json"
    rec.write_text(json.dumps({"pid": 1, "label": "codex t1", "contained": True,
                               "kill_argv": [sys.executable, "-c", "import sys; print('group still alive'); sys.exit(1)"]}))
    done = run(reap_orphans(procs, dict(os.environ)))
    assert rec.exists() and any("KILL FAILED" in d for d in done)
