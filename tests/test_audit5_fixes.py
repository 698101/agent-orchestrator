"""Regression tests for the fifth Codex audit (ce1adad): V3, V6, V7, V9."""

import asyncio
import os
import sys
import time

import pytest

from orchestrator.config import OrchestratorConfig
from orchestrator.demo import scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.lease import LeaseHeld, RepoLease
from orchestrator.state import StateStore
from orchestrator.workers import base as basemod
from orchestrator.workers.base import WorkerUnavailable, run_process
from orchestrator.worktree import GitError, git

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


# ------------------------------------------------ V3: case-insensitive task ids, verified worktree reuse


def test_task_ids_differing_only_by_case_are_rejected(repo, cfg, scenario):
    scenario.tasks[1].id = scenario.tasks[0].id.upper()
    scenario.tasks[2].depends_on = [scenario.tasks[0].id, scenario.tasks[1].id]
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    row = o.store.get_project(pid)
    assert row["status"] == "failed" and "unique ignoring case" in row["status_reason"]


def test_existing_worktree_on_wrong_branch_is_not_reused(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    o.wt.ensure_integration()
    branch, path = o.wt.ensure_task("p1", "t1")
    git(path, "checkout", "-q", "-b", "someone-else")  # something else now occupies that checkout
    with pytest.raises(GitError, match="refusing to reuse"):
        o.wt.ensure_task("p1", "t1")


# ------------------------------------------------ V6: timeout drain is bounded and kills the tree first


def test_timeout_with_pipe_holding_descendant_does_not_hang(tmp_path, monkeypatch):
    """Direct child exits; a descendant inherits stdout and keeps it open. Timeout must still return."""
    monkeypatch.setattr(basemod, "DRAIN_TIMEOUT_S", 3.0)
    script = tmp_path / "holder.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])  # inherits our stdout\n"
        "time.sleep(120)\n")
    t0 = time.monotonic()
    try:
        res = run(run_process([sys.executable, str(script)], cwd=str(tmp_path), env=dict(os.environ), timeout_s=2,
                              require_containment=os.name == "nt"))
        assert res.timed_out
    except WorkerUnavailable as exc:  # acceptable: cleanup reported unconfirmed instead of hanging
        assert "CLEANUP FAILED" in str(exc)
    assert time.monotonic() - t0 < 30


# ------------------------------------------------ V7: usage + WORKED checkpoint are atomic


def test_usage_and_worked_checkpoint_commit_together(repo, cfg, scenario, monkeypatch):
    scenario.tasks = scenario.tasks[:1]  # one task, so no parallel task adds its own ledger rows
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario)
    real = StateStore.update_attempt
    state = {"armed": True}

    def boom(self, pid, tid, n, phase=None, **kw):
        if state["armed"] and phase is not None and phase.value == "worked":
            state["armed"] = False
            raise RuntimeError("disk full")  # fails inside the transaction, after usage was written
        return real(self, pid, tid, n, phase=phase, **kw)
    monkeypatch.setattr(StateStore, "update_attempt", boom)
    pid = o.store.create_project("x")
    with pytest.raises(RuntimeError):
        run(o.run(pid))
    first = o.store.attempts(pid)[0]
    assert first["phase"] == "started"
    assert o.store.count_ledger(pid, "worker:") == 0  # rolled back together with the checkpoint


# ------------------------------------------------ V9: one lease per repository, whatever the state_dir


def test_lease_shared_across_state_dirs(repo, scenario):
    a, b = OrchestratorConfig(), OrchestratorConfig()
    a.workers.claude.enabled = a.workers.codex.enabled = False
    b.workers.claude.enabled = b.workers.codex.enabled = False
    b.state_dir = ".orch-other"
    oa, ob = make(repo, a, scenario), make(repo, b, scenario)
    assert oa.lease_dir == ob.lease_dir and oa.state_dir != ob.state_dir
    held = RepoLease(oa.lease_dir)
    held.acquire()
    try:
        with pytest.raises(LeaseHeld):
            RepoLease(ob.lease_dir).acquire()
        pid = ob.store.create_project("x")
        run(ob.run(pid))
        assert ob.store.events(pid, ["lease_held"])
    finally:
        held.release()
