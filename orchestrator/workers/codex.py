"""OpenAI Codex CLI worker adapter (headless `codex exec`, ChatGPT-subscription auth).

Two runtimes:
* native: the Windows codex executable.
* wsl:    a Linux codex inside WSL (see workers/wsl.py), reusing that install's
          existing ChatGPT login. Workspace paths are translated to /mnt/<drive>/...
"""

from __future__ import annotations

import json
from dataclasses import dataclass
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from ..config import CodexWorkerConfig, SecurityConfig
from ..models import TokenUsage, WorkerRequest, WorkerResult, WorkerRole
from ..security import build_worker_env, sanitize_output
from .base import AUTH_RE, RATE_LIMIT_RE, Worker, WorkerUnavailable, run_process
from .wsl import WslPathError, WslRuntime, git_env_for_worktree

# F3: verify the dedicated CODEX_HOME inside WSL. The account home comes from the passwd database (never from a
# configurable HOME) and must equal the HOME the worker exports. Prints ACCOUNT_HOME and DEVINO=<dev:inode> only for
# a real, canonical, user-owned directory that is not inside, does not contain and is not the same inode as the
# account's interactive <account home>/.codex.
CODEX_HOME_PROBE = (
    'a=$(getent passwd "$(id -un)" | cut -d: -f6); [ -n "$a" ] || { echo "account home unknown"; exit 4; }; '
    '[ "$a" = "$HOME" ] || { echo "configured HOME differs from the account home"; exit 4; }; '
    'p="$1"; [ -d "$p" ] && [ ! -L "$p" ] || { echo "CODEX_HOME is not a real directory"; exit 4; }; '
    'r=$(realpath -e -- "$p") && [ "$r" = "$p" ] || { echo "CODEX_HOME is not canonical"; exit 4; }; '
    '[ "$(stat -c %u -- "$p")" = "$(id -u)" ] || { echo "CODEX_HOME not owned by user"; exit 4; }; '
    'i=$(realpath -m -- "$a/.codex"); '
    'case "$r/" in "$i/"*) echo "CODEX_HOME inside interactive home"; exit 4;; esac; '
    'case "$i/" in "$r/"*) echo "CODEX_HOME contains interactive home"; exit 4;; esac; '
    'd=$(stat -c %d:%i -- "$p"); '
    'if [ -e "$a/.codex" ] && [ "$(stat -L -c %d:%i -- "$a/.codex")" = "$d" ]; then '
    'echo "CODEX_HOME aliases interactive home"; exit 4; fi; echo "ACCOUNT_HOME=$a"; echo "DEVINO=$d"')
# Runs INSIDE the namespace right before codex: the bound directory must be the verified inode and the account's
# interactive Codex directory must not be visible.
CODEX_HOME_GUARD = ('[ "$(stat -c %d:%i -- "$1")" = "$2" ] || '
                    '{ echo "CODEX_HOME changed since verification" >&2; exit 97; }; '
                    '[ ! -e "$3" ] || { echo "interactive Codex home visible in namespace" >&2; exit 97; }; '
                    'shift 3; exec "$@"')


@dataclass(frozen=True)
class VerifiedLaunch:
    """What preflight verified. Launches use ONLY these values and refuse if the live config differs."""
    cfg: CodexWorkerConfig  # deep copy of the whole worker config
    account_home: str
    devino: str


def resolve_codex(executable: str) -> list[str]:
    """Return argv prefix for native codex. On Windows the npm shim is a .cmd file; run the
    underlying node script directly to avoid cmd.exe argument re-parsing."""
    exe = shutil.which(executable)
    if not exe:
        raise WorkerUnavailable(f"codex executable {executable!r} not found on PATH")
    p = Path(exe)
    if p.suffix.lower() in (".cmd", ".bat"):
        script = p.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node = shutil.which("node")
        if script.exists() and node:
            return [node, str(script)]
    return [exe]


def codex_exec_args(sandbox: str, workdir: str, last_msg: str, schema_path: str | None, model: str | None) -> list[str]:
    args = [
        "exec",
        "--json",
        "--color", "never",
        "--sandbox", sandbox,  # workspace-write: writes limited to cwd (+tmp), no network
        "--ephemeral",
        "-c", 'forced_login_method="chatgpt"',
        "-c", 'model_provider="openai"',
        "--ignore-user-config",  # no user plugins/MCP; auth still read from CODEX_HOME
        "--skip-git-repo-check",
        "-C", workdir,
        "-o", last_msg,
    ]
    if schema_path:
        args += ["--output-schema", schema_path]
    if model:
        args += ["-m", model]
    args.append("-")  # prompt from stdin
    return args


