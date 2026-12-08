"""F3: orchestrated Codex runs use a dedicated CODEX_HOME; the interactive ~/.codex (personal sessions and history)
is never mounted. No Codex process or inference is started: live checks run `sh` in the REAL namespace."""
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
LIVE = pytest.mark.skipif(not _available(), reason="WSL not available")
SH = ["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "--"]


@pytest.mark.parametrize("path,ok", [
    (None, False), ("", False), (f"{HOME}/.codex", False), (f"{HOME}/.codex/", False), ("relative/dir", False),
    (HOME, False), (f"{HOME}/x/../.codex", False), (r"C:\Users\x", False), (f"{HOME}/.codex/.", False),
    (f"{HOME}/.codex/sub", False), (f"{HOME}/./.codex-orch", False), (f"/{HOME}/.codex-orch", False),
    (f"{HOME}//.codex-orch", False), (f"{HOME}/.codex-orch/", False), (f"{HOME}/.codex-orch/..", False),
    (f"{HOME}/.codex-orch", True), (f"{HOME}/.cache/orch/codex", True)])
def test_dedicated_codex_home_rule(path, ok):
    assert dedicated_codex_home(path) is ok


def test_argv_mounts_only_the_dedicated_home(tmp_path):
    w, wt, a = _argv(tmp_path)
    ns = a[a.index("bwrap"):a.index(WSL.executable)]
    rw = [ns[k + 1] for k, x in enumerate(ns) if x == "--bind"]
    ro = [ns[k + 1] for k, x in enumerate(ns) if x == "--ro-bind"]
    assert f"{HOME}/.codex-orch" in rw
    assert not any(p == f"{HOME}/.codex" or p.startswith(f"{HOME}/.codex/") for p in rw + ro)
    assert f"CODEX_HOME={HOME}/.codex-orch" in a
    g = a.index("codex-home-guard")  # inode guard runs inside the namespace, right before codex
    assert a[g + 1:g + 3] == [f"{HOME}/.codex-orch", "0:0"] and a[g + 3] == WSL.executable


def test_launch_refuses_unverified_or_replaced_home(tmp_path):
    w, wt, a = _argv(tmp_path)
    from orchestrator.models import WorkerRequest, WorkerRole
    req = WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p", workdir=str(wt))
    last = str(tmp_path.resolve() / "x" / "last.txt")
    w.cfg.wsl = WslConfig(**{**WSL.model_dump(), "codex_home": f"{HOME}/.other"})  # replaced after preflight
    with pytest.raises(WorkerUnavailable, match="not verified"):
        w.build_wsl_argv(req, last, None, None)
    w.cfg.wsl = WSL
    w._verified_home = None  # failed/never-run preflight: no fallback to ~/.codex
    with pytest.raises(WorkerUnavailable, match="not verified"):
        w.build_wsl_argv(req, last, None, None)


def test_engine_refuses_real_codex_without_dedicated_home(repo, cfg):
    now = datetime.now(timezone.utc).isoformat()
    cfg.zero_spend.claude_overage_disabled_at = cfg.zero_spend.codex_overage_disabled_at = now
    cfg.sandbox.backend, cfg.sandbox.require_strong_isolation = "wsl-sandbox", True
    worker = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=WslConfig(**{**WSL.model_dump(), "codex_home": None})),
                         SecurityConfig())
    o = Orchestrator(repo, cfg, {"codex": worker}, echo=None)
    with pytest.raises(WorkerUnavailable, match="dedicated CODEX_HOME"):
        run(o._worker_preflight("codex"))


def _verify(path):
    w = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=WslConfig(**{**WSL.model_dump(), "codex_home": path})),
                    SecurityConfig())
    return run(w.verify_codex_home()), w


@LIVE
def test_live_verification_rejects_aliases_of_interactive_home():
    base = f"{HOME}/.cache/orch-f3-{uuid.uuid4().hex[:8]}"
    subprocess.run(SH + ["sh", "-c", f"mkdir -p -m 700 {base}/real && ln -s {HOME}/.codex {base}/alias && "
                         f"ln -s {base}/real {base}/link"], check=True, timeout=60)
    try:
        (ok, info), _ = _verify(f"{base}/alias")  # symlink to the interactive home
        assert not ok and "real directory" in info
        (ok, info), _ = _verify(f"{base}/link")  # symlink to an otherwise acceptable directory
        assert not ok
        (ok, info), _ = _verify(f"{base}/missing")
        assert not ok
        (ok, info), w = _verify(f"{base}/real")
        assert ok and w._verified_home[0] == f"{base}/real", info
    finally:
        subprocess.run(SH + ["rm", "-rf", base], timeout=60)


@LIVE
def test_live_namespace_hides_interactive_home_and_guards_inode(tmp_path):
    dedicated = f"{HOME}/.cache/orch-f3-{uuid.uuid4().hex[:8]}"
    subprocess.run(SH + ["mkdir", "-p", "-m", "700", dedicated], check=True, timeout=60)
    try:
        w, wt, a = _argv(tmp_path, WslConfig(**{**WSL.model_dump(), "codex_home": dedicated}), verify=True)
        i = a.index(WSL.executable)
        probe = (f'[ -e {HOME}/.codex ] && echo VISIBLE_INTERACTIVE; '
                 f'[ "$CODEX_HOME" = {dedicated} ] && echo ENV_OK; '
                 f'touch {dedicated}/probe && echo DEDICATED_RW; echo DONE')
        r = subprocess.run(a[:i] + ["sh", "-c", probe], capture_output=True, text=True, timeout=120)
        assert "DONE" in r.stdout, r.stderr
        assert "VISIBLE_INTERACTIVE" not in r.stdout
        assert "ENV_OK" in r.stdout and "DEDICATED_RW" in r.stdout, r.stdout
        # Swap the directory after verification (same path, different inode): the in-namespace guard refuses.
        subprocess.run(SH + ["sh", "-c", f"mv {dedicated} {dedicated}.old && mkdir -m 700 {dedicated}"], check=True, timeout=60)
        r = subprocess.run(a[:i] + ["sh", "-c", "echo RAN"], capture_output=True, text=True, timeout=120)
        assert "RAN" not in r.stdout and "changed since verification" in r.stderr, (r.stdout, r.stderr)
    finally:
        subprocess.run(SH + ["rm", "-rf", dedicated, dedicated + ".old"], timeout=60)


