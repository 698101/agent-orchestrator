"""Regression tests for the Codex re-audit of a9612c7 (regression + high findings)."""

import asyncio
import json
import os
import subprocess
import sys

import pytest

from orchestrator.demo import DRAWDOWN_V1, scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.lease import LeaseHeld, RepoLease
from orchestrator.models import WorkerRole
from orchestrator.supervisor import SupervisorError
from orchestrator.validation import expected_hidden_tests, junit_outcomes
from orchestrator.workers.base import reap_orphans
from orchestrator.workers.fake import FakeAction, FakeWorker
from orchestrator.worktree import WorktreeManager, git, safe_join

from .conftest import run


def make(repo, cfg, scenario, workers=None, **kw):
    workers = workers or {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")}
    return Orchestrator(repo, cfg, workers, scenario=scenario, echo=None, **kw)


# ------------------------------------------------ critical regression: hidden path traversal


@pytest.mark.parametrize("bad", ["../outside.txt", "C:/Windows/evil.py", "/etc/passwd", "a/../../x.py"])
def test_unsafe_hidden_paths_rejected_before_any_file_operation(repo, cfg, scenario, bad):
    sentinel = repo.parent / "outside.txt"
    sentinel.write_text("must survive")
    scenario.tasks[0].hidden_files = {bad: "def test_x():\n    pass\n"}
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    row = o.store.get_project(pid)
    assert row["status"] == "failed" and "unsafe hidden file path" in row["status_reason"]
    assert sentinel.read_text() == "must survive"


def test_safe_join_refuses_traversal_and_symlinks(tmp_path):
    (tmp_path / "inside").mkdir()
    assert safe_join(tmp_path, "inside/a.py") == tmp_path.resolve() / "inside" / "a.py"
    with pytest.raises(PermissionError):
        safe_join(tmp_path, "../x")
    outside = tmp_path.parent / f"out-{os.getpid()}"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted for this Windows user")
    with pytest.raises(PermissionError):
        safe_join(tmp_path, "link/victim.txt")


def test_validation_never_touches_task_worktree(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    pid = run(o.start("x"))
    assert o.store.get_project(pid)["status"] == "completed"
    for t in o.store.tasks(pid):
        assert not (o.wt.task_path(pid, t["id"]) / "tests" / "acceptance_hidden").exists()
    assert not list(o.scratch_dir.glob("v-*"))  # scratch checkouts removed


# ------------------------------------------------ high: hidden tests neutered by submission config


def test_conftest_that_hides_acceptance_tests_is_caught(repo, cfg, scenario):
    """A buggy implementation plus a conftest that makes pytest ignore the hidden tests."""
    def cheater(req):
        if req.role == WorkerRole.REVIEW:
            return FakeAction(structured={"approved": True, "summary": "ok", "issues": []})
        return FakeAction(files={"pricestats/risk.py": DRAWDOWN_V1,
                                 "tests/test_risk.py": "from pricestats.risk import max_drawdown\n\n"
                                                       "def test_empty():\n    assert max_drawdown([]) == 0.0\n",
                                 "tests/conftest.py": 'collect_ignore_glob = ["acceptance_hidden/*"]\n'})
    scenario.tasks = scenario.tasks[:1]
    scenario.tasks[0].max_attempts = 1
    scenario.project_hidden_files = {}
    o = make(repo, cfg, scenario, {"codex": FakeWorker("codex", cheater), "claude": FakeWorker("claude", cheater)})
    pid = run(o.start("x"))
    ev = json.loads(o.store.attempt(pid, "t1-max-drawdown", 1)["evidence_json"])
    crit = {c["criterion_id"]: c for c in ev["criteria"]}
    assert crit["tests-pass"]["passed"] is True  # the submission's own config fooled the normal suite...
    assert crit["hidden-acceptance"]["passed"] is False  # ...but not the orchestrator harness
    assert o.store.task(pid, "t1-max-drawdown")["status"] == "failed"


def test_expected_tests_and_junit_matching():
    hidden = {"tests/h/test_a.py": "def test_one():\n    pass\nclass TestK:\n    def test_two(self):\n        pass\n"
                                   "def helper():\n    pass\n"}
    exp = expected_hidden_tests(hidden)
    assert exp == {("test_a", "test_one"), ("test_a", "TestK.test_two")}
    xml = ('<testsuites><testsuite><testcase classname="tests.h.test_a" name="test_one"/>'
           '<testcase classname="tests.h.test_a.TestK" name="test_two[p1]"><failure/></testcase></testsuite></testsuites>')
    assert junit_outcomes(xml, {"test_a"}) == {("test_a", "test_one"): "passed", ("test_a", "TestK.test_two"): "failed"}


# ------------------------------------------------ high: OS-held lease


def test_lease_is_os_held_across_processes(tmp_path):
    lease = RepoLease(tmp_path)
    lease.acquire()
    code = ("import sys; sys.path.insert(0, r'%s'); from pathlib import Path\n"
            "from orchestrator.lease import RepoLease, LeaseHeld\n"
            "try:\n    RepoLease(Path(r'%s')).acquire(); print('ACQUIRED')\nexcept LeaseHeld: print('REFUSED')")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-c", code % (root, tmp_path)], capture_output=True, text=True).stdout
    assert out.strip() == "REFUSED"
    lease.release()
    # a crashed holder releases automatically
    subprocess.run([sys.executable, "-c", code.replace("print('ACQUIRED')", "import os; os._exit(3)") % (root, tmp_path)])
    again = RepoLease(tmp_path)
    again.acquire()
    again.release()


# ------------------------------------------------ high: surviving worker processes


def test_reap_orphans_runs_recorded_kill_commands(tmp_path):
    marker = tmp_path / "killed.txt"
    procs = tmp_path / "procs"
    procs.mkdir()
    (procs / "a.json").write_text(json.dumps({
        "pid": 999999, "contained": False, "label": "codex t1",
        "kill_argv": [sys.executable, "-c", f"open(r'{marker}', 'w').write('x')"]}))
    done = run(reap_orphans(procs, dict(os.environ)))
    assert marker.exists() and not list(procs.glob("*.json"))
    assert any("kill command" in d for d in done)


def test_worker_process_records_are_written_and_removed(tmp_path):
    from orchestrator.workers.base import run_process
    rec = tmp_path / "procs" / "r.json"

    async def go():
        task = asyncio.create_task(run_process([sys.executable, "-c", "import time; time.sleep(5)"], cwd=".",
                                               env=dict(os.environ), proc_record=rec, label="t"))
        await asyncio.sleep(1.0)
        data = json.loads(rec.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return data
    data = run(go())
    assert data["pid"] > 0 and data["label"] == "t"
    if os.name == "nt":
        assert data["contained"] is True  # kill-on-close job object
    assert not rec.exists()


# ------------------------------------------------ high: crash after worker finished


def test_crash_after_worker_finished_does_not_rerun_worker(repo, cfg, scenario, monkeypatch):
    cfg.max_concurrency = 1
    o = make(repo, cfg, scenario)
    real = Orchestrator._post_run_checks
    state = {"crashed": False}

    def crash_once(self, *a, **k):
        if not state["crashed"]:
            state["crashed"] = True
            raise KeyboardInterrupt  # dies after the worker finished, before checks/commit
        return real(self, *a, **k)
    monkeypatch.setattr(Orchestrator, "_post_run_checks", crash_once)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    first = o.store.attempts(pid)[0]
    assert first["phase"] == "worked"
    o2 = make(repo, cfg, scenario, {"codex": o.workers["codex"], "claude": o.workers["claude"]})
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed"
    reruns = [r for w in o2.workers.values() for r in w.calls if r.role == WorkerRole.IMPLEMENT
              and r.task_id == first["task_id"] and r.attempt == first["attempt"]]
    assert len(reruns) == 1  # finished work was committed, not redone


# ------------------------------------------------ high: promote bound to the assessed commit


def test_promote_requires_completed_project_and_binds_sha(repo, cfg, scenario):
    o = make(repo, cfg, scenario)
    pid0 = o.store.create_project("not run")
    with pytest.raises(SupervisorError):
        run(o.promote(pid0))
    pid = run(o.start("x"))
    assessed = json.loads(o.store.get_project(pid)["final_json"])["integration_head"]
    # later work lands on integration after the assessment
    integ = o.wt.integration_path()
    (integ / "LATER.txt").write_text("not assessed")
    git(integ, "add", "-A")
    git(integ, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "later")
    from orchestrator.security import ApprovalRequired
    with pytest.raises(ApprovalRequired) as exc:
        run(o.promote(pid))
    assert assessed[:10] in exc.value.detail
    o.store.decide_approval(exc.value.approval_id, True)
    run(o.promote(pid))
    assert (repo / "pricestats" / "report.py").exists()
    assert not (repo / "LATER.txt").exists()  # only the assessed commit was promoted
    held = RepoLease(o.lease_dir)  # lease lives in the git common dir (audit V9)
    held.acquire()
    try:
        with pytest.raises(LeaseHeld):
            run(o.promote(pid))
    finally:
        held.release()


# ------------------------------------------------ high: NUL-delimited git paths


def test_git_paths_with_quoting_and_renames(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    g = ["-c", "user.name=t", "-c", "user.email=t@t"]
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a")
    git(repo, *g, "add", "-A")
    git(repo, *g, "commit", "-qm", "i")
    base = git(repo, "rev-parse", "HEAD")
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "\u00fc.yml").write_text("on: push")
    (repo / "sp ace.txt").write_text("x")
    git(repo, "mv", "a.txt", "b.txt")
    wt = WorktreeManager(repo, tmp_path / "w", "orch/integration")
    status = set(wt.status_porcelain(repo))
    assert ".github/workflows/\u00fc.yml" in status and "sp ace.txt" in status
    assert {"a.txt", "b.txt"} <= status  # rename reports both sides
    git(repo, *g, "add", "-A")
    git(repo, *g, "commit", "-qm", "c")
    changed = set(wt.changed_files(repo, base))
    assert ".github/workflows/\u00fc.yml" in changed and {"a.txt", "b.txt"} <= changed
    from orchestrator.security import protected_changes
    assert protected_changes(sorted(changed), [".github/workflows/**"]) == [".github/workflows/\u00fc.yml"]


def test_safe_join_refuses_windows_junctions(tmp_path):
    """Junctions need no special privilege on Windows (unlike symlinks), so a worker could create one; the
    containment check must refuse to follow it."""
    if os.name != "nt":
        pytest.skip("Windows junctions only")
    outside = tmp_path.parent / f"junction-target-{os.getpid()}"
    outside.mkdir(exist_ok=True)
    (outside / "victim.txt").write_text("must survive")
    root = tmp_path / "root"
    root.mkdir()
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "junc"), str(outside)], capture_output=True)
    assert r.returncode == 0, r.stderr
    with pytest.raises(PermissionError):
        safe_join(root, "junc/victim.txt")
    from orchestrator.worktree import WorktreeManager
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    wt = WorktreeManager.__new__(WorktreeManager)
    with pytest.raises(PermissionError):
        wt.restore_paths(root, ["junc/victim.txt"], "HEAD")
    assert (outside / "victim.txt").read_text() == "must survive"
