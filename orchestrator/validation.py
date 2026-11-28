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
from .workers.base import run_process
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
    def __init__(self, sec: SecurityConfig, approve_unlisted=None, timeout_s: float = 600,
                 scratch_dir: Path | None = None, proc_dir: Path | None = None):
        self.sec = sec
        # Validation children get durable process records (reaped on resume) and, on Windows, must be inside
        # the kill-on-close job: if containment cannot be established the run fails closed.
        self.proc_dir = Path(proc_dir) if proc_dir else None
        self.approve_unlisted = approve_unlisted  # callable(cmd) -> bool
        self.timeout_s = timeout_s
        self.scratch_dir = Path(scratch_dir) if scratch_dir else Path(tempfile.gettempdir()) / "orch-validate"

    def _proc_kwargs(self, label: str) -> dict:
        kw: dict = {"require_containment": os.name == "nt"}
        if self.proc_dir is not None:
            kw.update(proc_record=self.proc_dir / f"{uuid.uuid4().hex}.json", label=label)
        return kw

    async def run_command(self, cmd: list[str], cwd: Path) -> ValidationResult:
        if not command_allowed(cmd, self.sec.command_allowlist):
            if not (self.approve_unlisted and self.approve_unlisted(cmd)):
                return ValidationResult(command=cmd, exit_code=None, passed=False,
                                        skipped_reason="command not in allowlist and not approved")
        argv = resolve_command(cmd)
        env = build_worker_env(self.sec)
        res = await run_process(argv, cwd=str(cwd), env=env, timeout_s=self.timeout_s, **self._proc_kwargs("validate"))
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
        """Evaluate supervisor criteria on a checkout WITHOUT hidden files. Hidden acceptance tests are run
        separately by `verify_hidden` in a fresh checkout, so submission code executed here cannot reach them."""
        if hidden:
            raise ValueError("hidden files must be verified with verify_hidden() in a fresh checkout")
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

    async def verify_hidden(self, cwd: Path, hidden: dict[str, str]) -> CriterionResult:
        """Run ONLY the supervisor's hidden tests under an orchestrator-controlled harness and prove, by name,
        that every one of them executed and passed.

        Hardening against a submission that tries to neuter acceptance: `python -I` (cwd, PYTHONPATH and user
        site are not on sys.path when pytest is imported), `--noconftest` (submission conftest.py files are not
        loaded), `-c <orchestrator ini>` (submission pytest.ini/pyproject/setup.cfg are ignored) and a junit
        report written outside the checkout. Residual risk: the submission's own modules still execute when the
        tests import them (see docs/AUDIT.md, open finding on host-side validation)."""
        expected = expected_hidden_tests(hidden)
        if not expected:
            return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False, detail="hidden files define no tests")
        with hidden_files_present(cwd, hidden):
            want = {r: hashlib.sha256(c.encode("utf-8")).hexdigest() for r, c in hidden.items()}

            def drift() -> list[str]:
                bad = []
                for r, h in want.items():
                    p = safe_join(cwd, r)
                    if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != h:
                        bad.append(r)
                return bad

            # Fresh checkout: verify the injected files are byte-identical to the supervisor's originals
            # immediately before AND after the run (a rewrite during the run invalidates the result).
            before = drift()
            if before:
                return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False,
                                       detail=f"hidden files differ from the supervisor's originals: {before}")
            result = await self._run_hidden(cwd, hidden, expected)
            after = drift()
            if after:
                return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False,
                                       detail=f"hidden files were modified during the run: {after}")
            return result

    async def _run_hidden(self, cwd: Path, hidden: dict[str, str], expected: set[tuple[str, str]]) -> CriterionResult:
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex[:10]
        ini = self.scratch_dir / f"{run_id}.ini"
        xml = self.scratch_dir / f"{run_id}.xml"
        # Forward slashes: pytest's ini parser drops backslashes in Windows paths.
        ini.write_text(f"[pytest]\npythonpath = {Path(cwd).resolve().as_posix()}\n", encoding="utf-8")
        tests = [safe_relpath(r) for r in hidden if is_test_file(r)]
        argv = [sys.executable, "-I", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--noconftest",
                "-c", str(ini), "--rootdir", str(cwd), f"--junitxml={xml}", *tests]
        try:
            res = await run_process(argv, cwd=str(cwd), env=build_worker_env(self.sec), timeout_s=self.timeout_s,
                                    **self._proc_kwargs("hidden-acceptance"))
            if not xml.exists():
                return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=False,
                                       detail=f"no junit report (exit {res.returncode}): {res.stdout[-800:]}")
            got = junit_outcomes(xml.read_text(encoding="utf-8"), {s for s, _ in expected})
        finally:
            ini.unlink(missing_ok=True)
            xml.unlink(missing_ok=True)
        missing = sorted(f"{s}::{n}" for s, n in expected if (s, n) not in got)
        bad = sorted(f"{s}::{n}={o}" for (s, n), o in got.items() if (s, n) in expected and o != "passed")
        ok = not missing and not bad and res.returncode == 0
        detail = (f"{len(expected)} hidden tests verified by name" if ok else
                  f"exit={res.returncode} missing={missing[:20]} not_passed={bad[:20]}\n{res.stdout[-1200:]}")
        return CriterionResult(criterion_id=HIDDEN_CRITERION, passed=ok, detail=detail)
