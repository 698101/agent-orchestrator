# Revised hybrid supervisor design

2026-12-08. Original Claude proposal reviewed in [HYBRID_SUPERVISOR_REVIEW.md](HYBRID_SUPERVISOR_REVIEW.md).
Implementation is under development on `dev/hybrid-supervisor-codex-20261208`. **Not production-approved.**
Fable stays disabled. No paid API/fallback, no merge to main, no live-provider smoke without verified billing
preconditions and independent audit. The original proposal is preserved in local `.dev-artifacts`.

## Architecture and decisions

| Decision | Final design and reason |
|---|---|
| ADR-01: Authority | Existing Python engine owns dispatch, approvals, validation, task acceptance, completion and promotion. Hybrid code delegates task decisions to existing deterministic rules; engine invariants remain authoritative. |
| ADR-02: Planning | Claude drafts, Codex challenges; roles can be swapped but must differ. Two cycles by default, at most three. All hidden tests are critiqued. Both calls use fresh disposable integration-head checkouts and the SUPERVISE role. Claude supervision has no tools; Codex is read-only inside its existing WSL containment. |
| ADR-03: Billing | Zero-spend mode cannot be disabled by configuration. Paid Fable config is rejected; factory and engine independently refuse live transport. Keep simulated API-budget tests and dormant transport code for historical coverage only. Positive subscription auth is required before every real dispatch. |
| ADR-04: Account precondition | Both account owners must disable credit consumption/overage and auto-reload. An explicit timezone-aware attestation expires within 24 hours. No automatic attestation. An account that cannot disable paid continuation is ineligible. These declarations are not technical proof of provider billing. |
| ADR-05: Removed tripwire | Notional cost remains informational, never a money cap or evidence of zero billed usage. No rolling spend estimator or optimistic damage bound. |
| ADR-06: Recovery | SQLite records dispatch before launch and atomically settles result + usage after security checks. Completed draft/challenge calls are reused. Uncertain dispatch requires a human retry; the dispatch still counts against limits. A crash between provider return and durable storage remains uncertain, not “exactly once”. |
| ADR-07: Binding | Checkpoint keys cover operation, round, cycle/step, worker, integration SHA, prompt, schema, semantic config and orchestrator code hashes. Renewal of billing attestation timestamps does not re-run finished inference. Model/settings/code/head changes invalidate the binding. |
| ADR-08: Governance | Plan disagreement requires human approval or deny, even if policy says auto. Approval binds to exact plan, challenge, head and config. The candidate is recorded for inspection. Approval does not waive structural, test, security, review or promotion gates. |
| ADR-09: Limits | Engine caps project rounds and task attempts, validates DAGs and whole repair batches. Supervisor dispatches count before launch against both worker-run and supervisor-call caps. No provider switching, paid fallback, scheduled retry or no-op inference probe. |
| ADR-10: Containment | Keep sandbox/harness/registry/lease/approval controls. Claude gets explicit outside-directory read/write restrictions and minimum CLI version; real workers require trusted validation; Codex requires its WSL namespace. CLI controls need real canary validation before activation. |
| ADR-11: Structured data | Hidden files cross CLI schemas as `[{path,content}]`; object properties are closed and required. Decode to existing Plan model with duplicate rejection. Empty, cyclic, oversized, self-reviewing, out-of-scope-control-path or objective-changing plans fail closed. |
| ADR-12: Secrets | Bound supervisor prompt size; reject recognizable secrets before vendor crossing and before storing results. No raw supervisor logs. Pattern detection is defense in depth, not comprehensive DLP. |
| ADR-13: Repair | Only when all tasks are accepted but project criteria fail, request a challenged repair batch. Original project criteria/hidden tests remain authoritative; repairs cannot replace them. Stop at engine round cap. |
| ADR-14: Scope | Reuse existing Python infrastructure. No new daemon, agent framework, OAuth handling, service subscription or paid endpoint. Focus remaining work on the hedge fund research system after audit. |

## Runtime flow

1. Check persisted control integrity, zero-spend account declarations, subscription login, CLI capability and
   existing isolation prerequisites. Missing prerequisites suspend without inference.
2. Draft a Plan; validate it structurally and check hidden-test payloads.
3. Challenge the complete plan, including hidden tests. Accept only a valid `approved=true` response with no
   high/critical issue. A rejection gets one revision by default, then exact-candidate human escalation.
4. Save plan/tasks atomically. Existing scheduling runs implementations, trusted hidden tests and independent
   reviews. Only engine gates can accept tasks. Protected-path/trading/command/promotion approvals stay intact.
5. Run original project criteria on the integration head. Deterministically complete or request bounded repair.
6. Usage/auth limits record provider suspension; explicit resume refreshes auth and continues incomplete work.
   Completed supervisor/task/review checkpoints are retained. No automated quota probe or billing fallback.

## Tables, interfaces and configuration

New `supervisor_calls` stores project/key/provider/status/result/ledger reference/time. Statuses are
`dispatched`, `complete`, `unavailable`, `blocked`. New `provider_limits` holds project/provider/time and a
sanitized fixed reason. No raw auth or quota response is persisted there. Existing tables are retained.

`Supervisor` interface stays unchanged. `HybridSupervisor` receives engine callbacks for dispatch, validation
and human resolution. It never starts a process or makes an API call. `WorkerRole.SUPERVISE` enforces read-only
behavior independently of the request's `read_only` flag.

Example (intentionally incomplete; do not fabricate billing attestations):

```toml
max_project_rounds = 3
max_task_attempts = 5

[supervisor]
kind = "hybrid"

[supervisor.hybrid]
planner = "claude"
challenger = "codex"
max_plan_rounds = 2
timeout_s = 900

[supervisor.anthropic]
enabled = false
transport = "simulated"

[zero_spend]
enabled = true
attestation_max_age_hours = 24
# claude_overage_disabled_at = "OWNER-VERIFIED ISO8601 UTC TIME"
# codex_overage_disabled_at = "OWNER-VERIFIED ISO8601 UTC TIME"
```

Default remains mock; machine profile is unchanged; no account attestation is supplied by this change.
`orch limits` inspects suspension records. `orch supervisor-calls` exports checkpoints and disagreement
candidates for the human auditor (contains hidden tests). `check-workers` checks login and prints billing
preconditions; it does not run inference. `resume` is manual. `trust-controls` remains necessary after a
human reviews legitimate code/config changes in an existing project.

## Residual limits and activation requirements

- Neither CLI login nor the local ledger proves provider account billing settings. Wrong/stale declarations
  can still permit spend. If zero-spend account state cannot be established, leave live operation disabled.
- Claude file boundaries are CLI controls, not a hostile-process OS sandbox. Real canary tests on supported
  Windows CLI versions and real schema smoke on both providers remain required, after safe billing setup.
- Codex's existing namespace still exposes its own login/session directory. Model/vendor correlation remains;
  “independent review” means a distinct worker invocation/provider, not independent training or knowledge.
- D2 (detached POSIX git descendants) remains an existing medium issue. No production certification covers it.
- No perfect semantic validator can prove generated hidden tests capture the intended research objective.
  Human objectives and review quality remain necessary. The system cannot approve its own deployment.
- Exactly-once inference is not promised. Uncertain-call approval is explicit, bounded and auditable.
- Hedge fund execution is outside this change. Trading controls remain deny-by-default; no broker, market-data,
  cloud compute or paid data service was configured or invoked.

See the handover and test-results documents for implementation evidence and remaining audit work.
