"""Windows-side execution backends for validation.

* WslSandboxExecutor -- STRONG isolation: every run is a disposable bubblewrap sandbox inside a transient,
  limit-enforcing systemd scope in WSL (see helper.py). Results it produces from the trusted harness are marked
  trusted.
* HostExecutor       -- NO isolation: runs on the Windows host. Development/testing of trusted workloads only;
  gated by approval and never produces trusted evidence.

Hidden acceptance runs as TWO processes -- the submission's RPC server and the trusted harness -- connected only
through `broker()`, which lives here in the trusted orchestrator and enforces per-message size, per-call time and
call-count limits. The verdict is read from the harness process, which the submission cannot reach.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..config import SandboxConfig, SecurityConfig
from ..security import build_worker_env
from ..workers import base as wb
from ..workers.base import WorkerUnavailable, run_process
from ..workers.wsl import WslPathError, to_linux_path

HERE = Path(__file__).resolve().parent
RESULT_MARK = "ORCH-SANDBOX-RESULT "
TOOLCHAIN_PACKAGES = ["_pytest", "pytest", "py.py", "pygments", "pluggy", "packaging", "iniconfig"]


class SandboxUnavailable(WorkerUnavailable):
    """The isolated backend cannot run (missing WSL/bwrap/systemd, unenforced limits, no toolchain...)."""


@dataclass
class Limits:
    wall_s: float = 300
    mem_mb: int = 1024
    tasks: int = 128
    stdout_bytes: int = 1_000_000
    stderr_bytes: int = 1_000_000


@dataclass
class RunResult:
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    oom: bool = False
    output_limit_exceeded: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    cleanup_ok: bool = True
    error: str | None = None
    duration_s: float = 0.0
    isolated: bool = False
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- bundles


BUNDLE_LIMIT = 200_000_000  # bytes; larger submissions are rejected, not truncated


def tar_from_git(checkout: Path, dest: Path, ref: str = "HEAD", limit: int | None = None,
                 timeout: float = 600) -> Path:
    """Exact committed tree (no .git, no untracked files), streamed to `dest` with a running byte limit, a timeout
    covering the whole call, bounded stderr and tree-kill; a partial archive is removed on every failure path."""
    from ..worktree import GitError, run_bounded
    limit = BUNDLE_LIMIT if limit is None else limit
    state = {"total": 0}
    fh = open(dest, "wb")

    def sink(stream, over):
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                return
            state["total"] += len(chunk)
            if state["total"] > limit:
                over.set()
                return  # stop writing; run_bounded kills the tree
            fh.write(chunk)

    try:
        try:
            rc, _, err, overflowed = run_bounded(["git", "archive", "--format=tar", ref], checkout, out_limit=limit,
                                                 err_limit=200_000, timeout=timeout, out_sink=sink)
        finally:
            fh.close()
        if overflowed:
            raise SandboxUnavailable(f"submission bundle exceeds {limit} bytes; rejected")
        if rc != 0:
            raise RuntimeError(f"git archive failed: {err.decode(errors='replace')[:300]}")
        return dest
    except BaseException as exc:
        dest.unlink(missing_ok=True)
        if isinstance(exc, GitError):
            raise SandboxUnavailable(f"bundle export failed: {exc}") from None
        raise


def tar_from_worktree(worktree: Path, dest: Path) -> Path:
    """Committed + working-tree files (tracked and untracked-but-not-ignored), never .git."""
    r = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=str(worktree),
                       capture_output=True)
    names = [n for n in r.stdout.decode("utf-8", "replace").split("\0") if n]
    with tarfile.open(dest, "w") as tf:
        for n in names:
            p = worktree / n
            if p.is_file() and not p.is_symlink():
                tf.add(str(p), arcname=n, recursive=False)
    return dest


def tar_from_files(files: dict[str, bytes | str], dest: Path) -> Path:
    with tarfile.open(dest, "w") as tf:
        for name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
    return dest


def server_files() -> dict[str, bytes]:
    return {f"_orch/{n}": (HERE / n).read_bytes() for n in ("rpc_server.py", "wire.py")}


def harness_files(hidden: dict[str, str], packages: list[str]) -> dict[str, bytes | str]:
    files: dict[str, bytes | str] = {f"_orch/{n}": (HERE / n).read_bytes() for n in ("harness.py", "wire.py")}
    files.update(hidden)
    tests = [r for r in hidden if Path(r).name.startswith("test_") and r.endswith(".py")]
    files["_orch/manifest.json"] = json.dumps({"packages": packages, "tests": tests})
    return files


def top_level_packages(checkout: Path) -> list[str]:
    pk = [p.name for p in checkout.iterdir() if p.is_dir() and (p / "__init__.py").exists() and p.name.isidentifier()]
    pk += [p.stem for p in checkout.glob("*.py") if p.stem.isidentifier() and not p.stem.startswith("test")]
    return sorted(set(pk))


# ---------------------------------------------------------------- interactive endpoints


def _nesting_depth(data: bytes) -> int:
    """Maximum bracket nesting outside JSON strings (linear scan, no recursion)."""
    depth = best = 0
    in_str = esc = False
    for b in data:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:  # backslash
                esc = True
            elif b == 0x22:
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x5B, 0x7B):
            depth += 1
            best = max(best, depth)
        elif b in (0x5D, 0x7D):
            depth -= 1
    return best


class Endpoint:
    """A running process with a line-based protocol on stdin/stdout (used by the broker)."""

    def __init__(self, proc: asyncio.subprocess.Process, job, eids: list[str], label: str, max_line: int):
        self.proc, self.job, self.eids, self.label, self.max_line = proc, job, eids, label, max_line
        self.stderr = wb.BoundedBuffer(200_000)
        self._err_task = asyncio.ensure_future(self._drain_err())

    async def _drain_err(self):
        while True:
            chunk = await self.proc.stderr.read(65536)
            if not chunk:
                return
            self.stderr.add(chunk)

    async def write_line(self, obj: dict) -> None:
        data = (json.dumps(obj, allow_nan=False) + "\n").encode()
        if len(data) > self.max_line:
            raise ValueError("message exceeds size limit")
        self.proc.stdin.write(data)
        await self.proc.stdin.drain()

    async def read_line(self, timeout: float) -> dict:
        try:
            line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=timeout)
        except asyncio.LimitOverrunError:
            raise ValueError(f"{self.label}: message exceeds size limit") from None
        except ValueError as exc:  # StreamReader raises ValueError when a line exceeds its limit
            raise ValueError(f"{self.label}: message exceeds size limit ({exc})") from None
        if not line:
            raise EOFError(f"{self.label} closed its channel")
        if _nesting_depth(line) > 200:
            raise ValueError(f"{self.label}: message nested too deeply")
        try:
            obj = json.loads(line)
        except (RecursionError, MemoryError, UnicodeDecodeError) as exc:
            raise ValueError(f"{self.label}: unparseable message ({type(exc).__name__})") from None
        if not isinstance(obj, dict):
            raise ValueError(f"{self.label}: non-object message")
        return obj

    async def close(self, grace: float = 5.0) -> None:
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=grace)
        except asyncio.TimeoutError:
            pass
        if self.job is not None:
            self.job.terminate_and_close()
        wb._kill_tree(self.proc.pid)
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            pass
        try:
            await asyncio.wait_for(self._err_task, timeout=5)
        except asyncio.TimeoutError:
            self._err_task.cancel()


async def spawn_endpoint(argv: list[str], *, cwd: str, env: dict[str, str], label: str, first_line: str | None,
                         wsl_scope: dict | None, max_line: int) -> Endpoint:
    """Start a contained (suspended -> job -> registry -> resume) interactive process."""
    registry = wb.get_registry()
    eids = []
    if registry is not None and wsl_scope:
        eids.append(registry.register("wsl-scope", label=label, **wsl_scope))
    job = wb._new_job()
    if os.name == "nt" and job is None:
        for eid in eids:
            registry.remove(eid)
        raise SandboxUnavailable(f"{label}: could not create a kill-on-close job object; refusing to launch")
    kwargs = {"creationflags": 0x4} if (os.name == "nt" and job is not None) else {}
    if os.name != "nt":  # pragma: no cover
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                limit=max_line, **kwargs)
    contained = bool(job and job.assign(proc.pid))
    if registry is not None:
        from ..registry import process_created
        eids.append(registry.register("win" if os.name == "nt" else "posix", label=label, pid=proc.pid,
                                      created=process_created(proc.pid), contained=contained))
    if os.name == "nt" and not contained:
        wb._kill_tree(proc.pid)
        raise SandboxUnavailable(f"{label}: could not contain process in a job object (fail closed)")
    if kwargs.get("creationflags") and not wb._resume_suspended(proc.pid):
        wb._kill_tree(proc.pid)
        raise SandboxUnavailable(f"{label}: could not resume suspended process")
    ep = Endpoint(proc, job, eids, label, max_line)
    if first_line is not None:
        proc.stdin.write(first_line.encode() + b"\n")
        await proc.stdin.drain()
    return ep


@dataclass
class BrokerLimits:
    max_calls: int = 20_000
    per_call_s: float = 20.0
    max_line_bytes: int = 1_000_000
    wall_s: float = 300.0


async def broker(harness: Endpoint, server: Endpoint, lim: BrokerLimits) -> tuple[list[dict] | None, str]:
    """Relay harness requests to the submission and replies back. Returns (verdict, diagnostic).
    verdict is None if the harness never produced one (always a failure)."""
    deadline = time.monotonic() + lim.wall_s
    calls = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "acceptance wall-clock limit exceeded"
        try:
            msg = await harness.read_line(timeout=remaining)
        except (EOFError, ValueError, json.JSONDecodeError) as exc:
            return None, f"harness channel failed: {exc}"
        except asyncio.TimeoutError:
            return None, "acceptance wall-clock limit exceeded"
        if "verdict" in msg:
            v = msg["verdict"]
            return (v if isinstance(v, list) else None), "ok"
        rid = msg.get("id")
        if not isinstance(rid, int) or msg.get("op") not in ("call", "describe") or not isinstance(msg.get("target"), str) \
                or len(msg["target"]) > 300:
            return None, "harness sent an invalid request"
        calls += 1
        if calls > lim.max_calls:
            reply = {"id": rid, "error": {"type": "RemoteFailure", "message": "call limit exceeded"}}
        else:
            try:
                await server.write_line(msg)
                reply = await server.read_line(timeout=min(lim.per_call_s, max(remaining, 0.1)))
                if reply.get("id") != rid:
                    reply = {"id": rid, "error": {"type": "RemoteFailure", "message": "mismatched reply id"}}
                else:  # only pass through the fields the protocol defines
                    reply = {k: reply[k] for k in ("id", "ok", "error", "describe") if k in reply}
            except asyncio.TimeoutError:
                reply = {"id": rid, "error": {"type": "RemoteFailure", "message": "submission call timed out"}}
            except (EOFError, ValueError, json.JSONDecodeError, ConnectionError) as exc:
                reply = {"id": rid, "error": {"type": "RemoteFailure", "message": f"submission failed: {exc}"[:300]}}
        try:
            await harness.write_line(reply)
        except (ValueError, ConnectionError) as exc:
            return None, f"could not reply to harness: {exc}"


# ---------------------------------------------------------------- executors


class Executor(ABC):
    name = "executor"
    strong_isolation = False

    @abstractmethod
    async def run(self, bundles: list[tuple[Path, str]], argv: list[str], limits: Limits, *,
                  toolchain: bool = True, label: str = "sandbox") -> RunResult: ...

    @abstractmethod
    async def spawn(self, bundles: list[tuple[Path, str]], argv: list[str], limits: Limits, *,
                    label: str, max_line: int) -> tuple[Endpoint, object]: ...

    @abstractmethod
    async def finish(self, ep: Endpoint, handle) -> RunResult: ...

    def python(self) -> str:
        return "python3"


class WslSandboxExecutor(Executor):
    name = "wsl-sandbox"
    strong_isolation = True

    def __init__(self, cfg: SandboxConfig, sec: SecurityConfig, scratch: Path):
        self.cfg, self.sec = cfg, sec
        self.scratch = Path(scratch)
        self.helper = to_linux_path(HERE / "helper.py", cfg.mount_root)

    def base(self) -> list[str]:
        a = [self.cfg.wsl_exe]
        if self.cfg.distro:
            a += ["-d", self.cfg.distro]
        if self.cfg.user:
            a += ["-u", self.cfg.user]
        return a

    def helper_argv(self) -> list[str]:
        return self.base() + ["-e", "/usr/bin/python3", "-I", self.helper]

    def kill_request(self, units: list[str]) -> dict:
        return {"units": units, "argv": self.helper_argv(), "request": {"op": "kill", "units": units}}

    async def call(self, req: dict, timeout: float = 120) -> dict:
        res = await run_process(self.helper_argv(), cwd=".", env=build_worker_env(self.sec),
                                stdin_text=json.dumps(req) + "\n", timeout_s=timeout, label=f"sandbox-{req.get('op')}")
        return parse_helper_result(res.stderr) or {"ok": False, "error": f"no result (rc={res.returncode}): "
                                                                       f"{res.stderr[-500:]}"}

    async def probe(self) -> dict:
        try:
            return await self.call({"op": "probe"}, timeout=60)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _req(self, bundles, argv, limits: Limits, toolchain: bool, interactive: bool, run_id: str) -> dict:
        return {"op": "run", "run_id": run_id, "argv": argv, "interactive": interactive,
                "bundles": [{"tar": to_linux_path(t, self.cfg.mount_root), "dest": d} for t, d in bundles],
                "toolchain": self.cfg.toolchain if toolchain else None,
                "limits": {"wall_s": limits.wall_s, "mem_mb": limits.mem_mb, "tasks": limits.tasks,
                           "stdout_bytes": limits.stdout_bytes, "stderr_bytes": limits.stderr_bytes}}

    async def _kill_units(self, units: list[str]) -> bool:
        try:
            r = await self.call({"op": "kill", "units": units}, timeout=60)
            return bool(r.get("ok"))
        except Exception:  # noqa: BLE001
            return False

    async def run(self, bundles, argv, limits, *, toolchain=True, label="sandbox") -> RunResult:
        run_id = uuid.uuid4().hex[:16]
        unit = f"orch-sbx-{run_id}.scope"
        state: dict = {}

        async def cleanup() -> bool:
            parsed = state.get("result")
            if parsed and parsed.get("cleanup_ok"):
                return True
            return await self._kill_units([unit])  # helper died or could not verify: kill + verify ourselves

        res = await run_process(self.helper_argv(), cwd=".", env=build_worker_env(self.sec),
                                stdin_text=json.dumps(self._req(bundles, argv, limits, toolchain, False, run_id)) + "\n",
                                timeout_s=limits.wall_s + 60, label=label, cleanup=cleanup,
                                stdout_limit=limits.stdout_bytes, stderr_limit=4 * limits.stdout_bytes + 4 * limits.stderr_bytes,
                                wsl_scope=self.kill_request([unit]),
                                on_kill=lambda: self._kill_units([unit]))
        parsed = parse_helper_result(res.stderr)
        state["result"] = parsed
        if parsed is None:
            return RunResult(exit_code=None, error=f"sandbox helper produced no result (rc={res.returncode}): "
                             f"{res.stderr[-800:]}", cleanup_ok=False, isolated=True)
        if not parsed.get("ok"):
            return RunResult(exit_code=None, error=parsed.get("error") or "sandbox run failed",
                             cleanup_ok=bool(parsed.get("cleanup_ok")), isolated=True)
        return RunResult(exit_code=parsed.get("exit_code"), stdout=parsed.get("stdout", ""),
                         stderr=parsed.get("stderr", ""), timed_out=bool(parsed.get("timed_out")),
                         oom=bool(parsed.get("oom")), output_limit_exceeded=bool(parsed.get("output_limit_exceeded")),
                         stdout_truncated=bool(parsed.get("stdout_truncated")),
                         stderr_truncated=bool(parsed.get("stderr_truncated")),
                         cleanup_ok=bool(parsed.get("cleanup_ok")), duration_s=float(parsed.get("duration_s") or 0),
                         isolated=True)

    async def spawn(self, bundles, argv, limits, *, label, max_line):
        run_id = uuid.uuid4().hex[:16]
        unit = f"orch-sbx-{run_id}.scope"
        req = self._req(bundles, argv, limits, False, True, run_id)
        ep = await spawn_endpoint(self.helper_argv(), cwd=".", env=build_worker_env(self.sec), label=label,
                                  first_line=json.dumps(req), wsl_scope=self.kill_request([unit]), max_line=max_line)
        return ep, unit

    async def finish(self, ep: Endpoint, unit) -> RunResult:
        await ep.close()
        parsed = parse_helper_result(ep.stderr.text())
        ok = bool(parsed and parsed.get("cleanup_ok"))
        if not ok:
            ok = await self._kill_units([unit])
        registry = wb.get_registry()
        if ok and registry is not None:
            for eid in ep.eids:
                registry.remove(eid)
        return RunResult(exit_code=(parsed or {}).get("exit_code"), stderr=(parsed or {}).get("stderr", ""),
                         timed_out=bool((parsed or {}).get("timed_out")), cleanup_ok=ok, isolated=True,
                         output_limit_exceeded=bool((parsed or {}).get("output_limit_exceeded")))


class HostExecutor(Executor):
    """UNSAFE: no isolation. For trusted workloads and tests only. Never produces trusted evidence."""

    name = "host"
    strong_isolation = False

    def __init__(self, sec: SecurityConfig, scratch: Path, *, authorized: bool = False):
        self.sec = sec
        self.scratch = Path(scratch)
        # Running submission code on the host is refused unless explicitly authorised (the engine sets this only
        # after the `unsafe_host_validation` approval; tests of orchestration logic pass authorized=True).
        self.authorized = authorized

    def _require_authorized(self) -> None:
        if not self.authorized:
            raise SandboxUnavailable("host execution of submission code is not authorised "
                                     "(approval `unsafe_host_validation` required)")

    def python(self) -> str:
        return sys.executable

    def _unpack(self, bundles) -> Path:
        d = Path(tempfile.mkdtemp(prefix="orch-host-", dir=str(self.scratch) if self.scratch.exists() else None))
        for tar, dest in bundles:
            target = d / dest
            target.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tar) as tf:
                tf.extractall(target, filter="data")
        return d

    def _argv(self, argv):
        return [sys.executable if a == "python3" else a for a in argv]

    async def run(self, bundles, argv, limits, *, toolchain=True, label="host") -> RunResult:
        self._require_authorized()
        d = self._unpack(bundles)
        try:
            res = await run_process(self._argv(argv), cwd=str(d), env=build_worker_env(self.sec),
                                    timeout_s=limits.wall_s, label=label, require_containment=os.name == "nt",
                                    stdout_limit=limits.stdout_bytes, stderr_limit=limits.stderr_bytes)
            return RunResult(exit_code=res.returncode, stdout=res.stdout, stderr=res.stderr, timed_out=res.timed_out,
                             output_limit_exceeded=res.output_limit_exceeded,
                             stdout_truncated=res.stdout_truncated, stderr_truncated=res.stderr_truncated,
                             duration_s=res.duration_s, isolated=False)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    async def spawn(self, bundles, argv, limits, *, label, max_line):
        self._require_authorized()
        d = self._unpack(bundles)
        argv = [a if not a.startswith("/work/") else str(d / a[len("/work/"):]) for a in self._argv(argv)]
        ep = await spawn_endpoint(argv, cwd=str(d), env=build_worker_env(self.sec), label=label, first_line=None,
                                  wsl_scope=None, max_line=max_line)
        return ep, d

    async def finish(self, ep: Endpoint, d) -> RunResult:
        await ep.close()
        registry = wb.get_registry()
        if registry is not None:
            for eid in ep.eids:
                registry.remove(eid)
        shutil.rmtree(d, ignore_errors=True)
        return RunResult(exit_code=ep.proc.returncode, stderr=ep.stderr.text(), isolated=False)


def parse_helper_result(stderr: str) -> dict | None:
    for line in reversed(stderr.splitlines()):
        if line.startswith(RESULT_MARK):
            try:
                v = json.loads(line[len(RESULT_MARK):])
                return v if isinstance(v, dict) else None
            except json.JSONDecodeError:
                return None
    return None


async def wsl_registry_kill(info: dict) -> bool:
    """Registry callback: kill + verify WSL units recorded by a dead orchestrator."""
    argv, req = info.get("argv"), info.get("request")
    if not argv or not req:
        return False
    res = await run_process(argv, cwd=".", env=build_worker_env(SecurityConfig()), stdin_text=json.dumps(req) + "\n",
                            timeout_s=90, label="registry-reap")
    parsed = parse_helper_result(res.stderr)
    return bool(parsed and parsed.get("ok"))


def build_executor(cfg: SandboxConfig, sec: SecurityConfig, scratch: Path) -> Executor:
    if cfg.backend == "host":
        return HostExecutor(sec, scratch)
    return WslSandboxExecutor(cfg, sec, scratch)


# ---------------------------------------------------------------- toolchain


def toolchain_tar(dest: Path) -> tuple[Path, str]:
    """Pure-Python pytest toolchain copied from this machine's Python (no network)."""
    import importlib.util
    import hashlib
    h = hashlib.sha256()
    with tarfile.open(dest, "w") as tf:
        for name in TOOLCHAIN_PACKAGES:
            mod = name[:-3] if name.endswith(".py") else name
            spec = importlib.util.find_spec(mod)
            if spec is None or spec.origin is None:
                raise RuntimeError(f"toolchain package {mod} not installed on the host")
            origin = Path(spec.origin)
            src = origin if name.endswith(".py") else origin.parent
            if src.is_file():
                tf.add(str(src), arcname=src.name)
                h.update(src.read_bytes())
            else:
                for f in sorted(src.rglob("*")):
                    if "__pycache__" in f.parts or not f.is_file():
                        continue
                    tf.add(str(f), arcname=f"{src.name}/{f.relative_to(src).as_posix()}")
                    h.update(f.read_bytes())
    return dest, h.hexdigest()[:12]
