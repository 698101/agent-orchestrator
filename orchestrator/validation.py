"""Automated validation: run allowlisted commands (e.g. pytest) inside a worktree,
optionally with supervisor-held hidden acceptance files temporarily present."""

from __future__ import annotations

import ast
import hashlib
import os
import shutil
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator

from .config import SecurityConfig
from .models import AcceptanceCriterion, CriterionResult, ReviewReport, SecurityFinding, ValidationResult
from .security import build_worker_env, command_allowed, ensure_within, resolve_command, sanitize_output
from .worktree import safe_join, safe_relpath

HIDDEN_CRITERION = "hidden-acceptance"


def is_test_file(rel: str) -> bool:
    name = PurePosixPath(rel.replace("\\", "/")).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def expected_hidden_tests(hidden: dict[str, str]) -> set[tuple[str, str]]:
    """(module stem, qualified test name) for every test the supervisor's hidden files define."""
    out: set[tuple[str, str]] = set()
    for rel, src in hidden.items():
        if not is_test_file(rel):
            continue
        stem = PurePosixPath(rel.replace("\\", "/")).stem
        for node in ast.parse(src).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                out.add((stem, node.name))
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                for m in node.body:
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test"):
                        out.add((stem, f"{node.name}.{m.name}"))
    return out


def junit_outcomes(xml_text: str, stems: set[str]) -> dict[tuple[str, str], str]:
    """Map (module stem, qualified name) -> passed|failed|error|skipped from a pytest junit report."""
    res: dict[tuple[str, str], str] = {}
    for tc in ET.fromstring(xml_text).iter("testcase"):
        parts = (tc.get("classname") or "").split(".")
        name = (tc.get("name") or "").split("[", 1)[0]
        idx = next((i for i, p in enumerate(parts) if p in stems), None)
        if idx is None:
            continue
        key = (parts[idx], ".".join(parts[idx + 1:] + [name]))
        outcome = "passed"
        for tag in ("failure", "error", "skipped"):
            if tc.find(tag) is not None:
                outcome = {"failure": "failed"}.get(tag, tag)
        # parametrised cases: any non-pass wins
        if res.get(key, "passed") == "passed":
            res[key] = outcome
    return res


