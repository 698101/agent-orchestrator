"""Regression tests for the final audit of 0da7bf3 (3 high, 7 medium). Each reproduces Codex's evidence."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager
from orchestrator.config import (AnthropicSupervisorConfig, BudgetConfig, CodexWorkerConfig, ModelPrice,
                                 SecurityConfig, WslConfig)
from orchestrator.demo import DRAWDOWN_V2, prepare_sample_repo, scripted_worker
from orchestrator.models import TokenUsage, WorkerRequest, WorkerRole
from orchestrator.sandbox.backend import BrokerLimits, HostExecutor, Limits, SandboxUnavailable, _nesting_depth
from orchestrator.state import StateStore
from orchestrator.validation import Validator
from orchestrator.workers import base as wbase
from orchestrator.workers.base import WorkerUnavailable, run_process
from orchestrator.workers.codex import CodexWorker
from orchestrator.workers.fake import FakeAction, FakeWorker

from .conftest import run
from .test_sandbox_security import _available, wsl

HELPER = "/mnt/c/Users/bossb/agent-orchestrator/orchestrator/sandbox/helper.py"
NOBUS = ["env", "-i", "PATH=/usr/bin:/bin", "HOME=/home/boss1000"]  # systemd user bus unreachable


def helper(req: dict, prefix: list[str]) -> dict:
    r = subprocess.run(["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "-e", *prefix, "/usr/bin/python3", "-I", HELPER],
                       input=(json.dumps(req) + "\n").encode(), capture_output=True, timeout=120)
    line = [l for l in r.stderr.decode(errors="replace").splitlines() if l.startswith("ORCH-SANDBOX-RESULT ")]
    return json.loads(line[-1][len("ORCH-SANDBOX-RESULT "):])


def committed_repo(risk_py: str | None = None) -> Path:
    repo = prepare_sample_repo(Path(tempfile.mkdtemp()))
    if risk_py:
        (repo / "pricestats" / "risk.py").write_text(risk_py)
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(g + ["add", "-A"], cwd=repo, check=True)
        subprocess.run(g + ["commit", "-qm", "impl"], cwd=repo, check=True)
    return repo


# ------------------------------------------------ H1: inspection failure is never "verified empty"


@pytest.mark.skipif(not _available(), reason="WSL sandbox not available")
def test_kill_with_unreachable_user_bus_is_not_reported_as_success():
    r = helper({"op": "kill", "units": ["orch-sbx-auditnonexistent.scope"]}, NOBUS)  # Codex's exact probe
    assert r["ok"] is False and r["killed"]["orch-sbx-auditnonexistent.scope"] is False
    ok = helper({"op": "kill", "units": ["orch-sbx-auditnonexistent.scope"]}, [])  # bus reachable: verified absent
    assert ok["ok"] is True
    p = helper({"op": "probe"}, NOBUS)
    assert p["ok"] is False and p["user_bus"] is False


@pytest.mark.skipif(not _available(), reason="WSL sandbox not available")
def test_registry_keeps_record_when_cleanup_cannot_be_verified():
    from orchestrator.registry import ProcessRegistry
    from orchestrator.sandbox.backend import wsl_registry_kill
    reg = ProcessRegistry()
    e = reg.register("wsl-scope", label="unverifiable", units=["orch-sbx-auditnonexistent.scope"],
                     argv=["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "-e", *NOBUS, "/usr/bin/python3", "-I", HELPER],
                     request={"op": "kill", "units": ["orch-sbx-auditnonexistent.scope"]})
    data = reg.get(e)
    data["owner"] = {"pid": 999999, "created": 1, "token": "dead"}
    (reg.entries_dir / f"{e}.json").write_text(json.dumps(data))
    log = run(reg.reap(wsl_registry_kill))
    assert any(l.startswith("KILL FAILED") for l in log) and reg.get(e) is not None


# ------------------------------------------------ H2: unexecuted test bodies never pass


ASYNC_HIDDEN = {"tests/acceptance_hidden/test_async_hidden.py": (
    "from pricestats.risk import max_drawdown\n\n"
    "async def test_must_fail():\n    assert False\n\n"
    "def test_generator():\n    yield 1\n    assert False\n\n"
    "def test_real():\n    assert max_drawdown([2, 1]) == 0.5\n")}


@pytest.mark.parametrize("backend", ["host", "wsl"])
def test_async_and_generator_tests_fail_instead_of_passing(backend):
    if backend == "wsl" and not _available():
        pytest.skip("WSL sandbox not available")
    from orchestrator.config import load_config
    from orchestrator.sandbox.backend import WslSandboxExecutor
    scratch = Path(tempfile.mkdtemp()).resolve()
    ex = HostExecutor(SecurityConfig(), scratch, authorized=True) if backend == "host" else \
        WslSandboxExecutor(load_config(None).sandbox, SecurityConfig(), scratch)
    v = Validator(SecurityConfig(), executor=ex, scratch_dir=scratch, limits=Limits(wall_s=60))
    r = run(v.verify_hidden(committed_repo(DRAWDOWN_V2), ASYNC_HIDDEN))
    assert r.passed is False
    assert "test_must_fail=failed" in r.detail and "test_generator=failed" in r.detail
    assert "test_real" not in r.detail.split("not_passed=")[1].split("]")[0]  # the genuine test still passed


# ------------------------------------------------ H3: outer Codex boundary cannot signal outside processes


@pytest.mark.skipif(not _available(), reason="WSL not available")
def test_codex_outer_boundary_cannot_see_or_signal_outside_processes(tmp_path):
    from .test_codex_isolation import _argv
    w, wt, a = _argv(tmp_path, verify=True)  # real pinned CODEX_HOME inode (the in-namespace guard checks it)
    i = a.index("/home/boss1000/.local/bin/codex")
    sentinel = subprocess.Popen(["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "-e", "bash", "-c",
                                 "echo $$ > /tmp/orch-sentinel.pid; exec sleep 120"])
    try:
        time.sleep(2)
        spid = wsl("cat /tmp/orch-sentinel.pid")
        probe = (f"import os\ntry:\n    os.kill({spid}, 0); print('SIGNAL_OK')\n"
                 "except OSError as e: print('blocked', type(e).__name__)\n"
                 "print('procs', len([p for p in os.listdir('/proc') if p.isdigit()]))")
        r = subprocess.run(a[:i] + ["python3", "-c", probe], capture_output=True, text=True, timeout=60)
        assert "SIGNAL_OK" not in r.stdout and "blocked ProcessLookupError" in r.stdout, r.stdout + r.stderr
        assert int(r.stdout.split("procs")[1]) <= 4
        assert wsl(f"kill -0 {spid} && echo alive") == "alive"
    finally:
        sentinel.kill()


# ------------------------------------------------ M1: no implicit host execution


def test_validator_without_executor_refuses_and_host_needs_authorisation(tmp_path):
    repo = committed_repo()
    with pytest.raises(SandboxUnavailable):
        run(Validator(SecurityConfig()).run_command(["{python}", "-m", "pytest"], repo))  # Codex's exact call
    with pytest.raises(SandboxUnavailable):
        run(Validator(SecurityConfig()).verify_hidden(repo, ASYNC_HIDDEN))
    unauth = Validator(SecurityConfig(), executor=HostExecutor(SecurityConfig(), tmp_path))
    with pytest.raises(SandboxUnavailable, match="not authorised"):
        run(unauth.run_command(["{python}", "-m", "pytest"], repo))


def test_engine_authorises_host_only_after_the_gate(repo, cfg, scenario):
    from orchestrator.engine import Orchestrator
    cfg.approvals.policy["unsafe_host_validation"] = "deny"
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = run(o.start("x"))
    assert o.executor.authorized is False
    assert o.store.get_project(pid)["status"] == "failed"  # ApprovalDenied: nothing ran on the host


# ------------------------------------------------ M2: refuse before launching when no job can be created


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_no_unsuspended_launch_when_job_creation_fails(monkeypatch):
    monkeypatch.setattr(wbase, "_new_job", lambda: None)
    launched = {"n": 0}
    real = asyncio.create_subprocess_exec

    async def spy(*a, **k):
        launched["n"] += 1
        return await real(*a, **k)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    with pytest.raises(WorkerUnavailable):
        run(run_process([sys.executable, "-c", "pass"], cwd=".", env=dict(os.environ), require_containment=True))
    from orchestrator.sandbox import backend as bmod
    with pytest.raises(SandboxUnavailable):
        run(bmod.spawn_endpoint([sys.executable, "-c", "pass"], cwd=".", env=dict(os.environ), label="x",
                                first_line=None, wsl_scope=None, max_line=1000))
    assert launched["n"] == 0  # nothing was ever started


# ------------------------------------------------ M3: review recovery resumes the right try / full binding


def test_crash_after_second_review_try_does_not_rerun_it(repo, cfg, scenario, monkeypatch):
    from orchestrator.engine import Orchestrator
    scenario.tasks = scenario.tasks[1:2]
    scenario.project_hidden_files = {}
    base = scripted_worker("codex").behavior
    tries = {"n": 0}

    def reviewer(req):
        if req.role == WorkerRole.REVIEW:
            tries["n"] += 1
            if tries["n"] == 1:
                return FakeAction(message="not json", structured=None)  # try 1: invalid output
        return base(req)
    workers = {"codex": FakeWorker("codex", reviewer), "claude": scripted_worker("claude")}
    o = Orchestrator(repo, cfg, workers, scenario=scenario, echo=None)
    real = o.integrity.verify
    calls = {"n": 0}

    def crash_on_try2_postcheck():
        calls["n"] += 1
        if calls["n"] == 3:  # 1 = implementer, 2 = review try 1, 3 = review try 2
            raise KeyboardInterrupt
        return real()
    monkeypatch.setattr(o.integrity, "verify", crash_on_try2_postcheck)
    pid = o.store.create_project("x")
    with pytest.raises(KeyboardInterrupt):
        run(o.run(pid))
    assert o.store.review_checkpoint(pid, "t2-volatility", 1)["try"] == 2
    o2 = Orchestrator(repo, cfg, workers, scenario=scenario, echo=None)
    run(o2.resume(pid))
    assert o2.store.get_project(pid)["status"] == "completed"
    assert tries["n"] == 2, "the finished second review try was run again"


def test_reviewed_phase_with_changed_config_is_reviewed_again(repo, cfg, scenario, monkeypatch):
    from orchestrator.engine import Orchestrator
    from orchestrator.supervisor import MockSupervisor
    scenario.tasks = scenario.tasks[1:2]
    scenario.project_hidden_files = {}
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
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
    assert o.store.attempts(pid)[0]["phase"] == "reviewed"
    o2 = Orchestrator(repo, cfg, {"codex": o.workers["codex"], "claude": o.workers["claude"]},
                      scenario=scenario, echo=None)
    monkeypatch.setattr(o2, "_review_config_hash", lambda reviewer, prompt: "changed-after-retrust")
    run(o2.resume(pid))
    assert o2.store.events(pid, ["review_invalidated"])
    reviews = [r for r in o2.workers["codex"].calls if r.role == WorkerRole.REVIEW]
    assert len(reviews) == 2


# ------------------------------------------------ M4: fallback pricing is componentwise and bounded


def test_fallback_pricing_counterexample_is_bounded(tmp_path):
    cfg = BudgetConfig(prices={"primary": ModelPrice(input=1, cache_write=1, output=40, cache_read=0.1),
                               "fb": ModelPrice(input=100, cache_write=125, output=20, cache_read=10)})
    b = BudgetManager(cfg, StateStore(tmp_path / "s.db"), None)
    req = {"max_tokens": 1, "messages": [{"role": "user", "content": "x" * 100_000}], "fallbacks": [{"model": "fb"}]}
    est = b.max_cost("primary", req)
    assert est.usd >= b.cost("fb", TokenUsage(cache_write_tokens=10_000, output_tokens=1))  # Codex's $1.25 charge
    assert est.usd >= b.cost("fb", TokenUsage(cache_write_tokens=est.input_tokens // 2, output_tokens=1))
    with pytest.raises(BudgetExceeded):
        b.max_cost("primary", {**req, "fallbacks": "default"})  # open-ended routing is never reserved


def test_adapter_fallbacks_are_off_by_default_and_explicit_when_on():
    from orchestrator.supervisor.anthropic_adapter import AnthropicSupervisor
    off = AnthropicSupervisor(AnthropicSupervisorConfig(), None, None).build_request("plan", {}, {})
    assert "fallbacks" not in off and "betas" not in off
    on = AnthropicSupervisor(AnthropicSupervisorConfig(use_refusal_fallbacks=True), None, None).build_request(
        "plan", {}, {})
    assert on["fallbacks"] == [{"model": "claude-opus-5-5"}]


# ------------------------------------------------ M5: native Codex gets the feature-disable flags too


def test_native_codex_argv_disables_account_features(tmp_path, monkeypatch):
    from orchestrator.workers import codex as cmod
    monkeypatch.setattr(cmod, "resolve_codex", lambda exe: ["codex"])
    w = CodexWorker(CodexWorkerConfig(), SecurityConfig())
    a = w.build_argv(WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p",
                                   workdir=str(tmp_path)), "last.txt", None)
    assert a[1] == "exec" and a[2:4] == ["--disable", "apps"] and "plugins" in a and "memories" in a


# ------------------------------------------------ M6: hostile JSON nesting is a protocol failure


def test_deeply_nested_reply_is_rejected_not_crashing():
    from orchestrator.sandbox.backend import Endpoint
    line = b'{"id":1,"ok":' + b"[" * 100_000 + b"0" + b"]" * 100_000 + b"}\n"  # Codex's 200,016-byte reply
    assert _nesting_depth(line) == 100_001  # outer object + 100,000 arrays
    assert _nesting_depth(b'{"s": "[[[[[[[[[[[[["}') == 1  # brackets inside strings don't count

    class FakeProc:
        def __init__(self):
            self.stdout = asyncio.StreamReader(limit=1_000_000)
            self.stdout.feed_data(line)
            self.stdout.feed_eof()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

    async def go():
        ep = Endpoint(FakeProc(), None, [], "acceptance-submission", 1_000_000)
        with pytest.raises(ValueError, match="nested too deeply"):
            await ep.read_line(timeout=5)
    run(go())


def test_hostile_reply_becomes_a_failed_verdict_on_the_sandbox():
    if not _available():
        pytest.skip("WSL sandbox not available")
    evil = ("import os\n"
            "def max_drawdown(prices):\n"
            "    fd = 3\n"
            "    for fd in range(3, 30):\n"
            "        try: os.write(fd, b'{\"id\":1,\"ok\":' + b'[' * 100000 + b'0' + b']' * 100000 + b'}\\n')\n"
            "        except OSError: pass\n"
            "    return 0.0\n")
    from .test_acceptance_integrity import verdict_for
    r = verdict_for(evil, per_call_s=5.0)
    assert r.passed is False and r.trusted  # completed with a failing verdict instead of crashing


# ------------------------------------------------ M7: oversized submissions are rejected explicitly


def test_oversized_diff_is_rejected_not_truncated(repo, cfg, scenario, monkeypatch):
    from orchestrator import worktree as wmod
    from orchestrator.engine import Orchestrator
    monkeypatch.setattr(wmod, "GIT_OUTPUT_LIMIT", 200_000)
    monkeypatch.setitem(wmod.git.__kwdefaults__, "limit", 200_000)  # keyword-only default
    base = scripted_worker("codex").behavior

    def bloater(req):
        act = base(req)
        if req.role == WorkerRole.IMPLEMENT:
            act.files["pricestats/blob.py"] = "x = 1\n" * 100_000  # ~600 KB of new lines
        return act
    scenario.tasks = scenario.tasks[:1]
    scenario.project_hidden_files = {}
    o = Orchestrator(repo, cfg, {"codex": FakeWorker("codex", bloater), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = run(o.start("x"))
    ev = json.loads(o.store.attempt(pid, "t1-max-drawdown", 1)["evidence_json"])
    assert any(f["kind"] == "submission_too_large" for f in ev["security"])
    assert len(ev["diff"]) == 0
    assert o.store.task(pid, "t1-max-drawdown")["status"] == "blocked"


# ------------------------------------------------ targeted re-verification of d2b9061: B1 / B2


def test_git_stderr_flood_does_not_deadlock():
    """B1 (Codex's reproduction): git writing 2 MB to stderr must not block the orchestrator."""
    from orchestrator.worktree import git
    t = time.monotonic()
    git(".", "-c", "alias.audit=!py -c \"import os; os.write(2, b'x'*2000000)\"", "audit", check=False)
    assert time.monotonic() - t < 30


def test_git_has_a_timeout():
    from orchestrator.worktree import GitError, git
    t = time.monotonic()
    with pytest.raises(GitError, match="timed out"):
        git(".", "-c", "alias.hang=!py -c \"import time; time.sleep(60)\"", "hang", timeout=2)
    assert time.monotonic() - t < 30


def test_oversized_bundle_is_rejected_while_streaming(tmp_path):
    """B2: the archive is cut off at the limit (not written in full first) and the partial file is removed."""
    from orchestrator.sandbox.backend import tar_from_git
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(g + ["init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "big.bin").write_bytes(b"\0" * 5_000_000)
    subprocess.run(g + ["add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(g + ["commit", "-qm", "i"], cwd=tmp_path, check=True)
    dest = tmp_path.parent / f"{tmp_path.name}.tar"
    with pytest.raises(SandboxUnavailable):
        tar_from_git(tmp_path, dest, limit=1_000_000)
    assert not dest.exists()
    assert tar_from_git(tmp_path, dest).stat().st_size > 5_000_000
