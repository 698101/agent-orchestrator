"""Codex worker exposure: account connectors/plugins switched off, and an outer mount namespace that hides
Windows drives, the Linux home (except ~/.codex), /run and /tmp. Live probe uses the REAL namespace."""

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from orchestrator.config import CodexWorkerConfig, SecurityConfig, WslConfig, load_config
from orchestrator.models import WorkerRequest, WorkerRole
from orchestrator.workers.codex import CodexWorker

from .test_sandbox_security import _available

WSL = WslConfig(distro="Ubuntu", user="boss1000", executable="/home/boss1000/.local/bin/codex",
                codex_home="/home/boss1000/.codex-orch")


def _worktree(tmp_path: Path) -> Path:
    repo, wt = tmp_path / "r", tmp_path / "wt"
    repo.mkdir()
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false"]
    subprocess.run(g + ["init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run(g + ["add", "-A"], cwd=repo, check=True)
    subprocess.run(g + ["commit", "-qm", "i"], cwd=repo, check=True)
    subprocess.run(g + ["worktree", "add", "-q", "-b", "t", str(wt)], cwd=repo, check=True)
    return wt.resolve()


def pin(w, devino="0:0", home="/home/boss1000"):
    """Offline stand-in for a successful preflight: pins a frozen copy of the CURRENT worker config."""
    from orchestrator.workers.codex import VerifiedLaunch
    w._verified = VerifiedLaunch(w.cfg.model_copy(deep=True), home, devino)
    return w


def _argv(tmp_path, wsl=WSL, verify=False):
    w = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=wsl.model_copy(deep=True)), SecurityConfig())  # own copy
    if verify:  # real WSL check of isolation, account home and the dedicated home (pins config + dev:inode)
        from .conftest import run
        ok, info = run(w.verify_codex_home())
        assert ok, info
    else:
        pin(w)
    wt = _worktree(tmp_path)
    req = WorkerRequest(task_id="t", attempt=1, role=WorkerRole.IMPLEMENT, prompt="p", workdir=str(wt))
    (tmp_path / "x").mkdir(exist_ok=True)  # the per-run message exchange dir (always exists in real runs)
    return w, wt, w.build_wsl_argv(req, str(tmp_path.resolve() / "x" / "last.txt"), None, None,
                                   scope_unit="orch-wrk-test0001.scope")


@pytest.mark.skipif(os.name != "nt", reason="asserts Windows-to-WSL /mnt/<drive> path translation; fixtures live under /tmp on Linux")
def test_codex_argv_disables_connectors_and_isolates_filesystem(tmp_path):
    w, wt, a = _argv(tmp_path)
    i = a.index("/home/boss1000/.local/bin/codex")
    assert a[i + 1] == "exec" and ["--disable", "apps"] == a[i + 2:i + 4]
    for f in ("plugins", "memories", "computer_use", "browser_use", "hooks"):
        assert f in a[i:]
    b = a.index("bwrap")
    ns = a[b:i]
    assert ns[ns.index("--ro-bind") + 1:ns.index("--ro-bind") + 3] == ["/", "/"]
    for hidden in ("/mnt", "/run", "/tmp", "/home", "/root", "/home/boss1000"):
        assert hidden in [ns[k + 1] for k, x in enumerate(ns) if x == "--tmpfs"]
    rw = [ns[k + 1] for k, x in enumerate(ns) if x == "--bind"]
    assert w.wsl.linux(wt) in rw and "/home/boss1000/.codex-orch" in rw and "/home/boss1000/.codex" not in rw
    assert all(p.startswith(("/mnt/c/", "/home/boss1000/.codex-orch")) for p in rw)
    assert "--unshare-net" not in ns  # Codex must reach its API


def test_isolation_cannot_be_disabled(tmp_path):
    """Filesystem isolation is mandatory for orchestrated Codex: neither preflight nor launch accepts it off."""
    from orchestrator.workers.base import WorkerUnavailable
    from .conftest import run
    off = WslConfig(**{**WSL.model_dump(), "isolate_filesystem": False})
    with pytest.raises(WorkerUnavailable, match="not the verified one"):
        _argv(tmp_path, off)  # even with a pinned snapshot of the off config
    w = CodexWorker(CodexWorkerConfig(runtime="wsl", wsl=off), SecurityConfig())
    ok, info = run(w.verify_codex_home())
    assert not ok and "mandatory" in info and w._verified is None


@pytest.mark.skipif(not _available(), reason="WSL not available")
def test_codex_namespace_hides_credentials_and_host_files(tmp_path):
    w, wt, a = _argv(tmp_path, verify=True)
    i = a.index("/home/boss1000/.local/bin/codex")
    lw = w.wsl.linux(wt)
    secret = [
        "/mnt/c/Users/bossb/.claude/.credentials.json", "/mnt/c/Users/bossb/agent-orchestrator/local.toml",
        "/mnt/c/Windows", "/mnt/c/Users/bossb/AppData/Roaming", "/home/boss1000/.ssh", "/home/boss1000/.aws",
        "/home/boss1000/.bash_history", "/home/boss1000/.codex", "/home/boss1000/.cache/orch", "/run/user/1000/bus", "/run/WSL",
    ]
    probe = ("for p in " + " ".join(secret) + "; do [ -e $p ] && echo VISIBLE:$p; done; "
             f"[ -r /home/boss1000/.codex-orch/auth.json ] && echo LOGIN_OK; touch {lw}/probe && echo WT_RW; "
             "getent hosts api.openai.com >/dev/null && echo DNS_OK; echo DONE")
    r = subprocess.run(a[:i] + ["sh", "-c", probe], capture_output=True, text=True, timeout=120)
    assert "DONE" in r.stdout, r.stderr
    assert "VISIBLE" not in r.stdout, r.stdout
    assert "LOGIN_OK" in r.stdout and "WT_RW" in r.stdout and "DNS_OK" in r.stdout
