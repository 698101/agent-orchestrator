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
Status: **recorded, not yet fixed.** None of the round-3 fixes was reported as broken, but one of them introduced a new
defect (F9).

| # | Sev | Finding | Notes |
|---|-----|---------|-------|
| F1 | high | Validation executes submission code on the host (previously T1/R2/#1, now rated high). | Needs an OS sandbox. |
| F2 | high | The hidden-acceptance JUnit report is written by the same process that imports submission code, so an imported module can forge passing entries and `os._exit(0)`. | Same root cause as F1: in-process results can't be trusted. Needs an out-of-process trusted harness. |
| F3 | high | `run_process` deletes its record when the direct child exits, even if descendants that detached their streams keep running. The shared Windows job only kills them when the orchestrator exits. | Codex reports confirming a surviving descendant. Needs a per-run job (or process group) terminated before returning. |
| F4 | high | `resume` continues after `reap_orphans` reports KILL FAILED. The WSL `on_kill` result is ignored, and the record is deleted after a failed cancel or timeout cleanup. | Recovery has to stop when termination can't be confirmed. |
| F5 | medium | Corrective-round tasks aren't inserted atomically (open since R10/T8). | |
| F6 | medium | Protected files are restored before the approval is requested or the violation recorded, so with `ask` the violation disappears on resume. | Codex reports confirming it. |
| F7 | medium | Supervisor-call slots aren't reserved (open since R11/T9). | Codex reports confirming it. |
| F8 | medium | `max_attempts` isn't enforced by the engine, so a supervisor can REVISE forever (bounded only by `max_worker_runs`). | |
| F9 | medium | **Regression from T4:** the mock supervisor's corrective task copies the failed criterion id, which can be the reserved `hidden-acceptance`, so the engine rejects the repair task. | Breaks the project-level corrective path when only the hidden tests fail. |
