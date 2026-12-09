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
    assert a[g + 1:g + 4] == [f"{HOME}/.codex-orch", "0:0", f"{HOME}/.codex"] and a[g + 4] == WSL.executable
    tmpfs = [ns[k + 1] for k, x in enumerate(ns) if x == "--tmpfs"]
    assert {"/home", "/root", HOME} <= set(tmpfs)  # every home hidden, not only the configured one


def _req(tmp_path, wt):
    from orchestrator.models import WorkerRequest, WorkerRole
    return (WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p", workdir=str(wt)),
            str(tmp_path.resolve() / "x" / "last.txt"))


@pytest.mark.parametrize("drift", [
    "replace_wsl_isolation_off",    # F3-1a reproduction: only the isolation flag changes after preflight
    "mutate_isolation_in_place",    # same object mutated (worker and runtime share it)
    "replace_codex_home", "replace_executable", "replace_distro", "replace_user",
    "drop_disabled_features", "replace_model", "runtime_home_override", "no_preflight"])
def test_launch_refuses_any_drift_from_verified_config(tmp_path, drift):
    w, wt, _ = _argv(tmp_path)
    req, last = _req(tmp_path, wt)
    d = WSL.model_dump()
    if drift == "replace_wsl_isolation_off":
        w.cfg.wsl = WslConfig(**{**d, "isolate_filesystem": False})
    elif drift == "mutate_isolation_in_place":
        w.cfg.wsl.isolate_filesystem = False
    elif drift == "replace_codex_home":
        w.cfg.wsl = WslConfig(**{**d, "codex_home": f"{HOME}/.other"})
    elif drift == "replace_executable":
        w.cfg.wsl = WslConfig(**{**d, "executable": "/tmp/evil"})
    elif drift == "replace_distro":
        w.wsl.cfg = WslConfig(**{**d, "distro": "Other"})  # runtime object replaced, worker cfg unchanged
    elif drift == "replace_user":
        w.cfg.wsl = WslConfig(**{**d, "user": "root"})
    elif drift == "drop_disabled_features":
        w.cfg.disabled_features = []
    elif drift == "replace_model":
        w.cfg.model = "other"
    elif drift == "runtime_home_override":
        w.wsl.resolved_home = "/srv/fakehome"  # exported HOME no longer the verified account home
    else:
        w._verified = None
    with pytest.raises(WorkerUnavailable, match="not the verified one"):
        w.build_wsl_argv(req, last, None, None)


def test_guard_refuses_visible_interactive_home(tmp_path):
    """The in-namespace guard also fails closed if the interactive directory is visible (masking broken)."""
    from orchestrator.workers.codex import CODEX_HOME_GUARD
    if not _available():
        pytest.skip("WSL not available")
    e = ["wsl.exe", "-d", "Ubuntu", "-u", "boss1000", "-e"]  # -e passes argv verbatim (as production does)
    devino = subprocess.run(e + ["stat", "-c", "%d:%i", "/tmp"], capture_output=True, text=True, timeout=60).stdout.strip()
    ok = subprocess.run(e + ["sh", "-c", CODEX_HOME_GUARD, "guard", "/tmp", devino, "/nonexistent-x", "echo", "RAN"],
                        capture_output=True, text=True, timeout=60)
    assert "RAN" in ok.stdout, ok.stderr  # control: correct inode, interactive dir absent -> runs
    r = subprocess.run(e + ["sh", "-c", CODEX_HOME_GUARD, "guard", "/tmp", devino, "/etc", "echo", "RAN"],
                       capture_output=True, text=True, timeout=60)
    assert "RAN" not in r.stdout and "interactive Codex home visible" in r.stderr, (r.stdout, r.stderr)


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
        assert ok and w._verified.cfg.wsl.codex_home == f"{base}/real" and w._verified.account_home == HOME, info
        # F3-1b reproduction: a configured HOME that is not the passwd account home is refused at verification.
        w2 = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=WslConfig(**{**WSL.model_dump(),
                         "codex_home": f"{base}/real", "home": f"{base}/fakehome"})), SecurityConfig())
        ok, info = run(w2.verify_codex_home())
        assert not ok and "account home" in info and w2._verified is None, info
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




def test_native_worker_relabelled_as_wsl_is_refused(repo, cfg, tmp_path):
    """A worker constructed for the native runtime has no namespace; relabelling its config must not pass
    preflight, and its run() must refuse instead of launching unisolated."""
    now = datetime.now(timezone.utc).isoformat()
    cfg.zero_spend.claude_overage_disabled_at = cfg.zero_spend.codex_overage_disabled_at = now
    cfg.sandbox.backend, cfg.sandbox.require_strong_isolation = "wsl-sandbox", True
    w = CodexWorker(CodexWorkerConfig(runtime="native", wsl=WSL.model_copy(deep=True)), SecurityConfig())
    w.cfg.runtime = "wsl"
    o = Orchestrator(repo, cfg, {"codex": w}, echo=None)
    with pytest.raises(WorkerUnavailable, match="isolation"):
        run(o._worker_preflight("codex"))
    from orchestrator.models import WorkerRequest, WorkerRole
    with pytest.raises(WorkerUnavailable, match="runtime changed"):
        run(w.run(WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p",
                                workdir=str(tmp_path))))
