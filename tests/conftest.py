import asyncio
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.config import OrchestratorConfig  # noqa: E402
from orchestrator.demo import prepare_sample_repo  # noqa: E402
from orchestrator.factory import load_scenario  # noqa: E402

SCENARIO = ROOT / "examples" / "scenario_pricestats.json"


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path_factory, monkeypatch):
    """Each test gets its own global process registry (never the user's real one)."""
    monkeypatch.setenv("ORCH_REGISTRY_DIR", str(tmp_path_factory.mktemp("registry")))
    yield
    from orchestrator.workers import base
    base.set_registry(None)


@pytest.fixture
def repo(tmp_path):
    return prepare_sample_repo(tmp_path)


@pytest.fixture
def scenario():
    return load_scenario(SCENARIO)


@pytest.fixture
def cfg():
    """Orchestration-logic tests: fake workers on the (gated, unisolated) host backend.

    Containment and trusted-verdict properties are tested separately against the REAL sandbox
    (tests/test_sandbox_security.py, tests/test_release_e2e.py), never with this fixture."""
    c = OrchestratorConfig()
    c.workers.claude.enabled = False
    c.workers.codex.enabled = False
    c.security.protected_globs.append("tests/acceptance_hidden/**")
    c.supervisor.kind = "mock"
    c.supervisor.routine_local_decisions = False  # these tests exercise the supervisor path explicitly
    c.sandbox.backend = "host"
    c.sandbox.require_strong_isolation = False
    c.approvals.policy["unsafe_host_validation"] = "auto"
    return c


def run(coro):
    return asyncio.run(coro)
