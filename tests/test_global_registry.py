"""Global process registry (audit S4): orphans from crashed orchestrators are cleaned up on the next run/start,
whatever state folder either orchestrator uses -- and live runs, unrelated processes and reused PIDs are never
touched. Uses real processes and a real crash (os._exit) of a separate orchestrator process."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path

import pytest

from orchestrator.config import load_config
from orchestrator.registry import ProcessRegistry, alive, process_created
from orchestrator.sandbox.backend import wsl_registry_kill
from orchestrator.workers import base

from .conftest import ROOT, run
from .test_sandbox_security import _available, wsl

CHILD = textwrap.dedent(r'''
    import asyncio, os, subprocess, sys, json, time
    sys.path.insert(0, sys.argv[1])
    from orchestrator.registry import ProcessRegistry
    from orchestrator.workers import base
    mode, out = sys.argv[2], sys.argv[3]
    reg = ProcessRegistry()
    base.set_registry(reg)
    if mode == "win-orphan":
        # a descendant that escaped every job (simulates a containment failure) -> recorded, then we crash
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        from orchestrator.registry import process_created
        reg.register("win", label="escaped", pid=p.pid, created=process_created(p.pid))
        open(out + ".tmp", "w").write(json.dumps({"pid": p.pid}))
        os.replace(out + ".tmp", out)
        os._exit(9)
    if mode in ("wsl-orphan", "wsl-active"):
        from orchestrator.config import load_config
        from orchestrator.sandbox.backend import Limits, WslSandboxExecutor, tar_from_files
        cfg = load_config(None)
        import tempfile, pathlib
        ex = WslSandboxExecutor(cfg.sandbox, cfg.security, pathlib.Path(tempfile.mkdtemp()).resolve())
        marker = sys.argv[4]
        code = ("import subprocess,time\n"
                f"subprocess.Popen(['setsid','sleep','{marker}'],start_new_session=True,"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                "time.sleep(%d)\n" % (600 if mode == "wsl-orphan" else 25))
        tar = tar_from_files({"main.py": code}, ex.scratch / "b.tar")
        async def go():
            t = asyncio.ensure_future(ex.run([(tar, ".")], ["python3", "main.py"], Limits(wall_s=900), toolchain=False))
            await asyncio.sleep(6)
            tmp = out + ".tmp"
            open(tmp, "w").write(json.dumps({"entries": [e["kind"] for e in reg.entries()]}))
            os.replace(tmp, out)
            if mode == "wsl-orphan":
                os._exit(9)          # abrupt orchestrator death while the sandbox runs
            await t
        asyncio.run(go())
''')


def spawn_child(mode: str, *extra: str) -> tuple[subprocess.Popen, Path]:
    out = Path(tempfile.mkdtemp()) / "out.json"
    script = out.parent / "child.py"
    script.write_text(CHILD)
    p = subprocess.Popen([sys.executable, str(script), str(ROOT), mode, str(out), *extra], env=dict(os.environ))
    return p, out


def wait_for(path: Path, timeout=60):
    t = time.monotonic()
    while True:
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):  # not there yet, or still being written
            if time.monotonic() - t > timeout:
                raise TimeoutError(path)
            time.sleep(0.2)


def test_windows_orphan_of_crashed_orchestrator_is_killed_from_another_state_dir(repo, cfg, scenario):
    child, out = spawn_child("win-orphan")
    info = wait_for(out)
    child.wait(timeout=30)
    orphan = info["pid"]
    created = process_created(orphan)
    assert alive(orphan, created)  # survived its orchestrator's crash
    # A *different* orchestrator, using a different state folder, starts a run: it must reap the orphan first.
    from orchestrator.engine import Orchestrator
    from orchestrator.demo import scripted_worker
    cfg.state_dir = ".orch-other"
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = o.store.create_project("x")
    assert run(o._reap_all(pid)) is True
    assert not alive(orphan, created)
    assert any("killed orphan escaped" in e["message"] for e in o.store.events(pid, ["recovery"]))
    assert ProcessRegistry().entries() == [] or all(e["owner"]["pid"] == os.getpid() for e in ProcessRegistry().entries())


@pytest.mark.skipif(not _available(), reason="isolated WSL sandbox not available")
def test_wsl_sandbox_orphan_with_setsid_escapee_is_reaped_after_crash():
    marker = f"{700 + int(uuid.uuid4().int % 10_000) / 10_000:.4f}"
    before = set(wsl("ls ~/.cache/orch/runs 2>/dev/null").split())
    child, out = spawn_child("wsl-orphan", marker)
    info = wait_for(out)
    child.wait(timeout=30)
    assert "wsl-scope" in info["entries"]
    time.sleep(1)
    survivors = wsl(f"pgrep -fc 'slee[p] {marker}' || true")
    # (whether or not WSL killed it when wsl.exe died, the registry must leave nothing behind)
    reg = ProcessRegistry()
    base.set_registry(reg)
    log = run(reg.reap(wsl_registry_kill))
    assert not any(l.startswith("KILL FAILED") for l in log), log
    assert wsl(f"pgrep -fc 'slee[p] {marker}' || true") == "0", f"escapee survived (before reap: {survivors})"
    assert wsl("systemctl --user list-units --plain --no-legend 'orch-sbx-*' | grep -c running || true") == "0"
    assert [e for e in reg.entries() if e["owner"]["pid"] == child.pid] == []
    after = set(wsl("ls ~/.cache/orch/runs 2>/dev/null").split())
    assert after <= before, f"killed helper left scratch dirs: {after - before}"  # removed by the verified kill


@pytest.mark.skipif(not _available(), reason="isolated WSL sandbox not available")
def test_live_orchestrator_runs_are_never_reaped():
    marker = f"{800 + int(uuid.uuid4().int % 10_000) / 10_000:.4f}"
    child, out = spawn_child("wsl-active", marker)
    wait_for(out)
    reg = ProcessRegistry()
    log = run(reg.reap(wsl_registry_kill))
    assert not any("orch-sbx" in l for l in log), log
    assert wsl(f"pgrep -fc 'slee[p] {marker}' || true") == "1"  # still running: its owner is alive
    assert child.wait(timeout=120) == 0  # the live run finishes normally and cleans up its own entries
    time.sleep(1)
    assert wsl(f"pgrep -fc 'slee[p] {marker}' || true") == "0"
    assert [e for e in ProcessRegistry().entries() if e["owner"]["pid"] == child.pid] == []


def test_pid_reuse_never_kills_an_unrelated_process(tmp_path):
    reg = ProcessRegistry()
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        # entry claims: owner = an exited orchestrator; child = the unrelated process's PID with a DIFFERENT
        # creation time (exactly what a recycled PID looks like)
        e = reg.register("win", label="recycled", pid=unrelated.pid, created=12345)
        data = reg.get(e)
        data["owner"] = {"pid": dead.pid, "created": 1, "token": "x"}
        (reg.entries_dir / f"{e}.json").write_text(json.dumps(data))
        log = run(reg.reap())
        assert unrelated.poll() is None, "an unrelated process was killed"
        assert any("stale" in l for l in log) and reg.get(e) is None
    finally:
        unrelated.kill()


def test_concurrent_reapers_and_corrupt_entries(tmp_path):
    reg = ProcessRegistry()
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    e = reg.register("win", label="orphan", pid=victim.pid, created=process_created(victim.pid))
    data = reg.get(e)
    data["owner"] = {"pid": 999999, "created": 1, "token": "dead"}
    (reg.entries_dir / f"{e}.json").write_text(json.dumps(data))
    (reg.entries_dir / "broken.json").write_text("{not json")

    async def both():
        return await asyncio.gather(ProcessRegistry().reap(), ProcessRegistry().reap())
    logs = run(both())
    victim.wait(timeout=10)
    assert sum("killed orphan orphan" in l for log in logs for l in log) == 1  # exactly one reaper acted
    assert (reg.entries_dir / "broken.bad").exists()  # quarantined, not silently forgotten


def test_kill_failure_keeps_entry_and_blocks_runs(repo, cfg, scenario):
    reg = ProcessRegistry()
    e = reg.register("wsl-scope", label="stuck", units=["orch-sbx-doesnotmatter.scope"],
                     argv=[sys.executable, "-c", "import sys; sys.exit(1)"], request={"op": "kill"})
    data = reg.get(e)
    data["owner"] = {"pid": 999999, "created": 1, "token": "dead"}
    (reg.entries_dir / f"{e}.json").write_text(json.dumps(data))
    from orchestrator.engine import Orchestrator
    from orchestrator.demo import scripted_worker
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = o.store.create_project("x")
    run(o.run(pid))
    row = o.store.get_project(pid)
    assert row["status"] == "worker_unavailable" and "not confirmed dead" in row["status_reason"]
    assert o.store.tasks(pid) == []  # nothing started
    assert reg.get(e) is not None
