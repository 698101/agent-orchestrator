"""OpenAI Codex CLI worker adapter (headless `codex exec`, ChatGPT-subscription auth)."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from ..config import CodexWorkerConfig, SecurityConfig
from ..models import TokenUsage, WorkerRequest, WorkerResult, WorkerRole
from ..security import build_worker_env, sanitize_output
from .base import AUTH_RE, RATE_LIMIT_RE, Worker, WorkerUnavailable, run_process


def resolve_codex(executable: str) -> list[str]:
    """Return argv prefix for codex. On Windows the npm shim is a .cmd file; run the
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


class CodexWorker(Worker):
    name = "codex"
    capabilities = ("implement", "review", "debugging", "testing", "infrastructure")

    def __init__(self, cfg: CodexWorkerConfig, sec: SecurityConfig):
        self.cfg = cfg
        self.sec = sec

    def build_argv(self, req: WorkerRequest, last_msg: str, schema_path: str | None) -> list[str]:
        sandbox = "read-only" if (req.read_only or req.role == WorkerRole.REVIEW) else "workspace-write"
        argv = resolve_codex(self.cfg.executable) + [
            "exec",
            "--json",
            "--color", "never",
            "--sandbox", sandbox,  # workspace-write: writes limited to cwd (+tmp), no network
            "--ephemeral",
            "--ignore-user-config",  # no user plugins/MCP; auth still read from CODEX_HOME
            "--skip-git-repo-check",
            "-C", req.workdir,
            "-o", last_msg,
        ]
        if schema_path:
            argv += ["--output-schema", schema_path]
        if self.cfg.model:
            argv += ["-m", self.cfg.model]
        argv.append("-")  # prompt from stdin
        return argv

    async def check_available(self) -> tuple[bool, str]:
        try:
            prefix = resolve_codex(self.cfg.executable)
        except WorkerUnavailable as exc:
            return False, str(exc)
        res = await run_process(prefix + ["login", "status"], cwd=".", env=build_worker_env(self.sec), timeout_s=60)
        text = (res.stdout + res.stderr).strip()
        if res.returncode != 0 or "logged in" not in text.lower() or "not logged" in text.lower():
            return False, f"codex not logged in: {text[:200]}"
        if "api key" in text.lower():
            return False, "codex is using an API key; ChatGPT subscription login required"
        return True, text.splitlines()[-1] if text else "ok"

    async def run(self, req: WorkerRequest) -> WorkerResult:
        tmp = Path(tempfile.mkdtemp(prefix="orch-codex-"))
        last_msg = str(tmp / "last_message.txt")
        schema_path = None
        if req.output_schema:
            schema_path = str(tmp / "schema.json")
            Path(schema_path).write_text(json.dumps(req.output_schema), encoding="utf-8")
        argv = self.build_argv(req, last_msg, schema_path)
        proc = await run_process(argv, cwd=req.workdir, env=build_worker_env(self.sec), stdin_text=req.prompt,
                                 timeout_s=req.timeout_s, log_path=req.log_path)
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
            message = sanitize_output(Path(last_msg).read_text(encoding="utf-8", errors="replace"), self.sec.max_output_chars)
        structured = None
        if req.output_schema and message:
            try:
                parsed = json.loads(message)
                structured = parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                structured = None
        combined = proc.stdout + proc.stderr
        failed = proc.returncode != 0 or proc.timed_out or bool(errors and not message)
        shutil.rmtree(tmp, ignore_errors=True)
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
            timed_out=proc.timed_out,
        )
