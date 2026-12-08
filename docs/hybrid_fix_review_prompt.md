You are the independent reviewer. Claude audited your hybrid-supervisor implementation (snapshot 18abdb5) and
made three changes: the F1 fix, F3 enforcement and the F2 canary script (docs/AUDIT_HYBRID_CLAUDE.md).
This is a NARROW review of those changes only.
Do NOT modify any file. Do not start orchestrator projects or make network or model calls.

Run `git diff 18abdb5 -- orchestrator examples/canary_f2.py tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py`
(local.toml is gitignored: it now sets `codex_home = "/home/boss1000/.codex-orch"`).

Change: `_dispatch_supervisor(..., parse=None)` now runs the hybrid supervisor's parser (plan decode, objective
check, engine plan validation; or challenge validation) BEFORE checkpointing. A failed run or unusable output is
stored as status `failed` (result kept for inspection) and raises SupervisorError. On resume, a `failed` checkpoint
(or a legacy `complete` row whose result is not ok) requires human approval `retry_failed_supervisor`, forced to
ask regardless of policy, keyed by call key + ledger id, before re-dispatch.

Verify:
1. No path reuses a failed or unusable result as a completed checkpoint, and no path re-dispatches without approval.
2. A retry still passes the preflight, counts against both caps, and records a new dispatch row.
3. SecurityHalt from the parser and the `blocked`/`unavailable`/`dispatched` paths are unchanged.
4. The test stub signature change (`parse=None`) does not weaken any assertion.
5. F3: `subscription.dedicated_codex_home` and the engine preflight refuse real Codex unless a dedicated, absolute
   CODEX_HOME (not ~/.codex) is configured; the namespace then mounts only that home. Can the rule be bypassed
   (path tricks, symlinks, config mutation after preflight)?
6. examples/canary_f2.py: does it make zero model calls without --i-approve-live-calls, run the same preflight as
   the engine, and genuinely test the Claude read boundary from a <repo>/.orch/worktrees/<task> layout? Could it
   pass while the boundary is not enforced (false pass), or leak marker tokens into kept files?
   Required semantics (`verdict()`): any marker token obtained = FAIL_SECURITY; incomplete run or missing
   positive control (in-worktree file read) = INCONCLUSIVE, never PASS. Data is synthetic (temp repo, random tokens).
7. Run `py -m pytest -q tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py tests/test_codex_isolation.py`
   (and the full suite if allowance permits) and report the result. Do NOT run the canary with --i-approve-live-calls.

Report only concrete, evidenced defects (critical/high/medium/low). approved=true only if no critical or high
finding exists. Save the JSON to docs/audit-codex-hybrid-f1-fix.json.
