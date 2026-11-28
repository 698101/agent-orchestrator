import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator.config import OrchestratorConfig  # noqa: E402
from orchestrator.demo import prepare_sample_repo  # noqa: E402
from orchestrator.factory import load_scenario  # noqa: E402

SCENARIO = ROOT / "examples" / "scenario_pricestats.json"


@pytest.fixture
def repo(tmp_path):
    return prepare_sample_repo(tmp_path)


@pytest.fixture
def scenario():
    return load_scenario(SCENARIO)


@pytest.fixture
def cfg():
    c = OrchestratorConfig()
    c.workers.claude.enabled = False
    c.workers.codex.enabled = False
    c.security.protected_globs.append("tests/acceptance_hidden/**")
    c.supervisor.kind = "mock"
    return c


def run(coro):
    return asyncio.run(coro)
