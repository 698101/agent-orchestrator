"""Claude Code worker adapter (headless `claude -p`, subscription OAuth auth)."""

from __future__ import annotations

import json
import os
import re
import shutil

from ..config import ClaudeWorkerConfig, SecurityConfig
from ..models import TokenUsage, WorkerRequest, WorkerResult, WorkerRole
from ..security import build_worker_env, sanitize_output
from .base import AUTH_RE, RATE_LIMIT_RE, Worker, WorkerUnavailable, run_process


class ClaudeCodeWorker(Worker):
    name = "claude"
    capabilities = ("implement", "review", "research", "statistics", "architecture")

    def __init__(self, cfg: ClaudeWorkerConfig, sec: SecurityConfig):
        self.cfg = cfg
        self.sec = sec
        if cfg.test_runner == "sandbox":
            from ..sandbox.worker_test import command_prefix
            self.test_hint = command_prefix() + "   (runs pytest inside the isolated sandbox; add pytest args)"
        elif cfg.test_runner == "none":
            self.test_hint = "(test execution disabled; the orchestrator validates your change)"

    def _exe(self) -> str:
        exe = shutil.which(self.cfg.executable)
        if not exe:
            raise WorkerUnavailable(f"claude executable {self.cfg.executable!r} not found on PATH")
        return exe

    def _allowed_bash(self) -> list[str]:
        if self.cfg.test_runner == "sandbox":
            from ..sandbox.worker_test import command_prefix
            return [f"Bash({command_prefix()}:*)"]  # the ONLY shell command Claude may run
        if self.cfg.test_runner == "host":
            return list(self.cfg.allowed_bash)
        return []

    def build_argv(self, req: WorkerRequest) -> list[str]:
        argv = [
            self._exe(), "-p",
            "--output-format", "json",
            "--setting-sources", "",  # ignore user/project hooks, plugins and settings
            "--strict-mcp-config",  # no MCP servers
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        # Explicit boundaries; CLI permission defaults are not a containment guarantee.
        argv += ["--settings", json.dumps({"permissions": {
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
            "deny": ["Read(./.git)", "Read(./.git/**)", "Read(./.orch/**)",
                     "Edit(./.git)", "Edit(./.git/**)", "Edit(./.orch/**)"]}})]
        if req.role == WorkerRole.SUPERVISE:
            argv += ["--tools", "", "--permission-mode", "dontAsk"]
        elif req.read_only or req.role == WorkerRole.REVIEW:
            argv += ["--tools", self.cfg.review_tools, "--permission-mode", "dontAsk"]
        else:
            # acceptEdits: file edits allowed only inside cwd; Bash limited to the allowlist.
            argv += ["--tools", self.cfg.implement_tools, "--permission-mode", "acceptEdits"]
            allowed = self._allowed_bash()
            if allowed:
                argv += ["--allowedTools", ",".join(allowed)]
        argv += ["--disallowedTools", "WebFetch,WebSearch"]
        if req.output_schema:
            argv += ["--json-schema", json.dumps(req.output_schema)]
        if self.cfg.model:
            argv += ["--model", self.cfg.model]
        if self.cfg.effort:
            argv += ["--effort", self.cfg.effort]
        return argv

    async def check_available(self) -> tuple[bool, str]:
        try:
            exe = self._exe()
        except WorkerUnavailable as exc:
            return False, str(exc)
        env = build_worker_env(self.sec)
        res = await run_process([exe, "auth", "status"], cwd=".", env=env, timeout_s=60)
        try:
            info = json.loads(res.stdout)
        except json.JSONDecodeError:
            return False, f"could not parse `claude auth status`: {res.stdout[:200]} {res.stderr[:200]}"
        if res.returncode != 0 or not isinstance(info, dict):
            return False, "claude auth status failed"
        if not info.get("loggedIn"):
            return False, "claude is not logged in (run `claude auth login`)"
        method = info.get("authMethod", "")
        if method != "claude.ai":
            # Anything else (API key, console) would incur per-token API charges.
            return False, f"claude auth method is {method!r}; subscription (claude.ai) login required"
        version = await run_process([exe, "--version"], cwd=".", env=env, timeout_s=30)
        match = re.match(r"(\d+)\.(\d+)\.(\d+)", version.stdout.strip())
        if version.returncode != 0 or not match or tuple(map(int, match.groups())) < (2, 1, 314):
            return False, "Claude Code >= 2.1.314 required for explicit file boundaries"
        return True, f"logged in via {method}; file-boundary capable CLI"

    async def run(self, req: WorkerRequest) -> WorkerResult:
        argv = self.build_argv(req)
        env = build_worker_env(self.sec)
        extra: dict = {"stdout_limit": self.sec.worker_stdout_bytes, "stderr_limit": self.sec.worker_stderr_bytes}
        if req.proc_dir:
            import uuid
            from pathlib import Path
            extra.update({"proc_record": Path(req.proc_dir) / f"{uuid.uuid4().hex}.json",
                          "label": f"claude {req.task_id}", "require_containment": os.name == "nt"})
        proc = await run_process(argv, cwd=req.workdir, env=env, stdin_text=req.prompt,
                                 timeout_s=req.timeout_s, log_path=req.log_path, **extra)
        combined = proc.stdout + "\n" + proc.stderr
        data: dict = {}
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        except (json.JSONDecodeError, IndexError):
            data = {}
        usage = data.get("usage") or {}
        tok = TokenUsage(
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
        )
        is_error = bool(data.get("is_error")) or proc.returncode != 0 or proc.timed_out or not data
        message = sanitize_output(str(data.get("result") or ""), self.sec.max_output_chars)
        structured = data.get("structured_output") if isinstance(data.get("structured_output"), dict) else None
        denials = [json.dumps(d)[:300] for d in data.get("permission_denials") or []]
        error = None
        if is_error:
            error = sanitize_output(message or proc.stderr or proc.stdout, 2000) or f"exit code {proc.returncode}"
        return WorkerResult(
            worker=self.name,
            ok=not is_error,
            exit_code=proc.returncode,
            final_message=message,
            structured=structured,
            duration_s=proc.duration_s,
            usage=tok,
            notional_cost_usd=data.get("total_cost_usd"),
            error=error,
            rate_limited=bool(is_error and RATE_LIMIT_RE.search(combined)) or bool(is_error and AUTH_RE.search(combined)),
            timed_out=proc.timed_out,
            permission_denials=denials,
        )
