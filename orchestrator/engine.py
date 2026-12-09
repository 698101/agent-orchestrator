"""Orchestration engine: plan -> delegate -> validate -> cross-review -> decide -> correct.

All progress is checkpointed in SQLite at phase boundaries so an interrupted
project resumes from the last completed phase of each task attempt.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from .lease import LeaseHeld, RepoLease
from .registry import KILL_FAILED, ProcessRegistry
from .sandbox.backend import BrokerLimits, Limits, SandboxUnavailable, build_executor, wsl_registry_kill
from .workers import base as worker_base
from .budget import BudgetExceeded, BudgetManager, IterationLimitReached
from .config import LOCAL_PROFILE, OrchestratorConfig
from .subscription import contains_secret, dedicated_codex_home, require_attestation
from .models import (
    AttemptPhase,
    AttemptSummary,
    DecisionAction,
    Plan,
    ProjectDecision,
    ProjectEvidence,
    ProjectStatus,
    ReviewIssue,
    ReviewReport,
    SecurityFinding,
    SupervisorContext,
    TaskDecision,
    TaskEvidence,
    TaskOutcome,
    TaskSpec,
    TaskStatus,
    ValidationResult,
    WorkerRequest,
    WorkerResult,
    WorkerRole,
)
from .prompts import REVIEW_SCHEMA, implement_prompt, review_prompt
from .security import (
    ApprovalDenied,
    ApprovalGate,
    ApprovalRequired,
    IntegrityMonitor,
    protected_changes,
    scan_for_live_trading,
)
from .state import StateStore
from .supervisor import MockSupervisor, Supervisor, SupervisorError, build_supervisor
from .validation import HIDDEN_CRITERION, Validator
from .workers.base import Worker, WorkerUnavailable, reap_orphans
from .worktree import GitError, GitOutputTooLarge, WorktreeManager, git, safe_relpath
from .security import build_worker_env

PACKAGE_DIR = Path(__file__).resolve().parent
EXCLUDES = [".orch/", "__pycache__/", ".pytest_cache/", "*.pyc"]
# Task ids become branch names, directory names and log file names: keep them to a strict grammar.
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STALE_LOCK_S = 120
RESERVED_CRITERIA = {HIDDEN_CRITERION}


def git_ok(cwd: Path, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True).returncode == 0


class Paused(Exception):
    pass


class SecurityHalt(Exception):
    pass


async def worker_preflight(cfg, name: str, worker) -> None:
    """Engine preflight for a real subscription worker; shared verbatim with examples/canary_f2.py."""
    from .workers.claude_code import ClaudeCodeWorker
    from .workers.codex import CodexWorker
    if isinstance(worker, (ClaudeCodeWorker, CodexWorker)):
        require_attestation(cfg.zero_spend, worker.name)
        if not cfg.sandbox.require_strong_isolation or cfg.sandbox.backend != "wsl-sandbox":
            raise WorkerUnavailable("real workers require the trusted isolated validation backend")
        if isinstance(worker, ClaudeCodeWorker):
            if (worker.cfg.test_runner not in ("sandbox", "none") or
                set(worker.cfg.review_tools.split(",")) - {"Read", "Glob", "Grep"} or
                set(worker.cfg.implement_tools.split(",")) - {"Read", "Edit", "Write", "Glob", "Grep", "Bash"}):
                raise WorkerUnavailable("Claude tools must retain the restricted file/test-runner profile")
        if isinstance(worker, CodexWorker) and (worker.cfg.runtime != "wsl" or worker.wsl is None
                                                or not worker.cfg.wsl.isolate_filesystem):
            raise WorkerUnavailable("real Codex requires WSL filesystem and process isolation")
        if isinstance(worker, CodexWorker) and not dedicated_codex_home(worker.cfg.wsl.codex_home):
            # F3: the interactive ~/.codex (personal sessions, history) must never be mounted into a run.
            raise WorkerUnavailable("real Codex requires a dedicated CODEX_HOME (workers.codex.wsl.codex_home), "
                                    "not the interactive ~/.codex")
        # Check actual auth on EVERY dispatch, including resume (never cache billing identity).
        ok, _ = await worker.check_available()
        if not ok:
            raise WorkerUnavailable(f"{name}: subscription authentication or CLI boundary check failed")


class Orchestrator:
    def __init__(
        self,
        repo: str | Path,
        config: OrchestratorConfig,
        workers: dict[str, Worker],
        *,
        config_path: str | Path | None = None,
        scenario: Plan | None = None,
        supervisor: Supervisor | None = None,
        approval_prompt: Callable[[str, str], bool] | None = None,
        echo: Callable[[str], None] | None = print,
    ):
        self.repo = Path(repo).resolve()
        self.cfg = config
        self.workers = workers
        self.scenario = scenario
        self._supervisor_override = supervisor
        self.approval_prompt = approval_prompt
        self.echo = echo
        self.state_dir = self.repo / config.state_dir
        self.logs_dir = self.state_dir / "logs"
        self.proc_dir = self.state_dir / "procs"  # durable worker process records (orphan reaping)
        self.scratch_dir = self.state_dir / "validate"  # disposable validation checkouts + harness files
        self.store = StateStore(self.state_dir / "state.db")
        self.wt = WorktreeManager(self.repo, self.state_dir / "worktrees", config.integration_branch, config.base_branch)
        self._setup_git_excludes()
        # Repository-wide execution lease lives in git's common dir: shared by every checkout and every
        # orchestrator config/state_dir that drives this repository.
        common = Path(git(self.repo, "rev-parse", "--git-common-dir"))
        self.lease_dir = (common if common.is_absolute() else self.repo / common).resolve()
        # Global per-user process registry (independent of state_dir); every child is recorded there.
        self.registry = ProcessRegistry()
        worker_base.set_registry(self.registry)
        # Where untrusted code runs (strongly isolated WSL sandbox by default; host only for trusted/dev use).
        self.executor = build_executor(config.sandbox, config.security, self.state_dir / "validate")
        self._backend_checked = False
        self._backend_lock = asyncio.Lock()
        protected = [PACKAGE_DIR] + ([Path(config_path)] if config_path else [])
        if LOCAL_PROFILE.exists():
            protected.append(LOCAL_PROFILE)  # machine profile (worker runtimes) is a control too
        trusted = self.store.control_baseline()
        self.integrity = IntegrityMonitor(protected, baseline=trusted or None)
        if not trusted:
            self.store.set_control_baseline(self.integrity.current)  # first use of this state dir: trust as-is
        # Controls (orchestrator code, config, machine profile) changed since a human last trusted them: nothing
        # runs until `orch trust-controls` reconciles. A worker's tampering can never become the new baseline.
        self.control_drift = self.integrity.drift()
        self._available: list[str] | None = None
        self._halt = False

    # ------------------------------------------------------------ utilities

    def _setup_git_excludes(self) -> None:
        common = Path(git(self.repo, "rev-parse", "--git-common-dir"))
        if not common.is_absolute():
            common = self.repo / common
        excl = common / "info" / "exclude"
        excl.parent.mkdir(parents=True, exist_ok=True)
        existing = excl.read_text(encoding="utf-8") if excl.exists() else ""
        missing = [e for e in EXCLUDES if e not in existing.splitlines()]
        if missing:
            with open(excl, "a", encoding="utf-8") as fh:
                fh.write(("\n" if existing and not existing.endswith("\n") else "") + "\n".join(missing) + "\n")

    def log(self, pid: str | None, kind: str, msg: str, data: dict | None = None) -> None:
        self.store.log_event(pid, kind, msg, data)
        if self.echo:
            self.echo(f"[{time.strftime('%H:%M:%S')}] {kind:<18} {msg}")

    def _check_pause(self, pid: str) -> None:
        if self._halt or self.store.pause_requested(pid):
            raise Paused("pause requested")

    async def available_workers(self) -> list[str]:
        if self._available is None:
            avail = []
            for name, w in self.workers.items():
                ok, info = await w.check_available()
                self.log(None, "worker_check", f"{name}: {'available' if ok else 'UNAVAILABLE'} ({info})")
                if ok:
                    avail.append(name)
            self._available = avail
        return self._available

    def _gate(self, pid: str) -> ApprovalGate:
        return ApprovalGate(self.cfg.approvals, self.store, pid, self.approval_prompt)

    def _supervisor(self, budget: BudgetManager) -> Supervisor:
        if self._supervisor_override is not None:
            return self._supervisor_override
        if self.cfg.supervisor.kind == "hybrid":
            from .supervisor.hybrid import HybridSupervisor
            from .config import HybridSupervisorConfig
            HybridSupervisorConfig.model_validate(self.cfg.supervisor.hybrid.model_dump())
            pid = budget.project_id
            async def dispatch(worker, op, round_no, step, prompt, schema, parse=None):
                return await self._dispatch_supervisor(pid, budget, worker, op, round_no, step, prompt, schema,
                                                       parse=parse)
            def validate(plan):
                self._validate_hybrid_plan(pid, plan)
            def resolve(plan, challenge):
                blob = json.dumps({"plan": plan.model_dump(), "challenge": challenge.model_dump(),
                                   "head": self.wt.head(self.wt.integration_path()),
                                   "config": self._supervisor_config()}, sort_keys=True)
                key = hashlib.sha256(blob.encode()).hexdigest()
                self.store.log_event(pid, "plan_disagreement", key, json.loads(blob))
                self._human_gate(pid).require("plan_disagreement", key,
                    "Review the plan_disagreement event with this digest (orch supervisor-calls) before approving. "
                    f"Digest {key}; {challenge.summary[:500]}")
            return HybridSupervisor(self.cfg.supervisor, dispatch, validate, resolve, self.cfg.max_project_rounds)
        return build_supervisor(self.cfg.supervisor, budget, self.scenario)

    def _supervisor_config(self):
        data = self.cfg.model_dump()
        # Renewing billing attestations must not repeat completed inference. All semantic controls stay bound.
        for key in ("claude_overage_disabled_at", "codex_overage_disabled_at"):
            data["zero_spend"].pop(key, None)
        return data

    def _human_gate(self, pid):
        policy = self.cfg.approvals.model_copy(deep=True)
        # Never let policy=auto grant model disagreement or uncertain-call replay.
        for category in ("plan_disagreement", "retry_uncertain_supervisor", "retry_failed_supervisor"):
            if policy.policy.get(category) != "deny":
                policy.policy[category] = "ask"
        return ApprovalGate(policy, self.store, pid, self.approval_prompt)

    async def _worker_preflight(self, name: str) -> None:
        await worker_preflight(self.cfg, name, self.workers[name])

    def _limit(self, pid, worker):
        # Provider output may contain tokens or prompt text. Store a fixed diagnostic only.
        self.store.provider_limit(pid, worker, "provider usage/auth limit; check account usage; manual resume only")
        self._halt = True  # stop queued tasks; active work checkpoints normally

    def _validate_hybrid_plan(self, pid, plan):
        available = self._available or list(self.workers)
        existing = {r["id"] for r in self.store.tasks(pid)}
        self._validate_plan(plan, available, existing_ids=existing)
        if not plan.tasks or len(plan.tasks) > 32:
            raise SupervisorError("hybrid plans require 1..32 tasks")
        if not plan.project_acceptance or not plan.project_hidden_files:
            raise SupervisorError("hybrid plans require project criteria and hidden tests")
        for task in plan.tasks:
            if not task.acceptance or not task.hidden_files or task.reviewer not in available:
                raise SupervisorError("hybrid tasks require acceptance, hidden tests and independent reviewers")
        for files in [plan.project_hidden_files, *(t.hidden_files for t in plan.tasks)]:
            if sum(len(v.encode()) for v in files.values()) > 128_000:
                raise SupervisorError("hidden test payload too large")
            from .validation import expected_hidden_tests
            try:
                if not expected_hidden_tests(files):
                    raise SupervisorError("hidden files must define discoverable tests")
            except (SyntaxError, ValueError, RecursionError):
                raise SupervisorError("invalid hidden-test source") from None
            for path in files:
                norm = safe_relpath(path).casefold()
                if protected_changes([norm], [".git", ".git/**", ".orch", ".orch/**",
                    self.cfg.state_dir, self.cfg.state_dir + "/**", "orchestrator.toml", ".github/workflows/**", "_orch/**"]):
                    raise SupervisorError("hidden test path conflicts with a protected control")
        if any(t.id.casefold() in {i.casefold() for i in existing} for t in plan.tasks):
            raise SupervisorError("repair plan reuses existing task IDs")

    async def _dispatch_supervisor(self, pid, budget, worker, op, round_no, step, prompt, schema, parse=None):
        """`parse(result)` raises if the output is unusable. Such a call (like a failed run) is checkpointed as
        `failed`: it is never silently reused or re-run; a retry needs a bound human approval."""
        self._check_pause(pid)
        if self.integrity.verify():
            raise SecurityHalt("controls changed before supervisor dispatch")
        if worker not in (self._available or []):
            raise WorkerUnavailable(f"{worker}: both hybrid providers must be available")
        if len(prompt.encode()) > 512_000 or contains_secret(prompt):
            raise SecurityHalt("supervisor input rejected: size limit or suspected secret")
        self.wt.ensure_integration()
        head = self.wt.head(self.wt.integration_path())
        binding = {"op": op, "round": round_no, "step": step, "worker": worker, "head": head,
                   "prompt": prompt, "schema": schema, "config": self._supervisor_config(),
                   "code": {str(Path(p).relative_to(PACKAGE_DIR)): h
                            for p, h in self.integrity.baseline.items()
                            if PACKAGE_DIR in Path(p).parents}}
        key = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        logical = f"{op}/{round_no}/{step}"  # stable identity of this supervisor step across code/config upgrades
        cp = self.store.supervisor_call(pid, key)
        if cp and cp["status"] == "complete":
            cached = WorkerResult.model_validate_json(cp["result_json"])
            if cached.ok:
                return cached
        if cp and cp["status"] == "blocked":
            raise SecurityHalt("supervisor checkpoint rejected; inspect controls/output before proceeding")
        # Recovery gates. Every approval is bound to (logical step, exact checkpoint row, its ledger id): it cannot be
        # reused by a later failure (new ledger id) or consumed by another step (different logical identity).
        unresolved = [cp] if cp and cp["status"] in ("failed", "complete", "dispatched") else []
        for r in self.store._exec("SELECT * FROM supervisor_calls WHERE project_id=? AND call_key<>? AND status IN "
                                  "('failed','dispatched','complete')", (pid, key)).fetchall():
            if r["status"] == "complete":
                try:
                    if WorkerResult.model_validate_json(r["result_json"]).ok:
                        continue
                except Exception:  # noqa: BLE001 - unreadable legacy result counts as unresolved
                    pass
            if r["logical_key"] is None:
                raise SecurityHalt("unresolved legacy supervisor checkpoint without a logical identity; inspect "
                                   "`orch supervisor-calls` and resolve it manually before resuming")
            if r["logical_key"] == logical:  # same step under a previous binding (code/config upgrade)
                unresolved.append(r)
        stale = []
        for r in unresolved:
            uncertain = r["status"] == "dispatched"
            self._human_gate(pid).require(
                "retry_uncertain_supervisor" if uncertain else "retry_failed_supervisor",
                f"{logical}|{r['call_key']}|{r['ledger_id']}",
                f"{worker} {logical}: " + ("outcome unknown (interrupted); approve only after inspecting it. "
                                           if uncertain else "failed or returned unusable output (see "
                                           "`orch supervisor-calls`). ") +
                ("Recorded under a previous code/config binding. " if r["call_key"] != key else "") +
                "Retry consumes subscription allowance.")
            if r["call_key"] != key:
                stale.append(r["call_key"])
        await self._worker_preflight(worker)
        calls = self.store._exec("SELECT COUNT(*) FROM ledger WHERE project_id=? AND source LIKE 'worker:%:supervise'",
                                 (pid,)).fetchone()[0]
        if calls >= self.cfg.budget.max_supervisor_calls:
            raise IterationLimitReached("supervisor call limit reached")
        budget.check_worker_run()
        try:
            # Count BEFORE launch, even if the process dies before returning any usage.
            with self.store.transaction():
                self.store.add_ledger(pid, source=f"worker:{worker}:supervise", model=worker,
                    billable=0, simulated=0, note=f"dispatched {op}/{round_no}/{step}; billing unverified")
                ledger_id = self.store._exec("SELECT last_insert_rowid()").fetchone()[0]
                for old in stale:  # approved above; never gates again
                    self.store._exec("UPDATE supervisor_calls SET status='superseded' WHERE project_id=? "
                                     "AND call_key=?", (pid, old))
                self.store.save_supervisor_call(pid, key, worker, "dispatched", ledger_id=ledger_id,
                                                logical_key=logical)
            async with self._scratch(head) as path:
                req = WorkerRequest(task_id=f"supervisor-{op}-{step}", attempt=round_no,
                    role=WorkerRole.SUPERVISE, read_only=True, prompt=prompt, workdir=str(path),
                    output_schema=schema, timeout_s=self.cfg.supervisor.hybrid.timeout_s,
                    proc_dir=str(self.proc_dir))  # no raw supervisor logs (may contain secrets)
                res = await self.workers[worker].run(req)
                res.worker = worker  # identity is engine-owned, never accepted from output
                changed = self.wt.head(path) != head or bool(self.wt.status_porcelain(path))
                unsafe = changed or bool(self.integrity.verify()) or contains_secret(res.model_dump_json())
                status = "blocked" if unsafe else ("unavailable" if res.rate_limited else "complete")
                if status == "complete" and not res.ok:
                    status = "failed"
                elif status == "complete" and parse is not None:
                    try:
                        parse(res)
                    except SecurityHalt:
                        raise
                    except Exception:
                        status = "failed"
                with self.store.transaction():
                    self.store._exec("UPDATE ledger SET input_tokens=?,output_tokens=?,cache_read_tokens=?,"
                        "cache_write_tokens=?,note=? WHERE id=?",
                        (res.usage.input_tokens, res.usage.output_tokens, res.usage.cache_read_tokens,
                         res.usage.cache_write_tokens, f"{status}; subscription billing unverified", ledger_id))
                    self.store.save_supervisor_call(pid, key, worker, status,
                        res.model_dump() if status in ("complete", "failed") else None, ledger_id, logical_key=logical)
                if unsafe:
                    raise SecurityHalt("supervisor modified files/controls or returned suspected secrets")
                if res.rate_limited:
                    self._limit(pid, worker)
                    raise WorkerUnavailable(f"{worker}: provider usage/auth limit; manual resume required")
                if status == "failed":
                    raise SupervisorError(f"{worker} {op}/{step}: failed or unusable output; inspect with "
                                          "`orch supervisor-calls`, then `orch resume` asks before retrying")
                self.store.clear_provider_limit(pid, worker)
                return res
        finally:
            budget.release_worker_run()

    def _record_worker(self, budget: BudgetManager, role: str, res) -> None:
        if res.ok:
            self.store.clear_provider_limit(budget.project_id, res.worker)
        budget.record(f"worker:{res.worker}:{role}", res.worker, res.usage, billable=False, simulated=False,
                      cost_usd=res.notional_cost_usd or 0.0, note=f"ok={res.ok} {res.duration_s:.0f}s")

    # ------------------------------------------------------------ public API

    async def start(self, objective: str) -> str:
        pid = self.store.create_project(objective)
        self.log(pid, "project_created", f"{pid}: {objective}")
        await self.run(pid)
        return pid

    def recover(self, pid: str) -> None:
        """Make an interrupted project safe to resume: clear stale git locks and note in-flight attempts."""
        common = Path(git(self.repo, "rev-parse", "--git-common-dir"))
        if not common.is_absolute():
            common = self.repo / common
        owned = self.wt.dir.resolve()
        for lock in (common / "worktrees").glob("*/index.lock"):
            try:
                target = Path((lock.parent / "gitdir").read_text(encoding="utf-8").strip()).resolve()
            except OSError:
                continue
            if owned not in target.parents:
                continue  # not an orchestrator worktree (e.g. the user's): never touch
            if time.time() - lock.stat().st_mtime < STALE_LOCK_S:
                self.log(pid, "recovery", f"git lock {lock} is recent; leaving it")
                continue
            lock.unlink(missing_ok=True)
            self.log(pid, "recovery", f"removed stale git lock {lock}")
        for t in self.store.tasks(pid):
            if t["status"] == TaskStatus.RUNNING.value:
                a = self.store.attempt(pid, t["id"], t["attempts"])
                phase = a["phase"] if a else "none"
                self.log(pid, "recovery", f"task {t['id']} attempt {t['attempts']} will resume from phase '{phase}'")
        self.store.request_pause(pid, False)

    async def resume(self, pid: str) -> None:
        row = self.store.get_project(pid)
        if row is None:
            raise KeyError(pid)
        if row["status"] == ProjectStatus.COMPLETED.value:
            self.log(pid, "resume", "project already completed")
            return
        lease = self._acquire_lease(pid)
        if lease is None:
            return
        try:
            self.recover(pid)
            if not await self._reap_all(pid):
                return
            await self._run(pid)
        finally:
            lease.release()

    async def _reap_all(self, pid: str) -> bool:
        """Orphan cleanup run under the repository lease at EVERY entry point (start, run, resume, promote).

        Uses the global process registry (all state folders, all repositories of this user) plus legacy
        per-state records. Entries owned by a live orchestrator are never touched. Returns False -- and blocks the
        project -- if any orphan could not be confirmed dead."""
        reaped = await self.registry.reap(wsl_registry_kill)
        reaped += await reap_orphans(self.proc_dir, build_worker_env(self.cfg.security))
        for msg in reaped:
            self.log(pid, "recovery", msg)
        failed = [m for m in reaped if m.startswith(KILL_FAILED)]
        if failed:
            # Never reset, validate or start a replacement while an old process may still be writing.
            self.store.set_project_status(pid, ProjectStatus.WORKER_UNAVAILABLE,
                                          f"recovery stopped: previous processes not confirmed dead: {failed}")
            self.log(pid, "recovery_blocked", "stop the listed processes (or fix the kill command), then resume")
            return False
        pruned = self.wt.prune_scratch(self.scratch_dir)
        if pruned:
            self.log(pid, "recovery", f"removed {pruned} stale validation checkout(s)")
        return True

    # ------------------------------------------------------------ main loop

    def _acquire_lease(self, pid: str) -> RepoLease | None:
        """One orchestrator process per repository (prevents two resumes driving the same attempt)."""
        lease = RepoLease(self.lease_dir)
        try:
            lease.acquire()
            return lease
        except LeaseHeld as exc:
            self.log(pid, "lease_held", f"{exc}; refusing to start a second run")
            return None

    async def run(self, pid: str) -> None:
        lease = self._acquire_lease(pid)
        if lease is None:
            return
        try:
            if not await self._reap_all(pid):
                return
            await self._run(pid)
        finally:
            lease.release()

    def trust_controls(self) -> list[str]:
        """Human reconciliation: accept the current orchestrator controls as the trusted baseline."""
        changed = self.integrity.drift()
        self.store.set_control_baseline(self.integrity.current)
        self.integrity.baseline = dict(self.integrity.current)
        self.control_drift = []
        self.store.log_event(None, "controls_trusted", f"control baseline re-trusted; changed: {changed}")
        return changed

    async def _run(self, pid: str) -> None:
        store = self.store
        if self.control_drift:
            store.set_project_status(pid, ProjectStatus.AWAITING_APPROVAL,
                                     f"security halt: orchestrator controls changed since last trusted: {self.control_drift}")
            self.log(pid, "security_halt", f"controls changed since last trusted {self.control_drift}; review them, "
                     "then run `orch trust-controls`")
            return
        store.request_pause(pid, False)
        store.set_project_status(pid, ProjectStatus.RUNNING)
        budget = BudgetManager(self.cfg.budget, store, pid)
        for msg in budget.recover():  # reservations left by a crashed process: release unsent, keep uncertain
            self.log(pid, "budget_recovery", msg)
        self._halt = False
        self._available = None
        try:
            if self.cfg.supervisor.anthropic.enabled or self.cfg.supervisor.anthropic.transport == "live":
                raise SupervisorError("live Fable is prohibited by zero-spend policy")
            supervisor = self._supervisor(budget)
            for name in self.workers:
                await self._worker_preflight(name)
            available = await self.available_workers()
            if not available:
                raise WorkerUnavailable("no workers available")
            plan = store.get_plan(pid)
            if plan is None:
                objective = store.get_project(pid)["objective"]
                self.wt.ensure_integration()
                files = git(self.wt.integration_path(), "ls-files").splitlines()
                plan = await supervisor.plan(objective, SupervisorContext(available_workers=available, repo_files=files))
                self._validate_plan(plan, available)
                store.save_plan_with_tasks(pid, plan, 1)
                self.log(pid, "plan", f"{len(plan.tasks)} task(s): " + ", ".join(
                    f"{t.id}[{t.assignee}->review:{t.reviewer}]" for t in plan.tasks))
            elif hasattr(supervisor, "set_plan_context"):
                supervisor.set_plan_context(plan)  # type: ignore[attr-defined]
            async with self.wt.lock:
                self.wt.ensure_integration()
            await self._schedule(pid, plan, supervisor, budget)
        except Paused as exc:
            store.set_project_status(pid, ProjectStatus.PAUSED, str(exc))
            self.log(pid, "paused", str(exc))
        except (BudgetExceeded, IterationLimitReached) as exc:
            store.set_project_status(pid, ProjectStatus.SUSPENDED_BUDGET, str(exc))
            self.log(pid, "budget_suspend", str(exc))
        except ApprovalRequired as exc:
            store.set_project_status(pid, ProjectStatus.AWAITING_APPROVAL, str(exc))
            self.log(pid, "awaiting_approval", f"{exc} -> run `orch approve {exc.approval_id}` then `orch resume`")
        except WorkerUnavailable as exc:
            store.set_project_status(pid, ProjectStatus.WORKER_UNAVAILABLE, str(exc))
            self.log(pid, "worker_unavailable", f"{exc} (respecting provider limits; resume later)")
        except SecurityHalt as exc:
            store.set_project_status(pid, ProjectStatus.AWAITING_APPROVAL, f"security halt: {exc}")
            self.log(pid, "security_halt", str(exc))
        except (SupervisorError, GitError, ApprovalDenied) as exc:
            store.set_project_status(pid, ProjectStatus.FAILED, f"{type(exc).__name__}: {exc}")
            self.log(pid, "error", f"{type(exc).__name__}: {exc}")
        except (asyncio.CancelledError, KeyboardInterrupt):
            store.set_project_status(pid, ProjectStatus.PAUSED, "interrupted")
            self.log(pid, "interrupted", "run interrupted; state checkpointed, use `orch resume`")
            raise

    def _validate_plan(self, plan: Plan, available: list[str], existing_ids: set[str] | None = None) -> None:
        existing_ids = existing_ids or set()
        ids = [t.id for t in plan.tasks]
        if len(set(ids)) != len(ids):
            raise SupervisorError("plan has duplicate task ids")
        for i in ids:
            self._check_task_id(i)
        folded = [i.casefold() for i in ids]
        if len(set(folded)) != len(folded):  # Windows/macOS filesystems are case-insensitive
            raise SupervisorError(f"task ids must be unique ignoring case: {ids}")
        for t in plan.tasks:
            if not 1 <= t.max_attempts <= self.cfg.max_task_attempts:
                raise SupervisorError("task attempt limit outside engine bounds")
            if t.assignee not in available:
                raise SupervisorError(f"task {t.id} assigned to unavailable worker {t.assignee}")
            if t.reviewer == t.assignee:
                raise SupervisorError(f"task {t.id}: reviewer must differ from implementer")
            for d in t.depends_on:
                if d not in ids and d not in existing_ids:
                    raise SupervisorError(f"task {t.id} depends on unknown task {d}")
        pending = {t.id: set(t.depends_on) - existing_ids for t in plan.tasks}
        while pending:
            ready = {tid for tid, deps in pending.items() if not deps}
            if not ready:
                raise SupervisorError("plan dependency cycle")
            pending = {tid: deps - ready for tid, deps in pending.items() if tid not in ready}
        for rel in [r for t in plan.tasks for r in t.hidden_files] + list(plan.project_hidden_files):
            try:
                safe_relpath(rel)
            except PermissionError as exc:
                raise SupervisorError(f"unsafe hidden file path: {exc}") from None
        for t in plan.tasks:
            self._check_criteria(t.id, t.acceptance)
        self._check_criteria("project", plan.project_acceptance)
        for c in [c for t in plan.tasks for c in t.acceptance] + plan.project_acceptance:
            if c.check == "command" and not c.command:
                raise SupervisorError(f"criterion {c.id} has no command")

    @staticmethod
    def _check_criteria(owner: str, criteria) -> None:
        ids = [c.id for c in criteria]
        if len(set(ids)) != len(ids):
            raise SupervisorError(f"{owner}: duplicate acceptance criterion ids {ids}")
        reserved = [i for i in ids if i in RESERVED_CRITERIA]
        if reserved:
            raise SupervisorError(f"{owner}: criterion ids {reserved} are reserved for the orchestrator")

    @staticmethod
    def _check_task_id(tid: str) -> None:
        if not TASK_ID_RE.fullmatch(tid):
            raise SupervisorError(f"invalid task id {tid!r}: must match {TASK_ID_RE.pattern}")

    async def _schedule(self, pid: str, plan: Plan, supervisor: Supervisor, budget: BudgetManager) -> None:
        sem = asyncio.Semaphore(max(1, self.cfg.max_concurrency))

        async def guarded(tid: str) -> None:
            async with sem:
                await self._run_task(pid, tid, supervisor, budget)

        while True:
            self._check_pause(pid)
            rows = self.store.tasks(pid)
            status = {r["id"]: r["status"] for r in rows}
            if any(s == TaskStatus.BLOCKED.value for s in status.values()):
                blocked = [t for t, s in status.items() if s == TaskStatus.BLOCKED.value]
                self.store.set_project_status(pid, ProjectStatus.AWAITING_APPROVAL, f"blocked tasks need a human: {blocked}")
                self.log(pid, "blocked", f"tasks {blocked} escalated; inspect with `orch status`")
                return
            ready: list[str] = []
            for r in rows:
                if r["status"] not in (TaskStatus.PENDING.value, TaskStatus.RUNNING.value):
                    continue
                deps = TaskSpec.model_validate_json(r["spec_json"]).depends_on
                if any(status.get(d) == TaskStatus.FAILED.value for d in deps):
                    self.store.update_task(pid, r["id"], status=TaskStatus.FAILED)
                    status[r["id"]] = TaskStatus.FAILED.value  # keep the local view current (no false "deadlock")
                    self.log(pid, "task_failed", f"{r['id']}: dependency failed")
                    continue
                if all(status.get(d) == TaskStatus.ACCEPTED.value for d in deps):
                    ready.append(r["id"])
            if ready:
                results = await asyncio.gather(*(guarded(t) for t in ready), return_exceptions=True)
                errors = [res for res in results if isinstance(res, BaseException)]
                if errors:
                    # A provider limit takes precedence over queued siblings observing the pause flag.
                    raise next((e for e in errors if not isinstance(e, Paused)), errors[0])
                continue
            if any(s in (TaskStatus.PENDING.value, TaskStatus.RUNNING.value) for s in status.values()):
                raise SupervisorError("deadlock: pending tasks with unsatisfiable dependencies")
            decision = await self._final_assessment(pid, plan, supervisor)
            if decision.complete:
                return
            if decision.new_tasks:
                rnd = self.store.get_project(pid)["round"] + 1
                if rnd > self.cfg.max_project_rounds:
                    raise SupervisorError("engine project round limit reached")
                available = await self.available_workers()
                existing_ids = {r["id"].casefold() for r in self.store.tasks(pid)}
                batch: list[TaskSpec] = []
                for t in decision.new_tasks:  # validate the WHOLE batch before writing anything
                    self._check_task_id(t.id)
                    for rel in t.hidden_files:
                        try:
                            safe_relpath(rel)
                        except PermissionError as exc:
                            raise SupervisorError(f"unsafe hidden file path: {exc}") from None
                    self._check_criteria(t.id, t.acceptance)
                    if t.id.casefold() in existing_ids or t.id.casefold() in {b.id.casefold() for b in batch}:
                        raise SupervisorError(f"supervisor re-used task id {t.id}")
                    batch.append(self._default_assign(t, available))
                self._validate_plan(Plan(objective=plan.objective, tasks=batch), available,
                                    existing_ids={r["id"] for r in self.store.tasks(pid)})
                self.store.add_round_tasks(pid, rnd, batch)  # round + all tasks in one transaction
                for t in batch:
                    self.log(pid, "task_added", f"round {rnd}: {t.id} -> {t.assignee}")
                continue
            self.store.set_project_status(pid, ProjectStatus.FAILED, decision.rationale)
            self.log(pid, "project_failed", decision.rationale)
            return

    def _default_assign(self, t: TaskSpec, available: list[str]) -> TaskSpec:
        t = t.model_copy(deep=True)
        if t.assignee not in available:
            pref = self.cfg.supervisor.prefer.get("implement")
            t.assignee = pref if pref in available else available[0]
        if t.reviewer in (None, t.assignee) or t.reviewer not in available:
            t.reviewer = next((w for w in available if w != t.assignee), None)
        return t

    # ------------------------------------------------------------ one task

    async def _run_task(self, pid: str, tid: str, supervisor: Supervisor, budget: BudgetManager) -> None:
        while True:
            row = self.store.task(pid, tid)
            if row["status"] not in (TaskStatus.PENDING.value, TaskStatus.RUNNING.value):
                return
            spec = TaskSpec.model_validate_json(row["spec_json"])
            n = row["attempts"]
            existing = self.store.attempt(pid, tid, n) if n else None
            resume_phase = None
            if existing is not None and existing["phase"] == AttemptPhase.DECIDED.value and existing["decision_json"]:
                # Task is still pending/running although attempt n was decided: its effects (merge, status,
                # corrective instructions) may not have been applied before a crash or approval pause.
                decision = TaskDecision.model_validate_json(existing["decision_json"])
                self.log(pid, "decision_resume", f"{tid} attempt {n}: applying persisted {decision.action.value}")
                decision = await self._apply_decision(pid, spec, n, decision, existing["implementer"],
                                                      existing["reviewer"], existing["head_sha"])
                if decision.action != DecisionAction.REVISE:
                    return
                row = self.store.task(pid, tid)
            if existing is not None and existing["phase"] not in (AttemptPhase.DECIDED.value, AttemptPhase.INTERRUPTED.value):
                resume_phase = AttemptPhase(existing["phase"])
                implementer, reviewer = existing["implementer"], existing["reviewer"]
                self.log(pid, "attempt_resume", f"{tid} attempt {n} resuming from {resume_phase.value}")
            else:
                if n >= spec.max_attempts:  # belt and braces: never start an attempt beyond the limit
                    self.store.update_task(pid, tid, status=TaskStatus.FAILED)
                    self.log(pid, "task_failed", f"{tid}: attempt limit {spec.max_attempts} reached")
                    return
                n += 1
                implementer = row["implementer"] or spec.assignee
                reviewer = row["reviewer"] or spec.reviewer
            decision = await self._run_attempt(pid, spec, n, implementer, reviewer, row["pending_instructions"] or "",
                                               resume_phase, supervisor, budget)
            head_sha = self.store.attempt(pid, tid, n)["head_sha"]
            decision = await self._apply_decision(pid, spec, n, decision, implementer, reviewer, head_sha)
            if decision.action == DecisionAction.REVISE:
                continue
            return

    def _preserve_partial(self, pid: str, tid: str, attempt: int, path: Path) -> None:
        """Save interrupted source bytes before reset. Never execute or automatically reapply this artifact."""
        import os
        import uuid
        import zipfile
        from .worktree import safe_join
        directory = self.state_dir / "recovery" / pid
        directory.mkdir(parents=True, exist_ok=True)
        artifact = directory / f"{tid}-a{attempt}-{uuid.uuid4().hex[:12]}.zip"
        temporary = artifact.with_suffix(".partial")
        total = 0
        # Index + untracked source, excluding ignored build output, .git and .orch.
        names = git(path, "ls-files", "-z", "-co", "--exclude-standard", strip=False).split("\0")
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name in sorted(set(n for n in names if n)):
                    if protected_changes([name.casefold()], [".git", ".git/**", ".orch", ".orch/**"]):
                        continue
                    target = safe_join(path, name)  # symlink/junction/path escapes fail closed
                    if not target.is_file():
                        continue  # deletions are recorded by the binary patch below
                    total += target.stat().st_size
                    if total > 200_000_000:
                        raise SecurityHalt("partial-work recovery exceeds 200 MB; worktree retained, reset refused")
                    archive.write(target, arcname="source/" + name.replace("\\", "/"))
                archive.writestr("changes.patch", git(path, "diff", "HEAD", "--binary", strip=False))
            os.replace(temporary, artifact)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        self.store.log_event(pid, "partial_work_preserved", str(artifact), {"task": tid, "attempt": attempt})

    async def _run_attempt(self, pid: str, spec: TaskSpec, n: int, implementer: str, reviewer: str | None,
                           feedback: str, resume_phase: AttemptPhase | None, supervisor: Supervisor,
                           budget: BudgetManager) -> TaskDecision:
        tid = spec.id
        gate = self._gate(pid)
        available = await self.available_workers()
        if implementer not in self.workers or implementer not in available:
            raise WorkerUnavailable(f"implementer {implementer} unavailable for {tid}")
        if reviewer == implementer:
            reviewer = next((w for w in available if w != implementer), None)  # enforce independence
        async with self.wt.lock:
            branch, path = self.wt.ensure_task(pid, tid)
        log_base = self.logs_dir / pid / f"{tid}-a{n}"
        ev: TaskEvidence

        # ---------------- phase: implement
        if resume_phase in (None, AttemptPhase.STARTED):
            self._check_pause(pid)
            budget.check_worker_run()
            if resume_phase == AttemptPhase.STARTED:
                base_sha = self.store.attempt(pid, tid, n)["base_sha"]
                gate.require("reset_worktree", f"{pid}/{tid}/{n}", f"discard partial work in {path}")
                self._preserve_partial(pid, tid, n, path)
                self.wt.discard_uncommitted(path, base_sha)  # back to the attempt's base, not current HEAD
            else:
                async with self.wt.lock:
                    if not self.wt.rebase_task_on_integration(path):
                        self.store.update_task(pid, tid, status=TaskStatus.BLOCKED)
                        raise SecurityHalt(f"{tid}: cannot merge integration branch into task branch (conflict)")
                base_sha = self.wt.head(path)
                self.store.start_attempt(pid, tid, n, implementer, reviewer, base_sha)
                self.store.update_task(pid, tid, status=TaskStatus.RUNNING, attempts=n, implementer=implementer,
                                       reviewer=reviewer, branch=branch, worktree=str(path))
            self.log(pid, "implement", f"{tid} attempt {n} -> {implementer}")
            req = WorkerRequest(task_id=tid, attempt=n, role=WorkerRole.IMPLEMENT,
                                prompt=implement_prompt(spec, n, feedback, self.workers[implementer].test_hint
                                                        or self.cfg.workers.test_command_hint),
                                workdir=str(path), timeout_s=self.cfg.workers.timeout_s,
                                log_path=str(log_base) + f"-implement-{implementer}.log",
                                proc_dir=str(self.proc_dir))
            try:
                await self._worker_preflight(implementer)
                res = await self.workers[implementer].run(req)
            finally:
                budget.release_worker_run()
            if res.rate_limited:
                self._record_worker(budget, "implement", res)
                self._limit(pid, implementer)
                raise WorkerUnavailable(f"{implementer}: provider usage/auth limit")
            ev = TaskEvidence(task=spec, attempt=n, implementer=implementer, reviewer=reviewer,
                              implementer_ok=res.ok, implementer_message=res.final_message or (res.error or ""),
                              available_workers=available)
            # Usage AND the WORKED checkpoint commit together: a crash can never leave a charged, finished run
            # marked STARTED (which would discard its work and run the worker again).
            with self.store.transaction():
                self._record_worker(budget, "implement", res)
                self.store.update_attempt(pid, tid, n, phase=AttemptPhase.WORKED, evidence=ev)
            self.log(pid, "worked", f"{tid} attempt {n}: ok={res.ok} {res.duration_s:.0f}s tokens={res.usage.total}"
                     + (f" denials={len(res.permission_denials)}" if res.permission_denials else ""))
        if resume_phase in (None, AttemptPhase.STARTED, AttemptPhase.WORKED):
            arow0 = self.store.attempt(pid, tid, n)
            base_sha = arow0["base_sha"]
            if resume_phase == AttemptPhase.WORKED:
                ev = TaskEvidence.model_validate_json(arow0["evidence_json"])
                self.log(pid, "attempt_resume", f"{tid} attempt {n}: worker already finished; checking and committing")
            # Idempotent: checks look at base..HEAD plus uncommitted changes; commit is a no-op if nothing is left.
            prior = list(ev.security)
            new = self._post_run_checks(pid, path, base_sha, f"implementer {implementer}", tid=tid, n=n, ev=ev)
            ev.security = prior + [f for f in new if f not in prior]  # resume keeps findings recorded earlier
            head = self.wt.commit_all(path, f"[orch] {tid} attempt {n} by {implementer}") or self.wt.head(path)
            self.store.update_attempt(pid, tid, n, phase=AttemptPhase.IMPLEMENTED, head_sha=head, evidence=ev)
            self.log(pid, "implemented", f"{tid} attempt {n}: committed {head[:10]}")
        else:
            ev = TaskEvidence.model_validate_json(self.store.attempt(pid, tid, n)["evidence_json"])
        arow = self.store.attempt(pid, tid, n)
        base_sha, head = arow["base_sha"], arow["head_sha"]

        # ---------------- phase: validate
        cmd_criteria = [c for c in spec.acceptance if c.check in ("command", "files_exist")]
        if resume_phase in (None, AttemptPhase.STARTED, AttemptPhase.WORKED, AttemptPhase.IMPLEMENTED):
            self._check_pause(pid)
            ev.changed_files = self.wt.changed_files(path, base_sha, head)
            try:
                ev.diff = self.wt.diff(path, base_sha, head)
            except GitOutputTooLarge as exc:
                # Explicit rejection: a truncated diff could hide security-relevant changes from the scans.
                ev.diff = ""
                ev.security.append(SecurityFinding(kind="submission_too_large", detail=str(exc)))
                self.log(pid, "security", f"{tid} attempt {n}: diff exceeds the evidence limit; escalating")
            for f in scan_for_live_trading(ev.diff):
                if not gate.check("live_trading_code", f"{tid}/{n}/{f.detail[:40]}", f.detail):
                    ev.security.append(f)
            await self._ensure_backend(pid)
            validator = self._validator(approve_unlisted=lambda c: gate.check(
                "run_unlisted_command", " ".join(c), f"run {' '.join(c)}"))
            # Validate a disposable checkout of exactly the committed head: hidden files are injected there,
            # never into the task worktree, and nothing survives an interrupted run.
            async with self._scratch(head) as vdir:
                crit, runs = await validator.evaluate(cmd_criteria, vdir, {}, None, ev.security)
            if spec.hidden_files:
                # Fresh checkout: nothing the submission ran above can have touched it.
                async with self._scratch(head) as hdir:
                    crit.append(await validator.verify_hidden(hdir, spec.hidden_files))
            ev.criteria, ev.validation = crit, runs
            passed = sum(c.passed for c in crit)
            self.log(pid, "validated", f"{tid} attempt {n}: {passed}/{len(crit)} automated criteria passed; "
                     f"files changed: {ev.changed_files}")
            self.store.update_attempt(pid, tid, n, phase=AttemptPhase.VALIDATED, evidence=ev)

        # ---------------- phase: independent review
        if resume_phase == AttemptPhase.REVIEWED and ev.review is not None and ev.review.valid:
            want = self._review_binding(spec, n, implementer, reviewer, ev, head)
            have = {"reviewed_sha": ev.review.reviewed_sha, "reviewer": ev.review.reviewer,
                    "config_hash": ev.review.config_hash}
            if have != {k: want[k] for k in have}:
                self.log(pid, "review_invalidated", f"{tid} attempt {n}: persisted review binding {have} no longer "
                         f"matches (commit {head[:10]}, reviewer {reviewer}, current config); reviewing again")
                self.store.save_review_checkpoint(pid, tid, n, None)
                resume_phase = AttemptPhase.VALIDATED
        if resume_phase in (None, AttemptPhase.STARTED, AttemptPhase.WORKED, AttemptPhase.IMPLEMENTED,
                            AttemptPhase.VALIDATED):
            self._check_pause(pid)
            ev.review = await self._review(pid, spec, n, implementer, reviewer, path, ev, budget, log_base, head)
            self.store.update_attempt(pid, tid, n, phase=AttemptPhase.REVIEWED, evidence=ev)

        # ---------------- phase: supervisor decision
        self._check_pause(pid)
        other = [c for c in spec.acceptance if c.check in ("review_approved", "no_security_findings")]
        crit2, _ = await Validator(self.cfg.security).evaluate(other, path, {}, ev.review, ev.security)
        replace = {x.criterion_id for x in crit2} - RESERVED_CRITERIA  # ids are unique; reserved ids never replaced
        ev.criteria = [c for c in ev.criteria if c.criterion_id not in replace] + crit2
        ev.history = self._history(pid, tid, n)
        decision = None
        if self.cfg.supervisor.routine_local_decisions:
            # Routine correction (failed tests, blocking review issues) needs no supervisor judgement: build the
            # corrective instructions deterministically and save the (paid) supervisor call for acceptance,
            # escalation and project assessment.
            local = await MockSupervisor(self.cfg.supervisor).assess_task(ev)
            if local.action == DecisionAction.REVISE:
                decision = local.model_copy(update={"rationale": "routine revise (decided locally, no supervisor "
                                                                 "call): " + local.rationale})
        if decision is None:
            decision = await supervisor.assess_task(ev)
        decision = self._sanitize_decision(decision, available, implementer, reviewer)
        decision = self._enforce_invariants(ev, decision)
        self.store.update_attempt(pid, tid, n, phase=AttemptPhase.DECIDED, evidence=ev, decision=decision)
        self.store.update_task(pid, tid, last_decision_json=decision.model_dump_json())
        self.log(pid, "decision", f"{tid} attempt {n}: {decision.action.value.upper()} - {decision.rationale}")
        return decision

    def _enforce_invariants(self, ev: TaskEvidence, d: TaskDecision) -> TaskDecision:
        """Deterministic gates that no supervisor (mock or LLM) can override."""
        if d.action == DecisionAction.REVISE and ev.attempt >= ev.task.max_attempts:
            return TaskDecision(action=DecisionAction.FAIL,
                                rationale=f"orchestrator invariant: attempt limit {ev.task.max_attempts} reached "
                                          f"(supervisor asked to revise: {d.rationale})")
        if d.action != DecisionAction.ACCEPT:
            return d
        problems = []
        violations = [s.detail for s in ev.security if s.severity == "violation"]
        if violations:
            problems.append(f"security violations: {violations}")
        if not ev.implementer_ok:
            problems.append("implementer run did not succeed")
        failed = [c.criterion_id for c in ev.criteria if not c.passed]
        if failed:
            problems.append(f"failed criteria: {failed}")
        review_missing = ev.review is None or not ev.review.valid
        if ev.reviewer is None:
            problems.append("no independent reviewer was available")
        elif review_missing:
            problems.append("no valid independent review was obtained")
        elif not ev.review.approved:
            problems.append("independent reviewer did not approve")
        if ev.review is not None and ev.review.blocking_issues(include_medium=False):
            problems.append("independent review has high/critical issues")
        untrusted = False
        if self.cfg.sandbox.require_strong_isolation:
            hidden = [c for c in ev.criteria if c.criterion_id == HIDDEN_CRITERION]
            if not hidden or not hidden[0].trusted:
                untrusted = True
                problems.append("no trusted acceptance verdict (isolated hidden-test harness) for this task")
        if not problems:
            return d
        rationale = "orchestrator invariant overrode supervisor ACCEPT: " + "; ".join(problems)
        if violations or ev.reviewer is None or review_missing or untrusted:  # needs a human, not a new attempt
            return TaskDecision(action=DecisionAction.ESCALATE, rationale=rationale)
        if ev.attempt >= ev.task.max_attempts:
            return TaskDecision(action=DecisionAction.FAIL, rationale=rationale)
        return TaskDecision(action=DecisionAction.REVISE, rationale=rationale, assignee=ev.implementer,
                            reviewer=ev.reviewer,
                            corrective_instructions="Fix the following before resubmitting:\n- " + "\n- ".join(problems))

    async def _apply_decision(self, pid: str, spec: TaskSpec, n: int, decision: TaskDecision, implementer: str,
                              reviewer: str | None, head_sha: str | None) -> TaskDecision:
        """Apply a persisted decision's effects. Idempotent: safe to repeat after a crash or an approval pause
        (the merge is skipped when the validated commit is already part of the integration branch)."""
        tid = spec.id
        if decision.action == DecisionAction.ACCEPT:
            self._gate(pid).require("merge_to_integration", f"{pid}/{tid}",
                                    f"merge {tid} @ {str(head_sha)[:10]} into {self.wt.integration_branch}")
            async with self.wt.lock:
                integ = self.wt.ensure_integration()
                already = bool(head_sha) and git_ok(integ, "merge-base", "--is-ancestor", head_sha, "HEAD")
                try:
                    # Merge the exact validated and reviewed commit, never the mutable branch tip.
                    sha = self.wt.head(integ) if already else self.wt.merge_into_integration(
                        head_sha, f"[orch] accept {tid} (attempt {n})")
                except GitError as exc:
                    self.store.update_task(pid, tid, status=TaskStatus.BLOCKED)
                    self.log(pid, "merge_conflict", str(exc))
                    return TaskDecision(action=DecisionAction.ESCALATE, rationale=str(exc))
            self.store.update_task(pid, tid, status=TaskStatus.ACCEPTED)
            self.log(pid, "merged", f"{tid} -> {self.wt.integration_branch} @ {sha[:10]}"
                     + (" (already merged)" if already else ""))
        elif decision.action == DecisionAction.REVISE:
            self.store.update_task(pid, tid, pending_instructions=decision.corrective_instructions,
                                   implementer=decision.assignee or implementer,
                                   reviewer=decision.reviewer or reviewer)
        elif decision.action == DecisionAction.FAIL:
            self.store.update_task(pid, tid, status=TaskStatus.FAILED)
        elif decision.action == DecisionAction.ESCALATE:
            self.store.update_task(pid, tid, status=TaskStatus.BLOCKED)
        return decision

    def _validator(self, approve_unlisted=None) -> Validator:
        sb = self.cfg.sandbox
        return Validator(self.cfg.security, approve_unlisted=approve_unlisted, scratch_dir=self.scratch_dir,
                         proc_dir=self.proc_dir, executor=self.executor,
                         limits=Limits(wall_s=sb.wall_s, mem_mb=sb.mem_mb, tasks=sb.tasks,
                                       stdout_bytes=sb.stdout_bytes, stderr_bytes=sb.stderr_bytes),
                         broker_limits=BrokerLimits(max_calls=sb.rpc_max_calls, per_call_s=sb.rpc_call_timeout_s,
                                                    max_line_bytes=sb.rpc_max_line_bytes, wall_s=sb.wall_s))

    async def _ensure_backend(self, pid: str) -> None:
        """Fail closed unless the configured backend can actually enforce its guarantees."""
        async with self._backend_lock:
            await self._ensure_backend_locked(pid)

    async def _ensure_backend_locked(self, pid: str) -> None:
        if self._backend_checked:
            return
        if not self.executor.strong_isolation:
            self._gate(pid).require("unsafe_host_validation", f"{pid}/host",
                                    "run submission code on the Windows host WITHOUT isolation")
            self.executor.authorized = True  # only after the approval gate
            self.log(pid, "unsafe_backend", "validation runs on the host without isolation (trusted workloads only)")
        else:
            probe = await self.executor.probe()
            blockers = []
            if not probe.get("ok"):
                blockers.append(f"sandbox probe failed: {probe.get('error') or probe}")
            if not probe.get("limits_enforceable"):
                blockers.append("cgroup memory/pids limits are not enforced for the sandbox slice")
            if self.cfg.sandbox.toolchain not in (probe.get("toolchains") or []):
                blockers.append(f"sandbox toolchain {self.cfg.sandbox.toolchain!r} not installed "
                                "(run `py -m orchestrator sandbox setup`)")
            if blockers:
                raise SandboxUnavailable("isolated validation unavailable: " + "; ".join(blockers))
            gc = await self.executor.call({"op": "gc", "min_age_s": 600}, timeout=60)
            if gc.get("removed"):
                self.log(pid, "recovery", f"removed {len(gc['removed'])} stale sandbox scratch dir(s)")
            self.log(pid, "sandbox", f"isolated backend ready: bwrap={probe.get('bwrap')} "
                     f"controllers={probe.get('delegated_controllers')} python={probe.get('python')}")
        self._backend_checked = True

    @asynccontextmanager
    async def _scratch(self, ref: str):
        async with self.wt.lock:
            cm = self.wt.scratch_checkout(ref, self.scratch_dir)
            vdir = cm.__enter__()
        try:
            yield vdir
        finally:
            async with self.wt.lock:
                cm.__exit__(None, None, None)

    def _post_run_checks(self, pid: str, path: Path, base_sha: str, who: str, *, tid: str | None = None,
                         n: int | None = None, ev: TaskEvidence | None = None) -> list[SecurityFinding]:
        findings: list[SecurityFinding] = []
        tampered = self.integrity.verify()
        if tampered:
            self._halt = True
            for f in tampered:
                self.log(pid, "security", f.detail)
            raise SecurityHalt(f"{who} run coincided with modification of orchestrator controls: "
                               + "; ".join(f.detail for f in tampered))
        changed = set(self.wt.status_porcelain(path))
        head = self.wt.head(path)
        if head != base_sha:  # worker committed on its own
            changed |= set(self.wt.changed_files(path, base_sha, head))
        bad = protected_changes(sorted(changed), self.cfg.security.protected_globs)
        if bad:
            # Ask BEFORE touching anything: if the approval is pending, the change is still on disk when the
            # human decides and when the run resumes.
            gate = self._gate(pid)
            allowed = gate.check("protected_path_change", f"{path}:{','.join(bad)}", f"{who} modified {bad}")
            if not allowed:
                f = SecurityFinding(kind="protected_path_change",
                                    detail=f"{who} modified protected paths {bad}; changes reverted")
                findings.append(f)
                if ev is not None and tid is not None and n is not None:
                    # Persist the violation BEFORE reverting, so a crash in between cannot erase it.
                    ev.security = list(ev.security) + [f]
                    self.store.update_attempt(pid, tid, n, evidence=ev)
                self.log(pid, "security", f.detail)
                self.wt.restore_paths(path, bad, base_sha)
        return findings

    async def _review(self, pid: str, spec: TaskSpec, n: int, implementer: str, reviewer: str | None, path: Path,
                      ev: TaskEvidence, budget: BudgetManager, log_base: Path,
                      validated_head: str | None = None) -> ReviewReport | None:
        if reviewer is None or reviewer not in self.workers:
            self.log(pid, "review_skipped", f"{spec.id}: no independent reviewer available")
            return None
        last_error = ""
        prompt = review_prompt(spec, implementer, ev.diff[:60_000], ev.validation)
        binding = self._review_binding(spec, n, implementer, reviewer, ev, validated_head)
        cp0 = self.store.review_checkpoint(pid, spec.id, n)
        first_try = int(cp0.get("try", 1)) if cp0 and cp0.get("binding") == binding else 1
        for try_no in range(first_try, 3):  # resume at the persisted try (a finished try 2 is never re-run)
            res = None
            cp = self.store.review_checkpoint(pid, spec.id, n)
            if cp is not None:
                if cp.get("binding") == binding and cp.get("try") == try_no:
                    # Completed review already persisted for exactly this task/attempt/commit/config: reuse it.
                    res = WorkerResult.model_validate(cp["result"])
                    self.log(pid, "review_resume", f"{spec.id} attempt {n}: reusing checkpointed review "
                             f"(try {try_no}, {reviewer} @ {str(validated_head)[:10]})")
                elif cp.get("binding") != binding:
                    self.log(pid, "review_invalidated", f"{spec.id} attempt {n}: stale review checkpoint discarded "
                             f"(binding changed)")
                    self.store.save_review_checkpoint(pid, spec.id, n, None)
            if res is None:
                budget.check_worker_run()
                self.log(pid, "review", f"{spec.id} attempt {n} -> {reviewer} (independent of {implementer})")
                req = WorkerRequest(task_id=spec.id, attempt=n, role=WorkerRole.REVIEW, read_only=True,
                                    prompt=prompt, workdir=str(path), output_schema=REVIEW_SCHEMA,
                                    timeout_s=self.cfg.workers.timeout_s,
                                    log_path=str(log_base) + f"-review-{reviewer}-{try_no}.log",
                                    proc_dir=str(self.proc_dir))
                try:
                    await self._worker_preflight(reviewer)
                    res = await self.workers[reviewer].run(req)
                finally:
                    budget.release_worker_run()
                if res.rate_limited:
                    self._record_worker(budget, "review", res)
                    self._limit(pid, reviewer)
                    raise WorkerUnavailable(f"{reviewer}: provider usage/auth limit")
                # Persist the completed review (and its usage) BEFORE any post-check: a crash from here on
                # must not run the reviewer again.
                with self.store.transaction():
                    self._record_worker(budget, "review", res)
                    self.store.save_review_checkpoint(pid, spec.id, n, {"binding": binding, "try": try_no,
                                                                        "result": res.model_dump()})
            # A reviewer must not change anything -- neither the working tree nor HEAD.
            moved = self.wt.head(path)
            if validated_head and moved != validated_head:
                git(path, "reset", "-q", "--hard", validated_head)
                f = SecurityFinding(kind="reviewer_committed", severity="warning",
                                    detail=f"reviewer {reviewer} moved HEAD to {moved[:10]}; reset to validated "
                                           f"{validated_head[:10]}")
                ev.security.append(f)
                self.log(pid, "security", f.detail)
            dirty = self.wt.status_porcelain(path)
            if dirty:
                self.wt.discard_uncommitted(path)
                f = SecurityFinding(kind="reviewer_modified_files", detail=f"reviewer {reviewer} modified {dirty}; reverted",
                                    severity="warning")
                ev.security.append(f)
                self.log(pid, "security", f.detail)
            tampered = self.integrity.verify()
            if tampered:
                self._halt = True
                raise SecurityHalt("; ".join(t.detail for t in tampered))
            try:
                if not res.ok:
                    raise ValueError(f"reviewer run failed: {res.error}")
                report = ReviewReport.model_validate(res.structured or json.loads(res.final_message))
                report.valid = True  # validity is decided here, never by the worker
                # binding is engine-set: it ties the review to the exact commit and review configuration
                report.reviewed_sha = str(validated_head or "")
                report.reviewer = str(reviewer)
                report.config_hash = binding["config_hash"]
                self.log(pid, "reviewed", f"{spec.id} attempt {n}: approved={report.approved} "
                         f"issues={[f'{i.severity}:{i.description[:60]}' for i in report.issues]}")
                return report
            except Exception as exc:  # untrusted output that does not match the schema
                last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
                self.log(pid, "review_invalid", f"{spec.id}: reviewer output invalid ({last_error}); retry {try_no}")
            # next try: the failed try's checkpoint no longer applies
        # Exhausted retries are a blocking failure, not a low-severity note.
        return ReviewReport(approved=False, valid=False, summary=f"review could not be completed: {last_error}",
                            issues=[ReviewIssue(severity="high", file="", description="independent review could not be "
                                                "completed", suggestion="re-run the review with an available worker")])

    def _review_binding(self, spec: TaskSpec, n: int, implementer: str, reviewer: str | None, ev: TaskEvidence,
                        head: str | None) -> dict:
        prompt = review_prompt(spec, implementer, ev.diff[:60_000], ev.validation)
        return {"task": spec.id, "attempt": n, "reviewed_sha": head, "reviewer": reviewer,
                "config_hash": self._review_config_hash(reviewer, prompt)}

    def _review_config_hash(self, reviewer: str, prompt: str) -> str:
        w = self.workers.get(reviewer)
        wcfg = getattr(w, "cfg", None)
        wdump = wcfg.model_dump_json() if hasattr(wcfg, "model_dump_json") else repr(type(w).__name__)
        blob = json.dumps({"prompt": prompt, "schema": REVIEW_SCHEMA, "worker": wdump}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    def _history(self, pid: str, tid: str, n: int) -> list[AttemptSummary]:
        out = []
        for a in self.store.attempts(pid, tid):
            if a["attempt"] >= n or not a["decision_json"]:
                continue
            d = TaskDecision.model_validate_json(a["decision_json"])
            ev = TaskEvidence.model_validate_json(a["evidence_json"]) if a["evidence_json"] else None
            out.append(AttemptSummary(attempt=a["attempt"], implementer=a["implementer"], decision=d.action,
                                      rationale=d.rationale,
                                      failed_criteria=[c.criterion_id for c in (ev.criteria if ev else []) if not c.passed]))
        return out

    def _sanitize_decision(self, d: TaskDecision, available: list[str], implementer: str, reviewer: str | None) -> TaskDecision:
        """Supervisor output is untrusted too: clamp worker names and keep reviews independent."""
        d = d.model_copy()
        if d.assignee not in available:
            d.assignee = implementer
        if d.reviewer not in available or d.reviewer == d.assignee:
            d.reviewer = next((w for w in available if w != d.assignee), None) if reviewer in (None, d.assignee) else reviewer
        return d

    # ------------------------------------------------------------ project completion

    async def _final_assessment(self, pid: str, plan: Plan, supervisor: Supervisor) -> ProjectDecision:
        self._check_pause(pid)
        integ = self.wt.ensure_integration()
        rows = self.store.tasks(pid)
        outcomes = [TaskOutcome(task_id=r["id"], title=TaskSpec.model_validate_json(r["spec_json"]).title,
                                status=TaskStatus(r["status"]), attempts=r["attempts"],
                                last_decision=(TaskDecision.model_validate_json(r["last_decision_json"]).rationale
                                               if r["last_decision_json"] else "")) for r in rows]
        await self._ensure_backend(pid)
        validator = self._validator()
        hidden = dict(plan.project_hidden_files)
        assessed_sha = self.wt.head(integ)
        async with self._scratch(assessed_sha) as vdir:
            crit, runs = await validator.evaluate(plan.project_acceptance, vdir, {}, None, [])
        if hidden:
            async with self._scratch(assessed_sha) as hdir:
                crit.append(await validator.verify_hidden(hdir, hidden))
        rnd = self.store.get_project(pid)["round"] or 1
        ev = ProjectEvidence(objective=plan.objective, tasks=outcomes, criteria=crit, validation=runs, round=rnd)
        decision = await supervisor.assess_project(ev)
        unfinished = [t.task_id for t in outcomes if t.status != TaskStatus.ACCEPTED]
        failed_c = [c.criterion_id for c in crit if not c.passed]
        if self.cfg.sandbox.require_strong_isolation and hidden:
            failed_c += [f"{c.criterion_id}(untrusted)" for c in crit if c.criterion_id == HIDDEN_CRITERION and not c.trusted]
        if decision.complete and (unfinished or failed_c):
            decision = ProjectDecision(complete=False, unmet=unfinished + failed_c, new_tasks=decision.new_tasks,
                                       rationale="orchestrator invariant overrode supervisor completion: "
                                                 f"unfinished={unfinished} failed={failed_c}")
        self.log(pid, "project_assessment", f"complete={decision.complete}: {decision.rationale}")
        final = {"decision": decision.model_dump(), "evidence": ev.model_dump(),
                 "integration_branch": self.wt.integration_branch, "integration_head": assessed_sha,
                 "budget": BudgetManager(self.cfg.budget, self.store, pid).summary()}
        self.store.save_final(pid, final)
        if decision.complete:
            self.store.set_project_status(pid, ProjectStatus.COMPLETED, decision.rationale)
            self.log(pid, "completed", f"work is on branch {self.wt.integration_branch}; "
                     f"`orch promote` (requires approval) merges it into {self.wt.base_branch}")
        return decision

    async def promote(self, pid: str) -> str:
        """Merge the commit that passed this project's final assessment into the user's base branch.

        Requires a COMPLETED project, holds the repository lease, and binds both the approval and the merge to
        the recorded assessed SHA, so an old approval can never promote later or concurrent work."""
        row = self.store.get_project(pid)
        if row is None or row["status"] != ProjectStatus.COMPLETED.value:
            raise SupervisorError(f"project {pid} is not completed; refusing to promote")
        final = json.loads(row["final_json"] or "{}")
        sha = final.get("integration_head")
        if not sha:
            raise SupervisorError(f"project {pid} has no recorded assessed commit")
        if self.control_drift:
            raise SecurityHalt(f"orchestrator controls changed since last trusted: {self.control_drift}")
        lease = RepoLease(self.lease_dir)
        lease.acquire()  # raises LeaseHeld if another orchestrator process is active
        try:
            if not await self._reap_all(pid):
                raise WorkerUnavailable("orphaned processes could not be confirmed dead; refusing to promote")
            self._gate(pid).require("promote_to_base", f"{pid}/promote/{sha}",
                                    f"merge assessed commit {sha[:10]} into {self.wt.base_branch}")
            merged = self.wt.promote(sha)
        finally:
            lease.release()
        self.log(pid, "promoted", f"{sha[:10]} -> {self.wt.base_branch} @ {merged[:10]}")
        return merged
