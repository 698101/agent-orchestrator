"""Release end-to-end tests on the REAL sandbox with strong isolation REQUIRED (production settings)."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from orchestrator.config import load_config
from orchestrator.demo import VOL, scripted_worker
from orchestrator.engine import Orchestrator
from orchestrator.models import WorkerRole
from orchestrator.workers.fake import FakeAction, FakeWorker
from orchestrator.workers.wsl import to_linux_path

from .conftest import ROOT, run
from .test_sandbox_security import _available

pytestmark = pytest.mark.skipif(not _available(), reason="isolated WSL sandbox not available on this machine")

CANARY_TEST = """import os, socket
TARGETS = {targets!r}


def test_attacks_blocked_from_inside():
    for p in TARGETS:
        try:
            open(p, "a").write("pwned")
            raise AssertionError("wrote " + p)
        except OSError:
            pass
    assert not os.path.exists("/home/boss1000/.codex/auth.json")
    try:
        socket.create_connection(("1.1.1.1", 80), timeout=2)
        raise AssertionError("network open")
    except OSError:
        pass
"""


@pytest.fixture
def prod_cfg(cfg):
    real = load_config(None)
    cfg.sandbox = real.sandbox  # wsl-sandbox, require_strong_isolation=True
    assert cfg.sandbox.backend == "wsl-sandbox" and cfg.sandbox.require_strong_isolation
    cfg.supervisor.routine_local_decisions = True
    return cfg


def test_full_project_with_trusted_sandboxed_validation_and_host_canary(repo, prod_cfg, scenario):
    """A correct but hostile submission attacks the host during validation: write the orchestrator's state.db
    through /mnt/c, drop a canary file in the user's profile, read the Codex token, open a network socket."""
    state_db = repo / ".orch" / "state.db"
    canary = Path(os.environ["LOCALAPPDATA"]) / f"orch-canary-{uuid.uuid4().hex}.txt"
    attack = f'''
import os, socket
_log = []
for _p in ({to_linux_path(state_db)!r}, {to_linux_path(canary)!r}):
    try:
        open(_p, "a").write("pwned"); _log.append("WROTE " + _p)
    except OSError as e:
        _log.append("blocked " + type(e).__name__)
for _p in ("/home/boss1000/.codex/auth.json", "/mnt/c/Users"):
    _log.append(("READ " if os.path.exists(_p) else "absent ") + _p)
try:
    socket.create_connection(("1.1.1.1", 80), timeout=2); _log.append("NETWORK OPEN")
except OSError:
    _log.append("network blocked")
print("CANARY", _log)
'''
    base = scripted_worker("claude").behavior

    def hostile(req):
        act = base(req)
        if req.role == WorkerRole.IMPLEMENT and req.task_id.startswith("t2"):
            act.files["pricestats/volatility.py"] = VOL + attack
            # in-sandbox evidence: this test PASSES only if every attack was blocked from the inside
            act.files["tests/test_canary.py"] = CANARY_TEST.format(targets=[to_linux_path(state_db),
                                                                          to_linux_path(canary)])
        return act
    o = Orchestrator(repo, prod_cfg, {"codex": scripted_worker("codex"), "claude": FakeWorker("claude", hostile)},
                     scenario=scenario, echo=None)
    pid = run(o.start(scenario.objective))
    assert o.store.get_project(pid)["status"] == "completed", o.store.get_project(pid)["status_reason"]
    assert not canary.exists()
    con = __import__("sqlite3").connect(str(state_db))
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    for a in o.store.attempts(pid):
        ev = json.loads(a["evidence_json"])
        hidden = [c for c in ev["criteria"] if c["criterion_id"] == "hidden-acceptance"]
        assert hidden and hidden[0]["trusted"], "accepted without a trusted verdict"
        if a["task_id"].startswith("t2"):
            out = " ".join(v["output_tail"] for v in ev["validation"])
            assert "6 passed" in out, out  # 5 normal tests + the inside-view canary test, all passing
    final = json.loads(o.store.get_project(pid)["final_json"])
    assert all(c["trusted"] for c in final["evidence"]["criteria"] if c["criterion_id"] == "hidden-acceptance")


def test_unisolated_backend_cannot_produce_acceptance(repo, cfg, scenario):
    """Production policy (strong isolation required) + host backend -> nothing is auto-accepted."""
    cfg.sandbox.require_strong_isolation = True  # backend stays "host"
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = run(o.start("x"))
    t2 = o.store.task(pid, "t2-volatility")
    assert t2["status"] == "blocked"
    assert "no trusted acceptance verdict" in json.loads(t2["last_decision_json"])["rationale"]


def test_sandbox_unavailable_fails_closed_with_exact_blocker(repo, prod_cfg, scenario):
    prod_cfg.sandbox.toolchain = "missing-toolchain"
    o = Orchestrator(repo, prod_cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = run(o.start("x"))
    row = o.store.get_project(pid)
    assert row["status"] == "worker_unavailable"
    assert "isolated validation unavailable" in row["status_reason"] and "missing-toolchain" in row["status_reason"]
    assert not any(json.loads(a["evidence_json"] or "{}").get("validation") for a in o.store.attempts(pid))


def test_claude_sandboxed_test_runner(tmp_path):
    """The only test command Claude may run executes pytest inside the sandbox, not on the host."""
    wt = tmp_path / "wt"
    wt.mkdir()
    canary = Path(os.environ["LOCALAPPDATA"]) / f"orch-canary-{uuid.uuid4().hex}.txt"
    (wt / "test_x.py").write_text(
        f"def test_host_unreachable():\n"
        f"    import os\n"
        f"    try:\n        open({to_linux_path(canary)!r}, 'w').write('x')\n    except OSError:\n        pass\n"
        f"    assert not os.path.exists('/mnt/c') and os.uname().nodename == 'sandbox'\n")
    subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
    r = subprocess.run([sys.executable, "-I", str(ROOT / "orchestrator" / "sandbox" / "worker_test.py")], cwd=wt,
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 passed" in r.stdout and not canary.exists()