def parse_login_status(text: str) -> tuple[bool, str]:
    low = text.lower()
    if "not logged" in low or "logged in" not in low:
        return False, f"codex not logged in: {text[:200]}"
    if "api key" in low:
        return False, "codex is using an API key; ChatGPT subscription login required"
    if not re.search(r"^logged in (?:using|with) chatgpt\b", low, re.MULTILINE):
        return False, "codex login method is unknown; explicit ChatGPT subscription login required"
    return True, "logged in using ChatGPT"


class CodexWorker(Worker):
    name = "codex"
    capabilities = ("implement", "review", "debugging", "testing", "infrastructure")

    def __init__(self, cfg: CodexWorkerConfig, sec: SecurityConfig):
        self.cfg = cfg
        self.sec = sec
        self.wsl = WslRuntime(cfg.wsl) if cfg.runtime == "wsl" else None
        self._verified: VerifiedLaunch | None = None  # frozen config + account home + inode from preflight
        if self.wsl is not None:
            self.test_hint = cfg.wsl_test_command_hint

    @staticmethod
    def _sandbox(req: WorkerRequest) -> str:
        return "read-only" if (req.read_only or req.role in (WorkerRole.REVIEW, WorkerRole.SUPERVISE)) else "workspace-write"

    # kept for the native runtime (and its tests)
    def build_argv(self, req: WorkerRequest, last_msg: str, schema_path: str | None) -> list[str]:
        args = codex_exec_args(self._sandbox(req), req.workdir, last_msg, schema_path, self.cfg.model)
        return resolve_codex(self.cfg.executable) + [args[0], *self._feature_args(), *args[1:]]

    def _launch_pin(self) -> VerifiedLaunch:
        """Invariant for every orchestrated WSL launch: filesystem isolation and the dedicated CODEX_HOME, exactly
        as verified by the last preflight. Any drift of the worker or runtime config refuses the launch."""
        pin = self._verified
        if (pin is None or self.wsl is None or self.cfg.runtime != "wsl" or not pin.cfg.wsl.isolate_filesystem
                or self.cfg != pin.cfg or self.wsl.cfg != pin.cfg.wsl
                or self.wsl.linux_env()["HOME"] != pin.account_home):
            raise WorkerUnavailable("Codex launch configuration is not the verified one (filesystem isolation and "
                                    "a dedicated CODEX_HOME are mandatory; run preflight)")
        return pin

    def build_wsl_argv(self, req: WorkerRequest, last_msg: str, schema_path: str | None, pidfile: str | None,
                       scope_unit: str | None = None) -> list[str]:
        assert self.wsl is not None
        pin = self._launch_pin()
        c, w, home = pin.cfg, pin.cfg.wsl, pin.account_home
        lx = self.wsl.linux
        wd = lx(req.workdir)
        args = codex_exec_args(self._sandbox(req), wd, lx(last_msg), lx(schema_path) if schema_path else None,
                               c.model)
        genv = git_env_for_worktree(req.workdir, w.mount_root)
        genv["CODEX_HOME"] = w.codex_home  # the verified value
        cmd = ["sh", "-c", CODEX_HOME_GUARD, "codex-home-guard", w.codex_home, pin.devino, f"{home}/.codex",
               w.executable]
        exch = lx(str(Path(last_msg).parent))
        fs_rw = [wd, exch, w.codex_home]  # worktree, message/schema exchange dir, Codex login + session state
        if "GIT_DIR" in genv:
            fs_rw.append(genv["GIT_DIR"])  # this worktree's own git admin dir (index)
        exe_dir = w.executable.rsplit("/", 1)[0]
        fs_ro = [exe_dir, f"{home}/.local/lib/node_modules/@openai"]
        if "GIT_DIR" in genv:
            common = genv["GIT_DIR"].split("/.git/worktrees/")[0] + "/.git"
            fs_ro.insert(0, common)  # shared objects/refs: read-only
        args = [args[0], *self._feature_args(c), *args[1:]]  # `exec --disable ... <exec args>`
        return self.wsl.command([*cmd, *args], cwd_linux=wd,
                                timeout_s=req.timeout_s, pidfile_linux=lx(pidfile) if pidfile else None,
                                scope_unit=scope_unit, env_extra=genv, fs_rw=fs_rw, fs_ro=fs_ro)

    def _feature_args(self, cfg: CodexWorkerConfig | None = None) -> list[str]:
        """Account-level ChatGPT apps/connectors, browser/computer use, plugins, memories and hooks are not needed
        for orchestrated coding tasks: switch them off for these runs (the user's interactive Codex is unchanged)."""
        out: list[str] = []
        for f in (cfg or self.cfg).disabled_features:
            out += ["--disable", f]
        return out

    async def _ensure_wsl_identity(self) -> None:
        if self.wsl is not None and self.wsl.needs_identity():
            res = await run_process(self.wsl.identity_probe(), cwd=".", env=build_worker_env(self.sec), timeout_s=60)
            self.wsl.set_identity(res.stdout)

    async def check_available(self) -> tuple[bool, str]:
        env = build_worker_env(self.sec)
        if self.wsl is None:
            try:
                prefix = resolve_codex(self.cfg.executable)
            except WorkerUnavailable as exc:
                return False, str(exc)
            res = await run_process(prefix + ["login", "status"], cwd=".", env=env, timeout_s=60)
            return parse_login_status(res.stdout + res.stderr) if res.returncode == 0 else (False, res.stderr[:200])
        if not shutil.which(self.cfg.wsl.wsl_exe):
            return False, f"{self.cfg.wsl.wsl_exe} not found"
        if self.cfg.wsl.distro:
            lst = await run_process([self.cfg.wsl.wsl_exe, "-l", "-q"], cwd=".", env=env, timeout_s=60)
            names = [n.strip().strip("\x00") for n in lst.stdout.replace("\x00", "").splitlines() if n.strip()]
            if self.cfg.wsl.distro not in names:
                return False, f"WSL distro {self.cfg.wsl.distro!r} not installed (have {names})"
        try:
            await self._ensure_wsl_identity()
        except WslPathError as exc:
            return False, str(exc)
        ok, info = await self.verify_codex_home()  # isolation and the dedicated CODEX_HOME are mandatory
        if not ok:
            return False, info
        exe = self.cfg.wsl.executable
        probe = self.wsl.command(["sh", "-c", 'command -v timeout >/dev/null || { echo "no timeout(1)"; exit 3; }; '
                                  '"$0" --version && "$0" login status', exe],
                                 cwd_linux=None, timeout_s=60, pidfile_linux=None)
        res = await run_process(probe, cwd=".", env=env, timeout_s=90)
        text = (res.stdout + res.stderr).strip()
        if res.returncode != 0:
            return False, f"{self.wsl.describe()}: {text[:300]}"
        ok, info = parse_login_status(text)
        version = text.splitlines()[0] if text else ""
        return ok, f"{info}; {version}; {self.wsl.describe()}"

    async def verify_codex_home(self) -> tuple[bool, str]:
        """F3: verify isolation, the account home and the dedicated CODEX_HOME in WSL, then pin a frozen copy of
        the whole worker config with the account home and the directory's dev:inode for the next launches."""
        from ..subscription import dedicated_codex_home
        self._verified = None
        snap = self.cfg.model_copy(deep=True)
        if self.wsl is None or snap.runtime != "wsl":
            return False, "orchestrated Codex requires the WSL runtime"
        if not snap.wsl.isolate_filesystem:
            return False, "filesystem isolation is mandatory for orchestrated Codex"
        if self.wsl.cfg != snap.wsl:
            return False, "WSL runtime config differs from the worker config"
        path = snap.wsl.codex_home
        if not dedicated_codex_home(path):
            return False, "workers.codex.wsl.codex_home must be a dedicated canonical directory (not ~/.codex)"
        argv = self.wsl.command(["sh", "-c", CODEX_HOME_PROBE, "codex-home-probe", path],
                                cwd_linux=None, timeout_s=60, pidfile_linux=None)
        res = await run_process(argv, cwd=".", env=build_worker_env(self.sec), timeout_s=90)
        m = re.search(r"^DEVINO=(\d+:\d+)$", res.stdout, re.MULTILINE)
        h = re.search(r"^ACCOUNT_HOME=(/\S*)$", res.stdout, re.MULTILINE)
        if res.returncode != 0 or not m or not h:
            return False, f"CODEX_HOME rejected: {(res.stdout + res.stderr).strip()[:200]}"
        if h.group(1) != self.wsl.linux_env()["HOME"]:
            return False, "configured HOME differs from the account home"
        self._verified = VerifiedLaunch(snap, h.group(1), m.group(1))
        return True, "dedicated CODEX_HOME verified"

    async def run(self, req: WorkerRequest) -> WorkerResult:
        tmp = Path(tempfile.mkdtemp(prefix="orch-codex-")).resolve()  # long path names for drvfs
        last_msg = str(tmp / "last_message.txt")
        schema_path = None
        if req.output_schema:
            schema_path = str(tmp / "schema.json")
            Path(schema_path).write_text(json.dumps(req.output_schema), encoding="utf-8")
        on_kill = None
        kill_argv = None
        timeout = req.timeout_s
        try:
            if self.wsl is None:
                if self.cfg.runtime != "native":  # a native-built worker relabelled after construction
                    raise WorkerUnavailable("Codex runtime changed after construction")
                argv = self.build_argv(req, last_msg, schema_path)
            else:
                await self._ensure_wsl_identity()
                # Codex runs in its own cgroup scope: descendants cannot escape by calling setsid(). The unit name
                # is chosen up front and registered in the global process registry before the process starts.
                pidfile = None
                unit = f"orch-wrk-{uuid.uuid4().hex[:16]}.scope"
                argv = self.build_wsl_argv(req, last_msg, schema_path, None, scope_unit=unit)
                helper = self.wsl.helper_argv()
                kill_req = {"op": "kill", "units": [unit]}
                wsl_scope = {"units": [unit], "argv": helper, "request": kill_req}
                timeout = req.timeout_s + 30  # Linux-side timeout fires first; this is the backstop

                async def on_kill() -> bool:
                    """Verified kill of the whole cgroup (True only if it is provably empty)."""
                    from ..sandbox.backend import parse_helper_result
                    r = await run_process(helper, cwd=".", env=build_worker_env(self.sec),
                                          stdin_text=json.dumps(kill_req) + "\n", timeout_s=60)
                    parsed = parse_helper_result(r.stderr)
                    return bool(parsed and parsed.get("ok"))
        except WslPathError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            return WorkerResult(worker=self.name, ok=False, error=str(exc))
        # WSL: the same verified group kill also runs after a NORMAL exit (descendants of codex may linger in
        # the Linux process group); a failure keeps the record + pid file and raises WorkerUnavailable.
        extra: dict = {"on_kill": on_kill, "cleanup": on_kill} if on_kill else {}
        if self.wsl is not None and on_kill is not None:
            extra["wsl_scope"] = wsl_scope
        extra["stdout_limit"] = self.sec.worker_stdout_bytes
        extra["stderr_limit"] = self.sec.worker_stderr_bytes
        if req.proc_dir:
            extra.update(proc_record=Path(req.proc_dir) / f"{uuid.uuid4().hex}.json", label=f"codex {req.task_id}",
                         kill_argv=kill_argv if self.wsl is not None else None,
                         require_containment=os.name == "nt")
        proc = await run_process(argv, cwd=req.workdir, env=build_worker_env(self.sec), stdin_text=req.prompt,
                                 timeout_s=timeout, log_path=req.log_path, **extra)
        usage = TokenUsage()
        errors: list[str] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = ev.get("type", "")
            if etype == "turn.completed" and isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                cached = int(u.get("cached_input_tokens") or 0)
                usage = TokenUsage(
                    input_tokens=usage.input_tokens + max(int(u.get("input_tokens") or 0) - cached, 0),
                    output_tokens=usage.output_tokens + int(u.get("output_tokens") or 0),
                    cache_read_tokens=usage.cache_read_tokens + cached,
                )
            elif etype in ("error", "turn.failed"):
                errors.append(json.dumps(ev)[:500])
        message = ""
        if Path(last_msg).exists():
            with open(last_msg, "rb") as fh:  # bounded read: never load an unbounded file
                raw = fh.read(self.sec.max_output_chars * 4 + 1)
            message = sanitize_output(raw.decode("utf-8", errors="replace"), self.sec.max_output_chars)
        structured = None
        if req.output_schema and message:
            try:
                parsed = json.loads(message)
                structured = parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                structured = None
        combined = proc.stdout + proc.stderr
        # Linux `timeout` exits 124 (or 137 after -k) when it fires.
        timed_out = proc.timed_out or (self.wsl is not None and proc.returncode in (124, 137))
        failed = proc.returncode != 0 or timed_out or bool(errors and not message)
        shutil.rmtree(tmp, ignore_errors=True)
        if self.wsl is not None and req.proc_dir and pidfile:
            Path(pidfile).unlink(missing_ok=True)
        return WorkerResult(
            worker=self.name,
            ok=not failed,
            exit_code=proc.returncode,
            final_message=message,
            structured=structured,
            duration_s=proc.duration_s,
            usage=usage,
            error=sanitize_output("; ".join(errors) or proc.stderr[-1500:], 2000) if failed else None,
            rate_limited=bool(failed and (RATE_LIMIT_RE.search(combined) or AUTH_RE.search(combined))),
            timed_out=timed_out,
        )
