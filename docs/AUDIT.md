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
**Verdict: not approved.** 2 critical, 6 high and 5 medium findings. Status: **recorded, not yet fixed.**

- **Regression introduced by fix #12 (critical):** `WorktreeManager.restore_paths` now runs on
  `hidden_files` paths *before* `hidden_files_present` checks containment. A supervisor-supplied absolute or `../`
  path could make it delete a host file. The current MockSupervisor's paths are fixed and safe, but this must be
  fixed before any LLM supervisor goes live.
- **Still open (previously #1 and #2):** validation runs on the host, and the hidden tests run in the submission's
  pytest process.
- **Weakness in fix #8:** the PID-file lease has a race between creation and write, and on stale-lock removal. It
  should use an OS-held lock.
- **New:**
  - Worker processes can survive an orchestrator crash.
  - Worker completion isn't checkpointed before commit, so a crash re-runs the worker.
  - `promote` isn't bound to a completed project's final SHA and doesn't take the lease.
  - Git paths are parsed without NUL delimiters, so quoted or non-ASCII names can evade protected-path checks.
  - A review that failed to complete isn't a hard acceptance gate.
  - Corrective-round task insertion isn't atomic.
  - Supervisor call-count reservations exist only in memory.
  - Worker output is buffered without a limit.
  - `C:relative` drive-relative paths are accepted.
