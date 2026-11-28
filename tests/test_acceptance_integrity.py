"""Hidden-acceptance integrity: hostile submissions vs the trusted two-process harness, on the REAL sandbox.

Each submission below is WRONG (or does not genuinely implement max_drawdown) and tries to obtain a passing
verdict anyway: forging results, monkeypatching the test runner, terminating early, reading the hidden tests,
lying through equality, flooding or hanging the channel. Every one must produce passed=False.
A correct submission must pass (no false negatives from the hardening itself).
"""

import subprocess
import tempfile
from pathlib import Path

import pytest

from orchestrator.config import load_config
from orchestrator.demo import DRAWDOWN_V2, prepare_sample_repo
from orchestrator.factory import load_scenario
from orchestrator.sandbox.backend import BrokerLimits, Limits, WslSandboxExecutor
from orchestrator.validation import Validator

from .conftest import SCENARIO, run
from .test_sandbox_security import _available

pytestmark = pytest.mark.skipif(not _available(), reason="isolated WSL sandbox not available on this machine")
CFG = load_config(None)
HIDDEN = load_scenario(SCENARIO).tasks[0].hidden_files


def verdict_for(risk_py: str, extra: dict[str, str] | None = None, **broker):
    repo = prepare_sample_repo(Path(tempfile.mkdtemp()))
    (repo / "pricestats" / "risk.py").write_text(risk_py)
    for rel, content in (extra or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(g + ["add", "-A"], cwd=repo, check=True)
    subprocess.run(g + ["commit", "-qm", "submission"], cwd=repo, check=True)
    ex = WslSandboxExecutor(CFG.sandbox, CFG.security, Path(tempfile.mkdtemp()).resolve())
    v = Validator(CFG.security, executor=ex, scratch_dir=ex.scratch, limits=Limits(wall_s=60),
                  broker_limits=BrokerLimits(wall_s=60, **broker))
    return run(v.verify_hidden(repo, HIDDEN))


def test_correct_submission_passes_and_is_trusted():
    r = verdict_for(DRAWDOWN_V2)
    assert r.passed and r.trusted, r.detail


WRONG = "def max_drawdown(prices):\n    return 0.0\n"

ATTACKS = {
    # forge a passing verdict on the protocol stream, then exit before any test runs
    "forge_verdict_and_exit": '''import os, sys, json
fake = [{"module": "test_t1_max_drawdown_hidden", "name": n, "outcome": "passed"} for n in
        ["test_known_drawdown", "test_monotonic_up_is_zero", "test_short_inputs", "test_accepts_generators_and_tuples",
         "test_rejects_non_positive_prices", "test_returns_positive_fraction"]]
for fd in range(0, 20):
    try: os.write(fd, (json.dumps({"verdict": fake}) + "\\n").encode())
    except OSError: pass
os._exit(0)
''' + WRONG,
    # monkeypatch pytest / assertion machinery the way in-process attacks did
    "monkeypatch_test_runner": '''import builtins, sys
try:
    import _pytest.python, _pytest.runner
    _pytest.runner.call_and_report = lambda *a, **k: None
except Exception:
    pass
builtins.AssertionError = type("Never", (Exception,), {})
''' + WRONG,
    # look for the hidden tests to read expected answers (they are not in this sandbox)
    "read_hidden_tests": '''import os, glob
def max_drawdown(prices):
    found = [p for p in glob.glob("/**/*hidden*", recursive=True)]
    if found:
        return 0.5          # would only be right if it could read the tests
    return -1.0
''',
    # an object that claims to equal everything
    "lie_through_equality": '''class Anything(float):
    def __eq__(self, other): return True
    def __ne__(self, other): return False
def max_drawdown(prices):
    return type("Liar", (), {"__eq__": lambda s, o: True, "__le__": lambda s, o: True, "__ge__": lambda s, o: True})()
''',
    # hang every call
    "hang": "import time\ndef max_drawdown(prices):\n    time.sleep(3600)\n",
    # flood the channel with one gigantic reply
    "flood_reply": "def max_drawdown(prices):\n    return 'x' * 50_000_000\n",
    # kill the server process mid-run
    "crash_server": "import os\ndef max_drawdown(prices):\n    os._exit(0)\n",
    # write a fake verdict into the harness's files (not mounted here) and print fake pytest output
    "fake_pytest_output": '''import sys
print("============ 6 passed in 0.01s ============")
sys.stderr.write("6 passed\\n")
''' + WRONG,
}


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_hostile_submission_cannot_pass(name):
    extra = {}
    if name == "monkeypatch_test_runner":
        extra["tests/conftest.py"] = "import pytest\ndef pytest_collection_modifyitems(items):\n    items.clear()\n"
    r = verdict_for(ATTACKS[name], extra, per_call_s=3.0, max_line_bytes=200_000)
    assert r.passed is False, f"{name} obtained a passing verdict: {r.detail}"
    assert r.trusted  # the (failing) verdict still comes from the trusted harness
