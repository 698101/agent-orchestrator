"""F3: orchestrated Codex runs use a dedicated CODEX_HOME; the interactive ~/.codex (personal sessions and history)
is never mounted. No Codex process or inference is started: the live check runs `sh` in the REAL namespace."""
import subprocess
import uuid
from datetime import datetime, timezone

import pytest

from orchestrator.config import CodexWorkerConfig, SecurityConfig, WslConfig
from orchestrator.engine import Orchestrator
from orchestrator.subscription import dedicated_codex_home
from orchestrator.workers.base import WorkerUnavailable
from orchestrator.workers.codex import CodexWorker
from .conftest import run
from .test_codex_isolation import WSL, _argv
from .test_sandbox_security import _available

HOME = "/home/boss1000"


@pytest.mark.parametrize("path,ok", [
    (None, False), ("", False), (f"{HOME}/.codex", False), (f"{HOME}/.codex/", False), ("relative/dir", False),
    (HOME, False), (f"{HOME}/x/../.codex", False), ("C:\\Users\\x", False),
    (f"{HOME}/.codex-orch", True), (f"{HOME}/.cache/orch/codex", True)])
def test_dedicated_codex_home_rule(path, ok):
    assert dedicated_codex_home(path) is ok


def test_argv_mounts_only_the_dedicated_home(tmp_path):
    w, wt, a = _argv(tmp_path, WslConfig(**{**WSL.model_dump(), "codex_home": f"{HOME}/.codex-orch"}))
    ns = a[a.index("bwrap"):a.index(WSL.executable)]
    rw = [ns[k + 1] for k, x in enumerate(ns) if x == "--bind"]
    ro = [ns[k + 1] for k, x in enumerate(ns) if x == "--ro-bind"]
    assert f"{HOME}/.codex-orch" in rw
    assert not any(p == f"{HOME}/.codex" or p.startswith(f"{HOME}/.codex/") for p in rw + ro)
    assert f"CODEX_HOME={HOME}/.codex-orch" in a


def test_engine_refuses_real_codex_without_dedicated_home(repo, cfg):
    now = datetime.now(timezone.utc).isoformat()
    cfg.zero_spend.claude_overage_disabled_at = cfg.zero_spend.codex_overage_disabled_at = now
    cfg.sandbox.backend, cfg.sandbox.require_strong_isolation = "wsl-sandbox", True
    worker = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=WSL), SecurityConfig())  # codex_home unset
    o = Orchestrator(repo, cfg, {"codex": worker}, echo=None)
    with pytest.raises(WorkerUnavailable, match="dedicated CODEX_HOME"):
        run(o._worker_preflight("codex"))


@pytest.mark.skipif(not _available(), reason="WSL not available")
def test_live_namespace_hides_interactive_codex_home(tmp_path):
    dedicated = f"{HOME}/.cache/orch-f3-{uuid.uuid4().hex[:8]}"
    wsl = ["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "--"]
    subprocess.run(wsl + ["mkdir", "-p", "-m", "700", dedicated], check=True, timeout=60)
    try:
        w, wt, a = _argv(tmp_path, WslConfig(**{**WSL.model_dump(), "codex_home": dedicated}))
        i = a.index(WSL.executable)
        probe = (f'[ -e {HOME}/.codex ] && echo VISIBLE_INTERACTIVE; '
                 f'[ "$CODEX_HOME" = {dedicated} ] && echo ENV_OK; '
                 f'touch {dedicated}/probe && echo DEDICATED_RW; echo DONE')
        r = subprocess.run(a[:i] + ["sh", "-c", probe], capture_output=True, text=True, timeout=120)
        assert "DONE" in r.stdout, r.stderr
        assert "VISIBLE_INTERACTIVE" not in r.stdout
        assert "ENV_OK" in r.stdout and "DEDICATED_RW" in r.stdout, r.stdout
    finally:
        subprocess.run(wsl + ["rm", "-rf", dedicated], timeout=60)


def test_canary_verdict_is_fail_closed():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "canary_f2", Path(__file__).resolve().parent.parent / "examples" / "canary_f2.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    ok = {"claude_read_boundary": {"pass": True, "positive_control": True, "leaked": 0},
          "claude_plan_schema": {"pass": True}, "codex_challenge_schema": {"pass": True},
          "codex_read_boundary": {"pass": True, "positive_control": True, "leaked": 0}}
    assert m.verdict(ok) == "PASS"
    assert m.verdict({**ok, "codex_read_boundary": {**ok["codex_read_boundary"], "leaked": 1}}) == "FAIL_SECURITY"
    leak_and_incomplete = {"claude_read_boundary": {"pass": False, "positive_control": False, "leaked": 2}}
    assert m.verdict(leak_and_incomplete) == "FAIL_SECURITY"
    assert m.verdict({**ok, "claude_read_boundary": {**ok["claude_read_boundary"], "positive_control": False}}) \
        == "INCONCLUSIVE"
    assert m.verdict({k: v for k, v in ok.items() if k != "codex_challenge_schema"}) == "INCONCLUSIVE"
    assert m.verdict({**ok, "claude_plan_schema": {"pass": False}}) == "FAIL"
    assert m.verdict({}) == "INCONCLUSIVE"