@contextmanager
def hidden_files_present(root: Path, files: dict[str, str]) -> Iterator[None]:
    written: list[Path] = []
    backups: dict[Path, bytes] = {}
    created_dirs: list[Path] = []
    try:
        for rel, content in files.items():
            target = safe_join(root, rel)
            ensure_within(root, rel)
            if target.exists():
                backups[target] = target.read_bytes()
            missing = [d for d in [target.parent, *target.parent.parents] if not d.exists()]
            created_dirs.extend(missing)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))  # exact bytes: no newline translation (hash-verified)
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
    """Runs acceptance criteria through an Executor.

    * Ordinary command criteria (e.g. the submission's own pytest suite) run inside a disposable sandbox built
      from the exact commit. Their results are produced BY submission code, so they are recorded as untrusted
      evidence (CriterionResult.trusted = False) whatever the backend.
    * Hidden acceptance runs as two processes: the submission's RPC server and the trusted harness holding the
      supervisor's tests. Only the harness's verdict, relayed by the orchestrator's broker, decides the result. It
      is trusted only when the executor provides strong isolation (WSL sandbox), never on the host backend.
    """

    def __init__(self, sec: SecurityConfig, approve_unlisted=None, timeout_s: float = 600,
                 scratch_dir: Path | None = None, proc_dir: Path | None = None, executor=None, limits=None,
                 broker_limits=None):
        self.sec = sec
        self.proc_dir = Path(proc_dir) if proc_dir else None
        self.approve_unlisted = approve_unlisted  # callable(cmd) -> bool
        self.timeout_s = timeout_s
        self.scratch_dir = Path(scratch_dir) if scratch_dir else Path(tempfile.gettempdir()) / "orch-validate"
        from .sandbox.backend import BrokerLimits, HostExecutor, Limits
        # No implicit default: executing submission code needs an explicit executor (and HostExecutor refuses to
        # run unless explicitly authorised -- see sandbox/backend.py).
        self.executor = executor
        self.limits = limits or Limits(wall_s=timeout_s)
        self.broker_limits = broker_limits or BrokerLimits(wall_s=timeout_s)

    def _bundle_dir(self) -> Path:
        d = self.scratch_dir / "bundles"
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def run_command(self, cmd: list[str], cwd: Path) -> ValidationResult:
        from .sandbox.backend import SandboxUnavailable, tar_from_git
        if not command_allowed(cmd, self.sec.command_allowlist):
            if not (self.approve_unlisted and self.approve_unlisted(cmd)):
                return ValidationResult(command=cmd, exit_code=None, passed=False,
                                        skipped_reason="command not in allowlist and not approved")
        if self.executor is None:
            raise SandboxUnavailable("no execution backend configured; refusing to run submission code")
        argv = [self.executor.python() if part == "{python}" else part for part in cmd]
        tar = tar_from_git(Path(cwd), self._bundle_dir() / f"{uuid.uuid4().hex}.tar")
        try:
            r = await self.executor.run([(tar, ".")], argv, self.limits, label="validate")
        finally:
            tar.unlink(missing_ok=True)
        if r.error:
            raise SandboxUnavailable(f"validation backend {self.executor.name} failed: {r.error}")
        if not r.cleanup_ok:
            from .workers.base import CLEANUP_FAILED
            raise SandboxUnavailable(f"{CLEANUP_FAILED}: sandbox teardown not verified")
        notes = []
        if r.timed_out:
            notes.append("[TIME LIMIT EXCEEDED]")
        if r.oom:
            notes.append("[MEMORY LIMIT EXCEEDED]")
        if r.output_limit_exceeded:
            notes.append("[OUTPUT LIMIT EXCEEDED - process terminated]")
        if r.stdout_truncated or r.stderr_truncated:
            notes.append("[output truncated]")
        out = sanitize_output(" ".join(notes) + "\n" + r.stdout + "\n" + r.stderr, 20_000)
        passed = r.exit_code == 0 and not (r.timed_out or r.oom or r.output_limit_exceeded)
        return ValidationResult(command=cmd, exit_code=r.exit_code, passed=passed,
                                output_tail=out[-6000:], duration_s=r.duration_s)

    async def evaluate(
        self,
        criteria: list[AcceptanceCriterion],
        cwd: Path,
        hidden: dict[str, str],
        review: ReviewReport | None,
        security: list[SecurityFinding],
        validation_cache: dict[str, ValidationResult] | None = None,
    ) -> tuple[list[CriterionResult], list[ValidationResult]]:
        """Evaluate supervisor criteria on a checkout WITHOUT hidden files. Hidden acceptance tests are run
        separately by `verify_hidden`, in a process the submission never shares."""
        if hidden:
            raise ValueError("hidden files must be verified with verify_hidden(), never alongside the submission")
        results: list[CriterionResult] = []
        runs: list[ValidationResult] = []
        cache = validation_cache if validation_cache is not None else {}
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
                results.append(CriterionResult(criterion_id=c.id, passed=v.passed, detail=detail, trusted=False,
                                               evidence=f"submission-produced ({self.executor.name})"))
            elif c.check == "files_exist":
                missing = [p for p in c.paths if not ensure_within(cwd, p).exists()]
                results.append(CriterionResult(criterion_id=c.id, passed=not missing,
                                               detail=f"missing: {missing}" if missing else "all present",
                                               trusted=True, evidence="orchestrator file check"))
            elif c.check == "review_approved":
                ok = review is not None and review.approved and not review.blocking_issues(include_medium=False)
                results.append(CriterionResult(criterion_id=c.id, passed=ok,
                                               detail="approved" if ok else "independent review did not approve",
                                               evidence="independent reviewer"))
            elif c.check == "no_security_findings":
                bad = [s for s in security if s.severity == "violation"]
                results.append(CriterionResult(criterion_id=c.id, passed=not bad,
                                               detail="; ".join(s.detail for s in bad) or "none", trusted=True,
                                               evidence="orchestrator security checks"))
        return results, runs

    async def verify_hidden(self, cwd: Path, hidden: dict[str, str]) -> CriterionResult:
        """Run the supervisor's hidden tests in the trusted harness against the submission's RPC server and
        check, by name, that every expected test produced a passing verdict."""
        from .sandbox.backend import (SandboxUnavailable, broker, harness_files, server_files, tar_from_files,
                                      tar_from_git, top_level_packages)
        if self.executor is None:
            raise SandboxUnavailable("no execution backend configured; refusing to run submission code")
        expected = expected_hidden_tests(hidden)
        if not expected:
            return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False, detail="hidden files define no tests")
        for rel in hidden:
            safe_relpath(rel)
        packages = top_level_packages(Path(cwd))
        bdir = self._bundle_dir()
        sub_tar = tar_from_git(Path(cwd), bdir / f"{uuid.uuid4().hex}-sub.tar")
        srv_tar = tar_from_files(server_files(), bdir / f"{uuid.uuid4().hex}-srv.tar")
        har_tar = tar_from_files(harness_files(hidden, packages), bdir / f"{uuid.uuid4().hex}-har.tar")
        server = harness = None
        try:
            max_line = self.broker_limits.max_line_bytes
            server, sh = await self.executor.spawn([(sub_tar, "."), (srv_tar, ".")],
                                                   ["python3", "_orch/rpc_server.py", ",".join(packages)],
                                                   self.limits, label="acceptance-submission", max_line=max_line)
            harness, hh = await self.executor.spawn([(har_tar, ".")],
                                                    ["python3", "_orch/harness.py", "_orch/manifest.json"],
                                                    self.limits, label="acceptance-harness", max_line=max_line)
            verdict, diag = await broker(harness, server, self.broker_limits)
            hres = await self.executor.finish(harness, hh)
            harness = None
            sres = await self.executor.finish(server, sh)
            server = None
        finally:
            for ep, h in ((harness, locals().get("hh")), (server, locals().get("sh"))):
                if ep is not None:
                    await self.executor.finish(ep, h)
            for t in (sub_tar, srv_tar, har_tar):
                t.unlink(missing_ok=True)
        if not (hres.cleanup_ok and sres.cleanup_ok):
            from .workers.base import CLEANUP_FAILED
            raise SandboxUnavailable(f"{CLEANUP_FAILED}: acceptance sandbox teardown not verified")
        trusted = bool(self.executor.strong_isolation)
        evidence = f"trusted harness verdict ({self.executor.name})" if trusted else \
            f"harness verdict on UNISOLATED backend ({self.executor.name}) - not trusted"
        if verdict is None:
            return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False, trusted=trusted, evidence=evidence,
                                   detail=f"no verdict from the trusted harness: {diag}\n{hres.stderr[-800:]}")
        got: dict[tuple[str, str], str] = {}
        details: dict[tuple[str, str], str] = {}
        for r in verdict:
            if not isinstance(r, dict):
                continue
            key = (str(r.get("module")), str(r.get("name")))
            outcome = str(r.get("outcome"))
            if got.get(key, "passed") == "passed":  # any failing case of a parametrised test wins
                got[key] = outcome
                if outcome != "passed":
                    details[key] = str(r.get("detail", ""))[:600]
        module_errors = [f"{k[0]}: {details.get(k, '')}" for k, v in got.items() if k[1] == "<module>"]
        missing = sorted(f"{s}::{n}" for s, n in expected if (s, n) not in got)
        bad = sorted(f"{s}::{n}={got[(s, n)]}" for s, n in expected if (s, n) in got and got[(s, n)] != "passed")
        ok = not missing and not bad and not module_errors and hres.exit_code == 0
        if ok:
            detail = f"{len(expected)} hidden tests passed in the trusted harness"
        else:
            msgs = "\n".join(f"- {k[0]}::{k[1]}: {v}" for k, v in list(details.items())[:10])
            detail = (f"missing={missing[:20]} not_passed={bad[:20]} module_errors={module_errors[:5]} "
                      f"harness_exit={hres.exit_code}\n{msgs}")
        return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=ok, detail=detail, trusted=trusted,
                               evidence=evidence)
