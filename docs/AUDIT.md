# Independent audit

**Auditor:** OpenAI Codex (codex-cli 0.153.4, running in WSL on the ChatGPT subscription). It did not write the
orchestrator. **Target:** commit `5b2e9f0`. **Method:** `examples/independent_audit.py` gave Codex a read-only
review of a throwaway git worktree, using the same adapter and JSON review schema the engine uses. The worktree was
unchanged afterwards. The raw report is in [`audit-codex-5b2e9f0.json`](audit-codex-5b2e9f0.json).

**Verdict:** not approved. 1 critical, 8 high and 5 medium findings. Claude Code checked every finding against the code.
All of them were confirmed. 12 are fixed, with regression tests in `tests/test_audit_fixes.py`. The two about running
untrusted test code on the host need an OS-level sandbox, so they are documented as open limitations.

| # | Sev | Finding | Disposition |
|---|-----|---------|-------------|
| 1 | critical | Validation runs code written by the worker (tests, `conftest.py`) directly on the host, outside the CLI sandboxes. | **Open, documented limitation.** It needs OS isolation (container/VM/AppContainer) for validation. Mitigations already in place: an allowlisted command, a scrubbed env, integrity hashes of the controls, re-checks of protected paths, and a lease. These do not stop a hostile test from reading or writing the user's files. Don't point the orchestrator at untrusted workloads until validation is sandboxed. |
| 2 | high | Worker code in the same pytest process can read, deselect or neuter the hidden acceptance tests. | **Open, documented limitation** (same root cause as #1). Planned fix: run acceptance in a separate disposable checkout with a harness the worker doesn't control, plus a check that the expected test IDs actually ran (junit XML). |
| 3 | high | DECIDED was persisted before merge approval and before task status changed, so resume repeated a finished attempt. A crash after REVISE could lose the corrective instructions. | **Fixed.** Decisions are persisted, then applied by a separate idempotent `_apply_decision`. On resume, a decided but unapplied attempt has its decision re-applied, and a merge is skipped when the validated commit is already an ancestor of integration. Tests: `test_merge_approval_pause_does_not_repeat_work`, `test_crash_between_decision_and_merge_resumes_idempotently`. |
| 4 | high | The plan was saved before its task rows, so a crash in between lost tasks. | **Fixed.** `StateStore.save_plan_with_tasks` writes the plan, tasks and round in one `BEGIN IMMEDIATE` transaction. Test: `test_plan_and_tasks_saved_atomically`. |
| 5 | high | The lossy task-id → branch/dir mapping lets distinct ids collide. | **Fixed.** Task ids (initial and supervisor-added) must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, and reused ids are rejected. |
| 6 | high | An absolute task id escapes the logs directory. | **Fixed** by the same id grammar. Test: `test_invalid_task_ids_rejected`. |
| 7 | high | An ACCEPT, or project completion, from an untrusted supervisor was obeyed even when evidence failed. | **Fixed.** `_enforce_invariants` turns ACCEPT into REVISE, FAIL or ESCALATE on failed criteria, security violations, a failed worker run, a missing review or high/critical review issues. Project completion requires every task accepted and every project criterion passed. Test: `test_supervisor_cannot_accept_failing_evidence`. |
| 8 | high | No lease across processes. Recovery deleted any `index.lock`. | **Fixed.** A `RepoLease` (`.orch/run.lock`, O_EXCL, stale when the owner pid is dead) covers run, resume and recover. Recovery removes only `index.lock` files of orchestrator-owned worktrees older than 120 s, and never the main repo's or the user's own worktrees. Test: `test_second_run_refused_while_lease_held`. |
| 9 | high | A reviewer that *commits* passed the clean-status check, and the merge used the mutable branch tip. | **Fixed.** After review, HEAD is compared with the validated `head_sha` and reset if it moved. The merge targets the exact validated commit. Test: `test_reviewer_commit_is_undone_and_validated_commit_merged`. |
| 10 | medium | Concurrent tasks could all pass budget and run-limit checks. | **Fixed.** Budget and worker-run checks now reserve in-flight cost, tokens and run slots, and release them after completion. Test: `test_budget_reservations_and_output_ceiling`. |
| 11 | medium | The estimate used 4k output tokens while requests allow 16k. | **Fixed.** The estimate reserves the real `max_tokens` ceiling. (`test_simulated_fable_budget_suspension_and_resume` now uses a $0.70 limit instead of $0.30, because one ceiling estimate is about $0.65.) |
| 12 | medium | Hidden-file backups lived in memory only, so a crash left injected tests behind and they could become the "backup". | **Fixed.** Before injecting, hidden paths are restored to the committed state (stale untracked copies are deleted), both in task worktrees and on integration. |
| 13 | medium | CLI `pause`, `status`, `approvals`, `approve`, `deny` and `budget` hard-coded `.orch/state.db`. | **Fixed.** A shared `_store(args)` resolves `--config` and `state_dir`. Test: `test_cli_honours_custom_state_dir`. |
| 14 | medium | With no WSL user configured, HOME fell back to `/root`. | **Fixed.** The user and home are probed (`id -un`, `$HOME`) when not configured, and an unknown identity is an error, not a guess. Test: `test_wsl_identity_is_probed_not_guessed`. |

## Re-audit of `a9612c7` (after fixes)

Same auditor, prompt and method. Raw report: [`audit-codex-a9612c7.json`](audit-codex-a9612c7.json).
**Verdict: not approved.** 2 critical, 6 high and 5 medium findings. The regression and all six highs are addressed
below. Tests are in `tests/test_reaudit_fixes.py`.

| # | Sev | Finding | Disposition |
|---|-----|---------|-------------|
| R1 | critical | **Regression from fix #12:** `restore_paths` ran on supervisor-supplied hidden paths before the containment check, so `../` or absolute paths could delete host files. | **Fixed.** (a) Validation now runs in a disposable `git worktree add --detach` checkout of the exact validated commit (`.orch/validate/v-*`). Hidden files are injected only there, and the task worktree is never touched, so the stale-file cleanup is no longer needed. Leftover checkouts are pruned on resume. (b) Every hidden path in the plan or in added tasks must pass `safe_relpath` (no absolute, drive, UNC or `..` components) before anything runs. (c) `restore_paths` and hidden-file injection use `safe_join`, which refuses escapes and symlinked components. Tests: `test_unsafe_hidden_paths_rejected_before_any_file_operation`, `test_validation_never_touches_task_worktree`, `test_safe_join_refuses_traversal_and_symlinks` (the symlink case is skipped on Windows without Developer Mode). |
| R2 | critical | Validation runs worker-controlled code on the host. | **Open** (same as #1). It needs an OS sandbox. |
| R3 | high | Hidden tests run in the submission's pytest process and config, so a `conftest.py` can deselect or neuter them. | **Mitigated.** A separate `hidden-acceptance` criterion runs *only* the hidden tests with `python -I` (no cwd, PYTHONPATH or user site when pytest is imported), `--noconftest`, an orchestrator-owned `-c` ini (the submission's pytest.ini, pyproject and setup.cfg are ignored) and a JUnit report written outside the checkout. Every test the hidden files define (found by AST) must appear in the report **by name** and pass. Residual risk: the submission's own modules still execute when the tests import them (part of R2). Test: `test_conftest_that_hides_acceptance_tests_is_caught` (the normal suite is fooled and passes; the harness fails the task). |
| R4 | high | The PID-file lease had races (empty file, check-then-unlink, unconditional release). | **Fixed.** The lease is now an OS-held lock (`msvcrt.locking` / `flock`) on `.orch/run.lock`, held for the whole run and released by the OS if the process dies. Nothing is ever unlinked. Test: `test_lease_is_os_held_across_processes`. |
| R5 | high | Workers survive an orchestrator crash and can race the resumed run. | **Fixed.** On Windows every child goes into a Job Object with `KILL_ON_JOB_CLOSE`, so the OS kills all worker trees when the orchestrator dies (verified with `os._exit`). Each run also writes a durable process record (`.orch/procs/*.json`). For WSL the record carries the Linux kill command, and the pid file is kept in the durable directory. Resume reaps the records before doing anything else. Tests: `test_reap_orphans_runs_recorded_kill_commands`, `test_worker_process_records_are_written_and_removed`. |
| R6 | high | Worker completion wasn't checkpointed before checks and commit, so a crash re-ran the worker, and the reset went to HEAD instead of `base_sha`. | **Fixed.** A new `worked` phase is persisted right after the worker returns. Resuming from it runs the idempotent checks and commit without running the worker again. A `started` resume resets to the attempt's `base_sha`. Test: `test_crash_after_worker_finished_does_not_rerun_worker`. |
| R7 | high | `promote` didn't require a completed project, didn't take the lease, and merged the moving integration branch under a reusable approval. | **Fixed.** It requires `COMPLETED`, takes the lease, and merges exactly the recorded assessed SHA (`final_json.integration_head`). The approval key includes that SHA. Test: `test_promote_requires_completed_project_and_binds_sha` (a later commit on integration is not promoted). |
| R8 | high | Git paths were parsed newline-delimited and quoted, so non-ASCII protected paths could be missed. | **Fixed.** `status --porcelain=v1 -z` (rename/copy source entries handled) and `diff --name-only -z --no-renames`. Test: `test_git_paths_with_quoting_and_renames` (`.github/workflows/ü.yml` is detected as protected). |
| R9–R13 | medium | A review that never completed isn't a hard gate; corrective-round insertion isn't atomic; call-count reservations are memory-only; worker output is unbounded; `C:relative` is accepted. | **Not yet fixed** (out of scope for this round). |

## Third audit of `94be992`

Same auditor, prompt and method (136 s, worktree unchanged). Raw report: [`audit-codex-94be992.json`](audit-codex-94be992.json).
**Verdict: not approved.** 1 critical, 5 high and 5 medium findings. The highs and the WSL kill bug are fixed below.
Tests are in `tests/test_audit3_fixes.py`.

| # | Sev | Finding | Disposition |
|---|-----|---------|-------------|
| T1 | critical | Validation (and pytest run by workers) executes worker code on the host. | **Open** (same as #1/R2). It needs an OS sandbox. |
| T2 | high | Ordinary validation ran with the hidden files injected in the same checkout, so submission code could rewrite them before `verify_hidden`. Name matching then doesn't prove the original assertions ran. | **Fixed.** Ordinary validation runs in its own scratch checkout and **never** receives hidden files (`evaluate` refuses them). Hidden tests run in a second, fresh checkout of the same commit. They're written as exact bytes, and their SHA-256 is checked against the supervisor's originals immediately before and after the run. A rewrite during the run invalidates the result. Tests: `test_submission_rewriting_hidden_tests_at_import_is_detected`, `test_ordinary_validation_never_receives_hidden_files`. |
| T3 | high | The integrity baseline was rebuilt on every start, so a tampered config became trusted on `resume`. | **Fixed.** Trusted control hashes are persisted in `state.db` (`control_hashes`) the first time a state directory is used. Every later start compares against them. Any drift halts projects (`awaiting_approval`, "controls changed since last trusted") and blocks `promote` until a human runs `orch trust-controls`, which shows the changed files and asks for confirmation. Tests: `test_tampered_control_is_not_trusted_on_resume`, `test_trust_controls_updates_baseline`. |
| T4 | high | Criterion ids weren't unique or reserved, so a criterion named `hidden-acceptance` or a duplicate could overwrite a failed result. | **Fixed.** Ids must be unique per task and per project, and `hidden-acceptance` is reserved (for initial plans and added tasks). Merging review/security results never replaces a reserved id. Test: `test_criterion_id_rules` (reserved, duplicate, project duplicate). |
| T5 | high | Exhausted reviewer retries produced a low-severity report, and the reviewer's `res.ok` wasn't checked. | **Fixed.** A failed reviewer run counts as invalid. Exhausted retries produce `valid=False` plus a high-severity issue. `_enforce_invariants` requires a reviewer, a valid review and `approved=True` before any ACCEPT. A missing reviewer or invalid review escalates to a human instead of re-implementing. Tests: `test_no_acceptance_without_a_valid_review` (with a supervisor that accepts everything), `test_every_accepted_attempt_had_a_valid_approving_review`. |
| T6 | high | Validation processes had no process records and continued if job containment failed. | **Fixed.** Validation and hidden-acceptance runs write durable process records (reaped on resume before scratch checkouts are pruned). On Windows, every engine-launched child (validation, Claude, Codex/WSL) must be inside the kill-on-close job, otherwise it is killed and the run fails closed (`worker_unavailable`). Verified live: `wsl.exe` and `claude.exe` launch fine when contained. Tests: `test_validation_processes_are_recorded_and_contained`, `test_fail_closed_when_containment_unavailable`. |
| T7 | medium | The WSL killer used dash's builtin `kill -- -PGID`, which fails ("Illegal number"), so the group SIGKILL never happened. | **Fixed.** It uses procps `/bin/kill` (falling back to `/usr/bin/kill`), sends TERM, waits, sends SIGKILL to the group, then **verifies** the group is gone and exits 1 if not. `reap_orphans` keeps the process record when the kill fails. Verified live: a TERM-ignoring process group (3 processes) went to 0 and the killer returned 0. Test: `test_failed_kill_keeps_process_record`, plus the updated `test_kill_command_targets_process_group`. |
| T8–T11 | medium | Corrective-round atomicity, supervisor-call slot reservation, review-result checkpoint, unbounded output. | **Not yet fixed.** |

Also fixed while tracing: when a dependency failed, the scheduler raised a false "deadlock" error instead of
finishing with the remaining tasks failed.

## Fourth audit of `b265e86`

Same auditor, prompt and method (211 s, worktree unchanged). Raw report: [`audit-codex-b265e86.json`](audit-codex-b265e86.json).
**Verdict: not approved.** 4 high and 5 medium findings. Codex reports confirming three of them with read-only probes.
None of the round-3 fixes was reported as broken, but one of them introduced a new defect (F9). F3–F9 are fixed
(tests in `tests/test_audit4_fixes.py`). F1/F2 are left for the sandbox milestone.

| # | Sev | Finding | Notes |
|---|-----|---------|-------|
| F1 | high | Validation executes submission code on the host (previously T1/R2/#1, now rated high). | **Open.** Sandbox milestone. |
| F2 | high | The hidden-acceptance JUnit report is written by the same process that imports submission code, so it can be forged. | **Open.** Sandbox milestone (needs an out-of-process trusted harness). |
| F3 | high | Descendants that detached their streams outlived the run, and the shared job only closed at orchestrator exit. | **Fixed.** Each run gets its own kill-on-close Job Object, terminated on every exit path (normal, timeout, cancel). `ProcResult.orphans_killed` reports how many it killed. POSIX kills the original process group. For WSL, the verified group kill also runs after a normal exit. Verified live: a detached grandchild is dead when `run_process` returns. Test: `test_detached_descendant_is_killed_when_run_ends`. |
| F4 | high | `resume` continued after a failed kill, `on_kill` results were ignored, and records were deleted after failed cleanup. | **Fixed.** Cleanup returns success or failure. If termination isn't confirmed, `run_process` keeps the process record (and the WSL pid file) and raises `WorkerUnavailable` ("CLEANUP FAILED"). `resume` stops with `worker_unavailable` **before** pruning, resetting or starting anything if any recorded process couldn't be killed. Tests: `test_failed_cleanup_keeps_record_and_raises`, `test_resume_stops_when_orphan_kill_fails`. |
| F5 | medium | Corrective rounds weren't inserted atomically. | **Fixed.** The whole batch is validated first, then `add_round_tasks` writes the round and all tasks in one transaction. Test: `test_round_and_tasks_written_atomically`. |
| F6 | medium | Protected files were restored before the approval or violation was recorded. | **Fixed.** Approval is requested **before** restoring, so with `ask` the change stays on disk until a human decides. A denied violation is persisted to the attempt evidence before the files are reverted, and findings already recorded are kept when the phase resumes. Test: `test_protected_path_ask_keeps_change_until_decided`. |
| F7 | medium | Supervisor-call slots weren't reserved. | **Fixed.** In-flight calls count toward `max_supervisor_calls`. Test: `test_concurrent_supervisor_calls_cannot_exceed_call_limit`. |
| F8 | medium | `max_attempts` wasn't enforced by the engine. | **Fixed.** A REVISE at or beyond the limit becomes FAIL, and no attempt beyond the limit is ever started. Test: `test_supervisor_cannot_revise_past_max_attempts`. |
| F9 | medium | Regression from T4: the mock repair task copied the reserved `hidden-acceptance` id. | **Fixed.** The repair task uses its own ids (`project-suite`, `review`) and carries the project's hidden files, so hidden acceptance is re-checked by the orchestrator. Test: `test_hidden_only_project_failure_runs_repair_task`. |

## Fifth audit of `ce1adad`

Same auditor, prompt and method (121 s, worktree unchanged). Raw report: [`audit-codex-ce1adad.json`](audit-codex-ce1adad.json).
**Verdict: not approved.** 1 critical, 4 high and 4 medium findings. V3, V6, V7 and V9 are fixed (tests in
`tests/test_audit5_fixes.py`). V1, V2, V4 and V5 are left for the sandbox milestone, and V8 is deferred until the
live supervisor is funded. None of the round-4 fixes was reported as broken. Two of the highs are the known sandbox items. The others are narrower escapes and
race windows in the same areas.

| # | Sev | Finding | Notes |
|---|-----|---------|-------|
| V1 | critical | Validation runs submission (and supervisor-supplied hidden test) code on the host. | Same as F1/T1/R2/#1. Sandbox milestone. |
| V2 | high | The in-process JUnit verdict can be forged (`sys.argv` → write passing XML → `os._exit(0)`). | Same as F2. Sandbox milestone (verdict produced outside the submission's interpreter). |
| V3 | high | **New:** task ids that differ only by case (`TaskA` / `taska`) map to the same worktree on Windows, and `ensure_task` reuses an existing directory without checking its branch. | **Fixed.** Ids must be unique ignoring case (initial plans, corrective batches and against existing tasks). An existing worktree is reused only if it's checked out on the expected task branch. Tests: `test_task_ids_differing_only_by_case_are_rejected`, `test_existing_worktree_on_wrong_branch_is_not_reused`. |
| V4 | high | POSIX/WSL descendants that call `setsid()` (or start a new session) escape process-group cleanup, including the WSL killer. | Needs a per-run cgroup/container on Linux. Relevant here for Codex in WSL. |
| V5 | high | The Windows child is assigned to its job *after* it starts, so a descendant spawned in that window escapes. | Create the process suspended, assign it, then resume. |
| V6 | medium | The timeout path's second `communicate()` is unbounded and may hang if a descendant holds the pipes, so cleanup is never reached. | **Fixed.** On timeout the per-run job (Windows) or the *original* process group (POSIX, no `getpgid` lookup) is killed before draining, and the drain is bounded (`DRAIN_TIMEOUT_S`). A drain that doesn't finish counts as unconfirmed cleanup (record kept, `CLEANUP FAILED`). Test: `test_timeout_with_pipe_holding_descendant_does_not_hang`. |
| V7 | medium | Worker usage is recorded before the WORKED checkpoint, so a crash in between re-runs a completed (charged) worker. | **Fixed.** Usage and the WORKED checkpoint are written in one SQLite transaction (`StateStore.transaction`). Test: `test_usage_and_worked_checkpoint_commit_together`. |
| V8 | medium | An interrupted live supervisor request is released from the budget without being recorded, so repeated resumes could overspend. | **Fixed (release candidate).** Durable reservation protocol in SQLite (`api_reservations`): the conservative maximum cost (every request byte as a token at the cache-write rate, the full `max_tokens`, plus a worst-case fallback run at the most expensive configured price) is admitted atomically (`BEGIN IMMEDIATE`) against settled spend plus all outstanding reservations, and persisted before dispatch. `dispatched` is committed before transmission. Success settles the reservation and the ledger row in one transaction. A timeout, connection error, cancellation, Ctrl-C, crash or missing usage leaves it `uncertain` and fully counted. Restart recovery releases only reservations that were provably never sent. Retries need a new reservation, and the SDK's own retries are disabled (`max_retries=0`). `orch reconcile` closes an uncertain charge only with evidence and an approver. Evidence: `tests/test_budget_v8.py` (15 tests: crash before/after dispatch, timeout/connection/missing usage, Ctrl-C and cancellation, retry refused, 10 concurrent requests admit exactly what fits, 4 processes race on one database, reconciliation rules and CLI, $25 exhaustion → `suspended_budget` → reconcile → completes, no SDK retries). |
| V9 | medium | The lease lives in the configurable `state_dir`, so two configs with different state dirs don't exclude each other. | **Fixed.** The lease is `<git common dir>/orchestrator-run.lock`, shared by every checkout and state dir of the repository. Test: `test_lease_shared_across_state_dirs`. |

## Sixth audit of `47b1397`

Same auditor, prompt and method (117 s, worktree unchanged). Raw report: [`audit-codex-47b1397.json`](audit-codex-47b1397.json).
**Verdict: not approved.** 1 critical, 3 high and 2 medium findings (down from 9). None of the round-5 fixes was
reported as broken. All six are addressed in the release candidate (below). The final independent audit
of the release candidate is recorded at the end of this file.

| # | Sev | Finding | Disposition (release candidate) |
|---|-----|---------|------|
| S1 | critical | Validation and Claude's allowed pytest commands execute submission code on the host. | **Fixed.** All validation runs in the WSL sandbox (bwrap namespaces + limit-enforcing cgroup scope; see [SANDBOX_PLAN.md](SANDBOX_PLAN.md)). Claude's only permitted shell command is the sandboxed test runner (`orchestrator/sandbox/worker_test.py`). The host backend is gated (`unsafe_host_validation`) and can never produce trusted evidence. If isolation isn't available the engine fails closed, naming the exact blocker. Evidence: `tests/test_sandbox_security.py` (network, host/personal files, env, read-only system, PID namespace, nested userns, interop, tar escapes, disposability), `tests/test_release_e2e.py` (a hostile submission's writes to `state.db`/profile, token read and network attempts are blocked inside and absent outside; the Claude runner executes in the sandbox). |
| S2 | high | The in-process JUnit verdict can be forged. | **Fixed.** Two-process trusted harness: the submission runs as an RPC server in one sandbox, the hidden tests and verdict live in a second sandbox, and the orchestrator's broker relays only bounded JSON (size, per-call timeout, call count). Each expected test (by AST) must pass, and the verdict is `trusted` only on the isolated backend. `require_strong_isolation` (default on) makes a trusted verdict mandatory for acceptance. Evidence: `tests/test_acceptance_integrity.py` (forging a verdict on every fd + `os._exit`, monkeypatching pytest/assertions, a conftest that clears collection, hunting for hidden tests, always-equal objects, hanging, giant replies, crashing the server, fake pytest output: none pass; the correct submission passes). |
| S3 | high | Descendants that call `setsid()` escape POSIX/WSL group cleanup. | **Fixed.** Every sandbox run *and the Codex worker process* gets its own cgroup scope; teardown SIGKILLs the cgroup and verifies `cgroup.procs` is empty. The sandbox's PID namespace adds a second layer. Evidence: `test_setsid_descendant_cannot_outlive_the_run` (escapees observed alive from the WSL host *during* the run, 0 after), `test_wsl_sandbox_orphan_with_setsid_escapee_is_reaped_after_crash`. Windows children are now created suspended and assigned to their job before they run (closes V5 as well). |
| S4 | high | Orphans reaped only on `resume`; records scoped to `state_dir`. | **Fixed.** Global per-user process registry, independent of state folders; owner identity = (pid, creation time); reaped at `start`/`run`, `resume`, `promote` and by `orch reap`, under a registry-wide lock. Live owners are never touched, PID reuse is detected, kill failures keep the entry and block the run, corrupt entries are quarantined. Evidence: `tests/test_global_registry.py` (a crashed orchestrator's escaped Windows process is killed by an orchestrator using a *different* state folder; a crashed sandbox run is reaped; a live run is left alone; a recycled PID is not killed; concurrent reapers act once; a failed kill blocks the run). |
| S5 | medium | A completed review isn't checkpointed before its post-checks. | **Fixed.** The reviewer's result and usage are committed in one transaction before any post-check, bound to (task, attempt, reviewed commit, reviewer, config hash). Resume reuses a matching checkpoint and discards a stale one; a REVIEWED review for a different commit is redone. Evidence: five tests in `tests/test_release_fixes.py` (crash at each transition, config change, commit change, usage counted once). |
| S6 | medium | Worker and test output is buffered without a bound. | **Fixed.** `run_process` streams stdout/stderr into head+tail buffers with separate limits, marks truncation explicitly, terminates processes past 4× the limit (`output_limit_exceeded`), bounds diagnostic logs and the Codex last-message read, and decodes malformed bytes safely. Sandbox runs are bounded by the helper too. Evidence: `tests/test_release_fixes.py` (flood, stderr tail preservation, binary output, bounded log, adapter with garbled output), `test_output_flood_is_bounded_and_terminated`. |

## Codex worker exposure (release candidate)

The user asked for a check that unrelated connectors, credentials and sensitive host files aren't exposed
unnecessarily. Findings and changes:

| Exposure before | Change | Evidence |
|---|---|---|
| Codex loaded ChatGPT account **apps/connectors** in orchestrated runs (an earlier run logged a failed call to `app-mcp.invideo.io`). | Orchestrated runs pass `exec --disable` for apps, browser/computer use, plugins, remote plugins, memories, hooks, image generation, goals and automatic MCP dependency installs. The user's interactive Codex is unchanged. | `test_codex_argv_disables_connectors_and_isolates_filesystem`; live run log has no connector traffic. |
| Codex's own command sandbox can **read the whole WSL filesystem**, including `/mnt/c` (every Windows file, e.g. Claude's OAuth credentials at `C:\Users\bossb\.claude\.credentials.json`), `~/.ssh`, `~/.aws`, shell history, and the D-Bus and WSL-interop sockets. | Codex now runs inside an outer bubblewrap mount namespace: a read-only system view with `/mnt`, `/run`, `/tmp` and the Linux home hidden. Only the task worktree, its git admin dir, the shared `.git` (read-only), the message exchange dir, the Codex install (read-only), `~/.codex` and DNS (`/mnt/wsl/resolv.conf`, read-only) are bound back in. | `test_codex_namespace_hides_credentials_and_host_files` (live): all 10 sensitive paths hidden; login, worktree writes and DNS work. `verify_workers.py codex` live: implement and review succeed. |

**Residual (documented, accepted for controlled development):** inside its namespace Codex can still read the
read-only Linux system (`/etc`, `/usr`, `/var`, `/opt`: no user secrets found there) and everything in `~/.codex`.
That includes its own login token and history from your other Codex sessions. Network access stays open because
Codex must reach its API. Codex's code changes are never trusted: they are validated by the trusted harness and
independently reviewed before acceptance.

## Final audit of `0da7bf3` (release candidate 2)

Prompt: [final_audit_prompt.md](final_audit_prompt.md), extended to cover V8 and Codex exposure. Raw report:
[`audit-codex-0da7bf3.json`](audit-codex-0da7bf3.json). Codex ran the real helper and harness where it could; it had
no Pydantic, pytest or systemd user bus inside its own sandbox.

**Verdict: not approved.** 3 high and 7 medium findings, each with a concrete reproduction. Codex judged S1–S6, V8
and the Codex exposure controls *partially* resolved because of these findings. All ten are fixed below. Tests are
in `tests/test_final_audit_fixes.py` (16 tests), and each one reproduces the auditor's evidence.

| # | Sev | Finding (Codex's evidence) | Fix |
|---|-----|---------|-----|
| A1 | high | `kill_unit` treated "systemd unreachable" as "verified empty": `{"op":"kill",...}` with no user bus returned `ok=true`, so the registry could drop a live scope's record. | `unit_state` raises `InspectionFailed` unless systemd answers. `unit_procs` returns `[]` only for an authoritative not-found or an inactive unit with no cgroup. `kill_unit` returns True only when emptiness is verified. The probe now also requires a reachable user bus. Reproduced: no bus → `ok=false`, the registry entry is kept (`KILL FAILED`) and the doctor fails with the exact error. |
| A2 | high | The harness marked `async def` and generator tests **passed** without running their bodies. | They are reported as failed ("unsupported test type"), and any awaitable or generator returned by a test fails it. Tested on the host and the real sandbox. |
| A3 | high | Codex's outer namespace had no PID namespace: `os.kill(outer_pid, 0)` succeeded, so it could signal other same-user WSL processes. | `fs_isolation_argv` adds `--unshare-pid` with a private `/proc` and `--unshare-ipc`. Reproduced: an outside sentinel gives `ProcessLookupError`, 3 processes are visible, and the sentinel survives. Live Codex implement and review still succeed. |
| A4 | medium | `Validator()` silently defaulted to `HostExecutor`, so host execution bypassed the approval gate. | No default executor (it refuses). `HostExecutor` refuses to run unless `authorized=True`, which the engine sets only after the `unsafe_host_validation` approval. |
| A5 | medium | When job creation failed, the child was launched **unsuspended** before containment was checked. | `run_process` and `spawn_endpoint` refuse before launching anything if a required job can't be created (tested: zero launches). |
| A6 | medium | Review recovery restarted at try 1 (re-running a finished try 2), and REVIEWED evidence was reused after a config change. | Recovery resumes at the persisted try, and REVIEWED evidence is reused only when the full binding (commit, reviewer, config hash) matches. |
| A7 | medium | Fallback pricing picked the "most expensive" model by output rate only. The counterexample reserved $0.21 against a possible $1.25 charge. | Each fallback is priced at its own rates (unknown models at the componentwise worst). Open-ended `"default"` routing is refused (it can't be bounded). Fallbacks are **off by default** and, when on, an explicit model list is sent. Counterexample: $13.13 reserved ≥ $1.25. |
| A8 | medium | Native Codex runs didn't get the feature-disable flags. | The flags are applied in both builders and tested for native and WSL. |
| A9 | medium | A 200 KB, 100,000-deep JSON reply raised `RecursionError` through the broker and crashed validation. | A linear nesting-depth check (limit 200) plus parser error trapping turn it into a protocol failure. On the real sandbox the hostile submission gets a failing, trusted verdict. |
| A10 | medium | `git diff` of worker-created content was captured without a bound. | `git()` streams with an 8 MB cap and kills git beyond it (`GitOutputTooLarge`). The engine records a `submission_too_large` violation and escalates, never silently truncating. Submission bundles over 200 MB are rejected. |

## Targeted verification of `d2b9061`

Raw report: [`audit-codex-d2b9061-targeted.json`](audit-codex-d2b9061-targeted.json) (214 s). Codex **confirmed
A1–A9 resolved** by re-running its reproductions. It reported two defects in the A10 fix itself:

| # | Sev | Finding | Fix |
|---|-----|---------|-----|
| B1 | high | The new `git()` drained stdout before stderr, so a 2 MB stderr write deadlocked the orchestrator (reproduced). There was no timeout. | stdout and stderr are drained concurrently with bounded buffers, and a timeout kills and reaps git. Reproduction: returns in 0.3 s. Tests: `test_git_stderr_flood_does_not_deadlock`, `test_git_has_a_timeout`. |
| B2 | medium | The bundle limit was checked only after the full archive was written, and a partial archive could be left on failure. | `git archive` is streamed with a running byte limit, git is killed at the limit, and the partial file is removed on every failure path. Test: `test_oversized_bundle_is_rejected_while_streaming`. |

## Narrow verification of `d47a561` and `9d0f439` (release candidate)

**`d47a561`**: [`audit-codex-d47a561-targeted.json`](audit-codex-d47a561-targeted.json). B1 and B2 were confirmed
resolved. Codex found four defects in the replacement code (C1/C2 high, C3/C4 medium), all fixed in `9d0f439`:
- **C1:** an overflow was checked before the reader threads finished.
- **C2:** archive stderr had a second, unbounded read.
- **C3:** a timeout killed git but not its children.
- **C4:** the archive timeout couldn't fire while the read was blocked.

**`9d0f439`**: [`audit-codex-9d0f439-targeted.json`](audit-codex-9d0f439-targeted.json) (117 s). **No critical or
high findings.** B1, B2, C1, C2 and C4 were confirmed resolved by reproduction. C3 was partially resolved: ordinary
descendants are killed in 0.32 s, and stuck pipes fail closed. Two medium findings remain. Both were classified as
**non-blocking** under the release policy (blocker = reproducible security escape, budget overspend, data loss, false
acceptance, unrecoverable state corruption, or failure of core orchestration):

| # | Finding | Impact on the intended workflow | Classification |
|---|---------|----------------------------------|----------------|
| D1 | If writing the archive raises (e.g. disk full), the error is lost and `tar_from_git` returns an empty bundle. | An empty bundle makes the hidden-test harness fail (the submission's package isn't present), so it **can't** produce a false acceptance, overspend or lose data. Operational control: keep free disk space for the Windows temp dir; `orch sandbox doctor` before runs. | Non-blocking, documented |
| D2 | A descendant of a git command that detaches into a new session can survive a git timeout (reproduced with POSIX semantics). | The orchestrator runs git on **Windows**, where `taskkill /T` kills the tree. Triggering it needs a malicious git alias or hook in the repository's git config, and `.git` is a protected path that workers can't modify. Stuck pipes still fail closed (no false success). | Non-blocking, documented |
