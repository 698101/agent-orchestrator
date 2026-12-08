# Independent audit of the Codex hybrid-supervisor implementation

Auditor: Claude (Opus 5.5), 2026-12-08. Subject: snapshot `18abdb5` on `dev/hybrid-supervisor-codex-20261208`
(Codex's revised proposal, implementation, tests and `HYBRID_SUPERVISOR_REVIEW.md`), against the owner's
seven-point brief. Method: code reading, local deterministic checks, and the full test suite. No model inference,
paid API calls or nested agent sessions were used.

**Verdict: CONDITIONAL GO** for development use and merging into a development line.
**NO-GO for live hybrid runs** until the activation conditions in §5 are met.

## 1. Tests

| Run | Result |
|---|---|
| Snapshot `18abdb5`, full suite | **228 passed, 1 skipped** (Windows symlink permission, environmental, pre-existing), 15 min |
| After audit fix (§3, F1) | **231 passed, 1 skipped** (+3 regression cases), 17 min |

Existing tests (183) are unmodified. The interrupted runs in `.dev-artifacts` (exit `0xC000013A`, Ctrl-C) were
environmental: Codex's session stopped at its usage limit. They were not code failures.

## 2. Verified controls (evidence)

| Area | Finding | Evidence |
|---|---|---|
| No paid API | Live Fable is refused three times: config validator, factory, engine. `zero_spend.enabled` cannot be set false. | `config.py:83,237`; `supervisor/__init__.py:21`; `engine.py:478`; tests `test_attestation_and_paid_config_are_fail_closed`, `test_factory_never_constructs_live_fable` |
| Subscription auth only | Claude must report `authMethod == "claude.ai"` and version ≥ 2.1.314 (installed: 2.1.339). Codex needs an explicit "Logged in using ChatGPT" and runs with `forced_login_method="chatgpt"`. Base-URL and Bedrock/Vertex/Foundry variables are stripped from worker environments. | `claude_code.py:98`; `codex.py:48,69`; `security.py` `_HARD_DENY` |
| Fail-closed billing precondition | Every real dispatch requires a fresh (≤24 h) timezone-aware owner attestation per provider. The notional-cost tripwire was removed. | `subscription.py`; `engine.py:212` |
| Engine-enforced limits | Task attempts bounded by `max_task_attempts`. Dependency cycles rejected. Repair batches validated as a whole. `max_project_rounds` enforced in the engine. Supervisor calls counted **before** launch against both the supervisor-call cap and the worker-run cap. | `engine.py:535,547,617,302,305`; `test_engine_caps_repair_rounds_even_for_hostile_supervisor`, `test_planning_counts_against_both_caps` |
| Independence | Planner ≠ challenger (config validator). Reviewer ≠ implementer (existing). Task acceptance stays rule-based (`MockSupervisor` + `_enforce_invariants`); no model can accept. Plan disagreement and uncertain retries are forced to human approval even if policy says `auto`. | `config.py:75`; `engine.py:204`; `test_revise_once_then_human_gate_even_if_policy_auto` |
| Checkpointing | Dispatch is recorded before launch. Result and usage are settled atomically. The binding covers op/round/step/worker/integration head/prompt/schema/config/code hashes. Uncertain calls need a human retry. Attestation renewal does not replay finished calls. | `engine.py:265-330`; `test_limit_resume_reuses_finished_supervisor_phases`, `test_uncertain_launch_requires_human_and_still_counts`, `test_attestation_renewal_does_not_replay_completed_calls` |
| Supervisor containment | Claude supervise runs with `--tools ""` (no tools; confirmed by `claude --help`). Codex supervise runs in its read-only sandbox. Both run in a disposable checkout of the integration head, with no raw logs. Writes or secrets in output mark the checkpoint `blocked`. | `claude_code.py:58`; `codex.py` `_sandbox` |
| No session traces | Searched both agents' local histories for rendered orchestrator prompts. None found in `~/.claude/projects` or `~/.codex` (sessions, history, SQLite logs). `--no-session-persistence` and `--ephemeral` hold in practice, so a later implementer session cannot read an earlier planner or challenger session. | local grep, 2026-12-08 |
| Claude file boundary (static) | `blockReadsOutsideWorkingDirectories` / `blockWritesOutsideWorkingDirectories` exist in the installed Claude 2.1.339 binary. Their **enforcement is not proven** (see F2). | `claude_code.py:54` |

## 3. Findings

| ID | Severity | Status | Finding | Resolution |
|---|---|---|---|---|
| F1 | Medium | **Fixed** (this audit) | A supervisor call that failed (CLI error, timeout) or returned unusable output (schema-invalid, cyclic plan, changed objective) was checkpointed as `complete`. Because the binding is deterministic, every resume re-raised the same error. The project was unrecoverable unless the config was changed, contradicting the recovery requirement. | The engine now runs the hybrid supervisor's parser **before** checkpointing. Unusable or failed calls are stored as `failed`, with the result kept for inspection. On resume a retry requires a human approval (`retry_failed_supervisor`, forced to ask, bound to the call and ledger row). Regression: `test_failed_supervisor_call_is_not_cached_and_retry_needs_human` (malformed, run failure, invalid plan). |
| F2 | High | **Open: canary prepared** (`examples/canary_f2.py`, owner approval needed) | Confidentiality of hidden tests against the Claude implementer depends on Claude Code's file-boundary settings (`state.db` and validation checkouts live outside the task worktree). The key names exist, but enforcement has not been demonstrated, and read-only is not confidentiality. Codex's side is contained by its WSL namespace (`state.db` is not mounted). | One supervised canary run before activation: plant a marker in `.orch/` and in a sibling directory, and confirm a Claude implement run cannot read either. Real schema acceptance by both CLIs is checked in the same run. |
| F3 | Medium | **Fixed** (engine refuses real Codex without a dedicated `CODEX_HOME`; machine profile uses `/home/boss1000/.codex-orch`; live namespace probe in `tests/test_f3_codex_home.py`) | Codex runs bind `~/.codex` **read-write** (`codex.py:107`). It holds `auth.json` and 68 interactive Codex session transcripts (including the takeover session). An orchestrated Codex run can read them, and can write to them. Orchestrated runs themselves leave no traces, so hidden tests leak this way only if they are discussed in an interactive Codex session. | Recommended: give orchestrated runs a dedicated `CODEX_HOME` with its own `codex login` (supported), so interactive history is never mounted. Not implemented: changes worker runtime config, outside this audit's minimal scope. |
| F4 | Medium | Open, owner action | Zero spend cannot be proven in code. Claude usage credits continue silently past plan limits, and ChatGPT Plus supports paid Codex credits and auto-reload. The attestation is a declaration, not proof. Compliance of automated local CLI use with each provider's current terms was **not verified** in this audit (no web access without a nested agent). | Before any live run: turn off Claude usage credits (claude.ai → Settings → Usage) and Codex credits/auto-reload (ChatGPT settings). Then attest in the project config. Check provider terms yourself. |
| F5 | Low | Open | The secret-pattern filter can false-positive (e.g. a hidden test containing `password = "xxxxxxxx"`), giving a permanent `blocked` SecurityHalt for that call. Fail-closed, but it needs manual intervention. | Accept; document. |
| F6 | Low | Open | The ≤24 h attestation lives in a protected config file. Renewing it changes a control, so a running project halts until `orch trust-controls`. This is daily friction, not a security defect. | Accept for now; revisit if it becomes burdensome. |
| D2 | Medium | Open, pre-existing | Detached POSIX git descendants (Codex review). | Unchanged. |

No critical findings. No finding weakens sandboxing, approvals, promotion or integrity controls; those modules
are unchanged apart from Codex's `run_bounded` error propagation (D1, covered by test).

## 4. Assessment against the seven-point brief

1. **Hidden-test isolation.** Codex side: contained (namespace). Claude side: depends on F2 (canary required).
   Session traces: none. Author vs implementer: fresh ephemeral sessions plus challenger critique; model
   correlation is residual (accepted, documented).
2. **Zero expenditure.** No API path. Overage depends on the owner's account settings (F4). Fail closed without
   attestation. The tripwire was rightly removed.
3. **Governance.** Every bound is engine-enforced and covered by tests. Model output is schema- and semantically
   validated, now including retry semantics (F1).
4. **Checkpointing.** Before/during/after-dispatch failures are covered. Approvals and validation evidence
   persist in SQLite.
5. **Efficiency.** Routine decisions use no model. Planning costs 2 calls on the happy path and at most 2×3 per
   round. Challenging every plan is justified: it is the only independent check on hidden-test quality. No probes,
   no retries without approval.
6. **Long-term suitability.** Adequate for a development orchestrator. Live trading stays outside: `live_trading_code = deny`,
   order-API scan, no broker credentials in worker environments. The future trading system must be a separate
   deployment with its own risk controls that no agent can override.
7. **Deliverables.** This report, the regression test, and `docs/hybrid_fix_review_prompt.md` for Codex.

## 5. Activation conditions (required before any live hybrid run)

1. Codex reviews the F1 fix (`docs/hybrid_fix_review_prompt.md`) with no new high/critical findings.
2. The owner disables paid overage on both accounts and records fresh attestations (F4).
3. One supervised canary run proves the Claude read boundary and schema acceptance (F2). It uses a small amount of
   included allowance.
4. Done: dedicated `CODEX_HOME` (F3). It needs its own one-time `codex login` (see `docs/ACTIVATION_CHECKLIST.md`).
5. Merge to `main` only with owner approval.
