You are the independent reviewer. Claude audited your hybrid-supervisor implementation (snapshot 18abdb5) and
made ONE change, finding F1 in docs/AUDIT_HYBRID_CLAUDE.md. This is a NARROW review of that change only.
Do NOT modify any file. Do not start orchestrator projects or make network or model calls.

Run `git diff 18abdb5 -- orchestrator/engine.py orchestrator/supervisor/hybrid.py tests/test_hybrid_supervisor.py`.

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
5. Run `py -m pytest -q tests/test_hybrid_supervisor.py` and report the result.

Report only concrete, evidenced defects (critical/high/medium/low). approved=true only if no critical or high
finding exists. Save the JSON to docs/audit-codex-hybrid-f1-fix.json.
