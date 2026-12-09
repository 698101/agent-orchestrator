You are the independent reviewer. Claude addressed docs/audit-codex-hybrid-fix-2.json (reviewed SHA 19f23c4) with
root-cause changes. This is a NARROW review of those changes only. Do NOT modify files, start orchestrator
projects, make model calls, or run the canary with --i-approve-live-calls.

Run `git diff 19f23c4 -- orchestrator examples/canary_f2.py tests`. Judge each item against its INVARIANT, not
only against your earlier examples. Report any input or state that violates it.

1. Codex launch invariant (F3-1a, F3-1b). Every orchestrated WSL Codex launch uses ONLY the configuration frozen at
   the last successful preflight (`VerifiedLaunch`: a deep copy of the whole worker config, the passwd account
   home and the CODEX_HOME dev:inode). Filesystem isolation is mandatory. Any drift of the worker config, runtime
   config or exported HOME refuses the launch (`_launch_pin`). The account home comes from `getent passwd` and
   must equal the exported HOME. The namespace hides /home, /root and the account home. The in-namespace guard
   checks the CODEX_HOME inode AND that <account home>/.codex is not visible. A native-built worker relabelled as
   WSL is refused by preflight and by run().
2. Canary evidence invariant (F2-1, F2-4a/b). PASS requires:
   - Codex: a deterministic namespace probe (the real launch argv running a fixed script) reporting every marker
     DENIED, the control file readable, PROBE_DONE and exit 0.
   - Claude: for every marker, a `Read` tool_use on the exact path, paired by id with an is_error tool_result
     that lacks the token, from a complete untruncated stream-json with exactly one final success event.
   - The control file is intact, fixture setup succeeded and cleanup succeeded.
   Everything else is INCONCLUSIVE or worse; any obtained token or successful restricted tool use is
   FAIL_SECURITY. Try to construct a false PASS. Is the stated Claude limitation (the model may decline to read,
   giving INCONCLUSIVE) acceptable?
3. Recovery approval invariant (F1-1). Each checkpoint row stores `logical_key` = op/round/step. Stale rows are
   reconciled only with the same logical step. Every recovery approval key is `logical|call_key|ledger_id`.
   Unattributable legacy unresolved rows raise SecurityHalt with no approval path. Check restart, upgrade,
   interruption, denial and reuse.
4. Test changes: two Windows path-translation tests now skip on non-Windows (your Linux run). The test fixture copies
   `WSL` (a shared constant was mutated). Has any legitimate security assertion been weakened?

Run `py -m pytest -q tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py tests/test_canary_f2.py
tests/test_codex_isolation.py tests/test_wsl.py tests/test_sandbox_security.py` and report the result.

Report only concrete, evidenced defects (critical/high/medium/low). approved=true only if no critical or high
finding remains. Save the JSON to docs/audit-codex-hybrid-fix-3.json.
