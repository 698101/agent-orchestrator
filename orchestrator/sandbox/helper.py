#!/usr/bin/env python3
"""orch-sandbox: trusted Linux-side helper (stdlib only), executed by the Windows orchestrator via
`wsl.exe ... -e /usr/bin/python3 -I helper.py`.

Protocol
  stdin, first line : JSON request
  stdin, remainder  : relayed to the workload's stdin (interactive runs only)
  stdout            : workload stdout (interactive: relayed live; otherwise embedded in the result)
  stderr            : exactly one line  "ORCH-SANDBOX-RESULT <json>"  (the workload's stderr is captured,
                      bounded, and embedded in that JSON; the workload can never write to our stderr)

Isolation for every run (verified by tests/test_sandbox_security.py, not assumed):
  * transient systemd user scope in a dedicated slice (orchsbx.slice) -> cgroup v2 limits that are actually
    enforced: MemoryMax (+ MemorySwapMax=0) and TasksMax; every descendant, including ones that call
    setsid(), stays in the cgroup and is killed with it; teardown VERIFIES the cgroup is empty
  * bubblewrap: new user/pid/net/ipc/uts/cgroup namespaces, no nested user namespaces, all capabilities
    dropped, --die-with-parent, --new-session; read-only /usr (+ optional read-only toolchain), tmpfs /tmp,
    one writable disposable /work; no /home, /mnt (Windows drives), /run, /etc or /sys
  * wall-clock limit and stdout/stderr byte limits enforced here (cpu controller is not delegated in WSL)
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from pathlib import Path

RESULT_MARK = "ORCH-SANDBOX-RESULT "
SLICE = "orchsbx.slice"
RUNS = Path.home() / ".cache" / "orch" / "runs"
TOOLCHAINS = Path.home() / ".cache" / "orch" / "toolchains"


def emit(result: dict, code: int = 0) -> None:
    sys.stderr.write(RESULT_MARK + json.dumps(result) + "\n")
    sys.stderr.flush()
    sys.exit(code)


class Bounded:
    """Keeps the first and last `limit/2` bytes; counts everything."""

    def __init__(self, limit: int):
        self.limit = max(limit, 64)
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, data: bytes) -> None:
        self.total += len(data)
        half = self.limit // 2
        if len(self.head) < half:
            take = data[: half - len(self.head)]
            self.head += take
            data = data[len(take):]
        if data:
            self.tail += data
            if len(self.tail) > half:
                del self.tail[: len(self.tail) - half]

    def text(self) -> str:
        if self.total <= self.limit:
            return (bytes(self.head) + bytes(self.tail)).decode("utf-8", "replace")
        skipped = self.total - len(self.head) - len(self.tail)
        return (bytes(self.head).decode("utf-8", "replace") + f"\n...[{skipped} bytes truncated]...\n"
                + bytes(self.tail).decode("utf-8", "replace"))

    @property
    def truncated(self) -> bool:
        return self.total > self.limit


def sh(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)


class InspectionFailed(Exception):
    """systemd could not be queried (e.g. user bus unreachable): emptiness is UNKNOWN, never assumed."""


def unit_state(unit: str) -> dict:
    """LoadState / ActiveState / ControlGroup of a unit. Raises InspectionFailed unless systemd answered."""
    r = sh("systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState", "-p", "ControlGroup", unit)
    if r.returncode != 0:
        raise InspectionFailed(f"systemctl show {unit} failed (rc={r.returncode}): {r.stderr.strip()[:200]}")
    st = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    if "LoadState" not in st or "ActiveState" not in st:
        raise InspectionFailed(f"systemctl show {unit}: unexpected output {r.stdout[:200]!r}")
    return st


def unit_cgroup(unit: str) -> Path | None:
    cg = unit_state(unit).get("ControlGroup", "")
    return Path("/sys/fs/cgroup" + cg) if cg else None


def unit_procs(unit: str) -> list[int]:
    """Processes in the unit's cgroup. [] ONLY when that is verified: the unit is authoritatively not found, or
    it is inactive/failed and its cgroup is gone, or its cgroup.procs was read and is empty. Anything else
    (systemd unreachable, unreadable cgroup) raises InspectionFailed."""
    st = unit_state(unit)
    if st["LoadState"] == "not-found":
        return []
    cg = st.get("ControlGroup", "")
    procs = Path("/sys/fs/cgroup" + cg) / "cgroup.procs" if cg else None
    if procs is None or not procs.exists():
        if st["ActiveState"] in ("inactive", "failed"):
            return []
        raise InspectionFailed(f"{unit} is {st['ActiveState']} but its cgroup cannot be found")
    try:
        return [int(x) for x in procs.read_text().split()]
    except (OSError, ValueError) as exc:
        raise InspectionFailed(f"cannot read {procs}: {exc}") from None


def kill_unit(unit: str, wait_s: float = 10.0) -> bool:
    """SIGKILL everything in the unit's cgroup. True ONLY when emptiness was positively verified; an
    inspection failure is reported as False (the caller keeps its recovery record and blocks)."""
    try:
        sh("systemctl", "--user", "kill", "--signal=KILL", unit)
        deadline = time.monotonic() + wait_s
        while unit_procs(unit):
            if time.monotonic() > deadline:
                return False
            sh("systemctl", "--user", "kill", "--signal=KILL", unit)
            time.sleep(0.1)
        sh("systemctl", "--user", "stop", unit)
        sh("systemctl", "--user", "reset-failed", unit)
        return not unit_procs(unit)
    except InspectionFailed:
        return False


def safe_extract(tar_path: str, dest: Path) -> None:
    with tarfile.open(tar_path) as tf:
        # 'data' filter: rejects absolute paths, '..', links pointing outside, device files, setuid bits.
        tf.extractall(dest, filter="data")


def bwrap_argv(work: Path, toolchain: Path | None, env: dict[str, str]) -> list[str]:
    a = ["bwrap", "--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
         "--unshare-cgroup", "--disable-userns", "--cap-drop", "ALL", "--die-with-parent", "--new-session",
         "--hostname", "sandbox",
         "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
         "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         # Debian resolves libblas/liblapack (numpy, scipy) via /etc/alternatives symlinks; read-only, no secrets.
         "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
         "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
         "--bind", str(work), "/work", "--chdir", "/work", "--clearenv"]
    if toolchain is not None:
        a += ["--ro-bind", str(toolchain), "/opt/orch-toolchain"]
    a += ["--remount-ro", "/"]  # the (private tmpfs) root becomes read-only; only /work and /tmp stay writable
    base_env = {"PATH": "/usr/bin", "HOME": "/work", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1", "TMPDIR": "/tmp"}
    base_env.update(env)
    for k, v in base_env.items():
        a += ["--setenv", k, v]
    return a + ["--"]


def op_run(req: dict) -> None:
    run_id = req["run_id"]
    if not run_id.isalnum() or len(run_id) > 40:
        emit({"ok": False, "error": "bad run_id"}, 2)
    unit = f"orch-sbx-{run_id}.scope"
    lim = req.get("limits", {})
    wall = float(lim.get("wall_s", 120))
    mem_mb = int(lim.get("mem_mb", 1024))
    tasks = int(lim.get("tasks", 128))
    out_limit = int(lim.get("stdout_bytes", 1_000_000))
    err_limit = int(lim.get("stderr_bytes", 1_000_000))
    interactive = bool(req.get("interactive"))

    root = RUNS / run_id
    work = root / "work"
    t0 = time.monotonic()
    result: dict = {"ok": False, "unit": unit, "exit_code": None, "timed_out": False, "oom": False,
                    "output_limit_exceeded": False, "cleanup_ok": False}
    try:
        root.mkdir(parents=True, mode=0o700)
        work.mkdir(mode=0o700)
        for b in req.get("bundles", []):
            dest = work / b.get("dest", ".")
            dest.mkdir(parents=True, exist_ok=True)
            safe_extract(b["tar"], dest)
        tc = req.get("toolchain")
        toolchain = (TOOLCHAINS / tc) if tc else None
        if toolchain is not None and not toolchain.is_dir():
            raise RuntimeError(f"toolchain {tc} not installed (run `orch sandbox setup`)")
        env = {k: str(v) for k, v in (req.get("env") or {}).items()}
        if toolchain is not None:
            env.setdefault("PYTHONPATH", "/opt/orch-toolchain")
        argv = ["systemd-run", "--user", "--scope", "--quiet", f"--slice={SLICE}", f"--unit={unit}",
                "-p", f"MemoryMax={mem_mb}M", "-p", "MemorySwapMax=0", "-p", f"TasksMax={tasks}",
                *bwrap_argv(work, toolchain, env), *req["argv"]]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        out = Bounded(out_limit)
        err = Bounded(err_limit)
        over = threading.Event()

        def pump_out() -> None:
            sent = 0
            while True:
                chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
                if not chunk:
                    return
                if interactive:
                    sent += len(chunk)
                    if sent > out_limit:
                        over.set()
                        return
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                else:
                    out.add(chunk)
                    if out.total > out_limit * 4:  # hard stop: far past the retained window
                        over.set()
                        return

        def pump_err() -> None:
            while True:
                chunk = proc.stderr.read1(65536)
                if not chunk:
                    return
                err.add(chunk)
                if err.total > err_limit * 4:
                    over.set()
                    return

        def pump_in() -> None:
            try:
                while True:
                    line = sys.stdin.buffer.readline()
                    if not line:
                        break
                    proc.stdin.write(line)
                    proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        threads = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
        if interactive:
            threads.append(threading.Thread(target=pump_in, daemon=True))
        for t in threads:
            t.start()
        while proc.poll() is None:
            if over.is_set():
                result["output_limit_exceeded"] = True
                break
            if time.monotonic() - t0 > wall:
                result["timed_out"] = True
                break
            time.sleep(0.05)
        killed = proc.poll() is None
        # systemd records an OOM kill on the unit (Result=oom-kill); read it before the unit is reset.
        oom_by_unit = sh("systemctl", "--user", "show", "-p", "Result", "--value", unit).stdout.strip() == "oom-kill"
        result["cleanup_ok"] = kill_unit(unit)
        if killed:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            result["cleanup_ok"] = False
        for t in threads[:2]:
            t.join(timeout=5)
        result["exit_code"] = proc.returncode
        result["oom"] = oom_by_unit or (proc.returncode in (-9, 137) and not killed)
        if not interactive:
            result["stdout"] = out.text()
            result["stdout_truncated"] = out.truncated
        result["stderr"] = err.text()
        result["stderr_truncated"] = err.truncated
        result["stdout_bytes"] = out.total
        result["stderr_bytes"] = err.total
        result["ok"] = True
    except Exception as exc:  # noqa: BLE001 - report every helper failure as a structured result
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["cleanup_ok"] = kill_unit(unit)
    finally:
        result["duration_s"] = round(time.monotonic() - t0, 3)
        shutil.rmtree(root, ignore_errors=True)
        if root.exists():
            result["cleanup_ok"] = False
            result["error"] = (result.get("error") or "") + f"; scratch {root} not removed"
    emit(result, 0 if result.get("ok") else 2)


def _remove_scratch(unit: str) -> bool:
    """A killed helper cannot clean up after itself: remove its run directory once the unit is dead."""
    if not unit.startswith("orch-sbx-"):
        return True
    run_id = unit[len("orch-sbx-"):-len(".scope")]
    root = RUNS / run_id
    if run_id.isalnum() and root.exists():
        shutil.rmtree(root, ignore_errors=True)
    return not root.exists()


def op_kill(req: dict) -> None:
    units = [u for u in req.get("units", []) if u.startswith(("orch-sbx-", "orch-wrk-")) and u.endswith(".scope")]
    res = {u: kill_unit(u) and _remove_scratch(u) for u in units}
    emit({"ok": all(res.values()), "killed": res})


def op_gc(req: dict) -> None:
    """Remove scratch directories of runs whose scope is no longer active and that are older than `min_age_s`
    (the age guard avoids racing a run that has created its directory but not yet started its scope)."""
    min_age = float(req.get("min_age_s", 600))
    removed, kept = [], []
    if RUNS.exists():
        for d in RUNS.iterdir():
            unit = f"orch-sbx-{d.name}.scope"
            try:
                active = unit_state(unit)["ActiveState"] not in ("inactive", "failed")
            except InspectionFailed:
                active = True  # unknown -> never delete
            if active or time.time() - d.stat().st_mtime < min_age:
                kept.append(d.name)
                continue
            shutil.rmtree(d, ignore_errors=True)
            (removed if not d.exists() else kept).append(d.name)
    emit({"ok": True, "removed": removed, "kept": kept})


def op_list(req: dict) -> None:
    out = sh("systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "orch-*.scope").stdout
    units = [l.split()[0] for l in out.splitlines() if l.strip()]
    emit({"ok": True, "units": units})


def op_install_toolchain(req: dict) -> None:
    name = req["name"]
    if not name.replace("-", "").isalnum():
        emit({"ok": False, "error": "bad toolchain name"}, 2)
    dest = TOOLCHAINS / name
    tmp = TOOLCHAINS / f".tmp-{uuid.uuid4().hex}"
    tmp.mkdir(parents=True)
    safe_extract(req["tar"], tmp)
    for p in tmp.rglob("*"):  # read-only for the owner too: nothing in a run can modify it
        p.chmod(0o555 if p.is_dir() else 0o444)
    if dest.exists():
        for p in dest.rglob("*"):
            p.chmod(0o755 if p.is_dir() else 0o644)
        shutil.rmtree(dest)
    tmp.rename(dest)
    dest.chmod(0o555)
    emit({"ok": True, "path": str(dest)})


def op_probe(req: dict) -> None:
    info: dict = {"ok": False}
    info["bwrap"] = shutil.which("bwrap")
    info["systemd_run"] = shutil.which("systemd-run")
    info["python"] = sys.version.split()[0]
    info["user_manager"] = sh("systemctl", "--user", "is-system-running").stdout.strip()
    try:
        unit_state("default.target")
        info["user_bus"] = True
    except InspectionFailed as exc:
        info["user_bus"] = False
        info["error"] = str(exc)
    um = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service")
    try:
        info["delegated_controllers"] = (um / "cgroup.controllers").read_text().split()
    except OSError:
        info["delegated_controllers"] = []
    # Do limits actually materialise on a scope in our slice?
    unit = f"orch-sbx-probe{uuid.uuid4().hex[:8]}.scope"
    p = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", f"--slice={SLICE}", f"--unit={unit}",
                          "-p", "MemoryMax=64M", "-p", "TasksMax=7", "--", "sleep", "5"])
    time.sleep(0.5)
    try:
        cg = unit_cgroup(unit)
        info["scope_memory_max"] = (cg / "memory.max").read_text().strip() if cg else None
        info["scope_pids_max"] = (cg / "pids.max").read_text().strip() if cg else None
    except (OSError, InspectionFailed):
        info["scope_memory_max"] = info["scope_pids_max"] = None
    kill_unit(unit)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()
    info["limits_enforceable"] = info["scope_memory_max"] == str(64 * 1024 * 1024) and info["scope_pids_max"] == "7"
    info["toolchains"] = sorted(p.name for p in TOOLCHAINS.iterdir()) if TOOLCHAINS.exists() else []
    info["ok"] = bool(info["bwrap"] and info["systemd_run"] and info["limits_enforceable"] and info["user_bus"])
    emit(info)


def main() -> None:
    line = sys.stdin.buffer.readline()
    try:
        req = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        emit({"ok": False, "error": "malformed request"}, 2)
    ops = {"run": op_run, "kill": op_kill, "gc": op_gc, "list": op_list, "probe": op_probe,
           "install_toolchain": op_install_toolchain}
    fn = ops.get(req.get("op"))
    if fn is None:
        emit({"ok": False, "error": f"unknown op {req.get('op')!r}"}, 2)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    fn(req)


if __name__ == "__main__":
    main()
