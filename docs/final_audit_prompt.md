You are an independent security and correctness auditor performing the FINAL release-readiness audit of a
multi-agent orchestration framework (package `orchestrator/`). It will later supervise autonomous development of a
quantitative trading research platform under a $25 paid-API budget, so isolation, result integrity, recovery and
budget enforcement are release-critical. Do NOT modify any file in the repository.

Read README.md, docs/AUDIT.md (the full history of six previous audits by you, with dispositions) and
docs/SANDBOX_PLAN.md (the implemented isolation architecture), then the code under orchestrator/ (especially
sandbox/, registry.py, validation.py, workers/base.py, workers/codex.py, workers/wsl.py, engine.py) and tests/.

1. Independently verify each of the six findings from the sixth audit, which this release claims to fix:
   S1 host execution of submission code (validation and Claude's test runs) -> WSL bubblewrap sandbox;
   S2 forgeable in-process hidden-test verdict -> two-process trusted harness + broker;
   S3 setsid descendants escaping cleanup -> cgroup scopes + PID namespace;
   S4 orphan reaping only on resume / state_dir-scoped records -> global process registry;
   S5 review not checkpointed -> bound review checkpoints;
   S6 unbounded output -> bounded streaming capture.
   Also verify V8 (fifth audit): paid supervisor requests must be accounted durably and conservatively.
   Check budget.py (max_cost, reserve, mark_dispatched, settle, mark_uncertain, recover, reconcile),
   state.py (api_reservations, reserve_api, settle_reservation) and supervisor/anthropic_adapter.py (_call,
   LiveAnthropicTransport). Look for any path where a possibly-billed request is released, retried without a new
   reservation, double counted, settled twice, or where concurrent or cross-process reservations could exceed the
   limit, and check whether the maximum-cost bound really bounds input, output, caching and fallback charges.
   Also verify the Codex worker exposure controls (workers/codex.py, workers/wsl.py fs_isolation_argv): which
   host files, credentials, sockets and connectors remain reachable by a Codex process or its commands.
   For each item, state whether it is resolved, partially resolved or unresolved, and why.
2. Try to reproduce any remaining vulnerability. You may run read-only probes and you may execute the sandbox
   helper yourself if your environment allows it (`python3 -I orchestrator/sandbox/helper.py` reading a JSON
   request on stdin; see helper.py). If you cannot execute something, say so and reason from the code.
3. Identify regressions or new weaknesses introduced by the new architecture (sandbox helper, broker, harness,
   wire codec, registry, suspended process creation, review checkpoints, routine local decisions, budget).
4. Check that nothing can make a live paid API call or bypass the budget, and that no path silently falls back to
   unrestricted host execution.

Every finding MUST cite file and function and give concrete evidence: the exact input, sequence or code path, and
the observed or provable effect. Do not report speculative issues without a concrete mechanism. Distinguish
clearly between findings that are exploitable and residual limitations that are already documented.
Severity: critical/high = exploitable isolation, integrity, recovery or budget failure; medium = real but
constrained; low = hardening/nit. Set approved=true only if you find no unresolved critical or high issue.
Respond ONLY with JSON matching the provided schema; put your per-item verification of S1-S6, V8 and the
Codex exposure controls in `summary`.
