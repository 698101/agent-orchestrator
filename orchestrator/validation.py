"""Automated validation: run allowlisted commands (e.g. pytest) inside a worktree,
optionally with supervisor-held hidden acceptance files temporarily present."""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import SecurityConfig
from .models import AcceptanceCriterion, CriterionResult, ReviewReport, SecurityFinding, ValidationResult
from .security import build_worker_env, command_allowed, ensure_within, resolve_command, sanitize_output
from .workers.base import run_process


@contextmanager
def hidden_files_present(root: Path, files: dict[str, str]) -> Iterator[None]:
    written: list[Path] = []
    backups: dict[Path, bytes] = {}
    created_dirs: list[Path] = []
    try:
        for rel, content in files.items():
            target = ensure_within(root, rel)
            if target.exists():
                backups[target] = target.read_bytes()
            missing = [d for d in [target.parent, *target.parent.parents] if not d.exists()]
            created_dirs.extend(missing)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            written.append(target)
        yield
    finally:
        for t in written:
            if t in backups:
                t.write_bytes(backups[t])
            else:
                t.unlink(missing_ok=True)
        # Remove directories we created (and bytecode caches inside them) so no trace remains.
        for d in sorted(set(created_dirs), key=lambda x: len(x.parts), reverse=True):
            if d.exists():
                for cache in list(d.rglob("__pycache__")):
                    shutil.rmtree(cache, ignore_errors=True)
                try:
                    d.rmdir()
                except OSError:
                    pass  # not empty: something else lives there


class Validator:
    def __init__(self, sec: SecurityConfig, approve_unlisted=None, timeout_s: float = 600):
        self.sec = sec
        self.approve_unlisted = approve_unlisted  # callable(cmd) -> bool
        self.timeout_s = timeout_s

    async def run_command(self, cmd: list[str], cwd: Path) -> ValidationResult:
        if not command_allowed(cmd, self.sec.command_allowlist):
            if not (self.approve_unlisted and self.approve_unlisted(cmd)):
                return ValidationResult(command=cmd, exit_code=None, passed=False,
                                        skipped_reason="command not in allowlist and not approved")
        argv = resolve_command(cmd)
        env = build_worker_env(self.sec)
        res = await run_process(argv, cwd=str(cwd), env=env, timeout_s=self.timeout_s)
        out = sanitize_output(res.stdout + "\n" + res.stderr, 20_000)
        return ValidationResult(command=cmd, exit_code=res.returncode, passed=res.returncode == 0 and not res.timed_out,
                                output_tail=out[-6000:], duration_s=res.duration_s)

    async def evaluate(
        self,
        criteria: list[AcceptanceCriterion],
        cwd: Path,
        hidden: dict[str, str],
        review: ReviewReport | None,
        security: list[SecurityFinding],
        validation_cache: dict[str, ValidationResult] | None = None,
    ) -> tuple[list[CriterionResult], list[ValidationResult]]:
        results: list[CriterionResult] = []
        runs: list[ValidationResult] = []
        cache = validation_cache if validation_cache is not None else {}
        with hidden_files_present(cwd, hidden):
            for c in criteria:
                if c.check == "command":
                    if not c.command:
                        results.append(CriterionResult(criterion_id=c.id, passed=False, detail="no command"))
                        continue
                    key = "\x00".join(c.command)
                    if key not in cache:
                        cache[key] = await self.run_command(c.command, cwd)
                        runs.append(cache[key])
                    v = cache[key]
                    detail = v.skipped_reason or f"exit={v.exit_code}\n{v.output_tail[-1500:]}"
                    results.append(CriterionResult(criterion_id=c.id, passed=v.passed, detail=detail))
                elif c.check == "files_exist":
                    missing = [p for p in c.paths if not ensure_within(cwd, p).exists()]
                    results.append(CriterionResult(criterion_id=c.id, passed=not missing,
                                                   detail=f"missing: {missing}" if missing else "all present"))
                elif c.check == "review_approved":
                    ok = review is not None and review.approved and not review.blocking_issues(include_medium=False)
                    results.append(CriterionResult(criterion_id=c.id, passed=ok,
                                                   detail="approved" if ok else "independent review did not approve"))
                elif c.check == "no_security_findings":
                    bad = [s for s in security if s.severity == "violation"]
                    results.append(CriterionResult(criterion_id=c.id, passed=not bad,
                                                   detail="; ".join(s.detail for s in bad) or "none"))
        return results, runs
