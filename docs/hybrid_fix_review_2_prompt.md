You are the independent reviewer. Claude addressed the seven findings in docs/audit-codex-hybrid-f1-fix.json
(reviewed SHA f8175cf). This is a NARROW re-review of those corrections only. Do NOT modify files, start
orchestrator projects, make network or model calls, or run the canary with --i-approve-live-calls.

Run `git diff f8175cf -- orchestrator examples/canary_f2.py tests`.

For each finding, confirm it is closed or state precisely why not:
- F3-1: `subscription.dedicated_codex_home` (canonical spelling, no `.`/`..`/empty components, never `.codex`);
  `CodexWorker.verify_codex_home` (in-WSL: real non-symlink dir, canonical realpath, user-owned, not inside, not
  containing, and not the same dev:inode as $HOME/.codex) runs in every `check_available`; `build_wsl_argv` mounts
  only the pinned path, sets CODEX_HOME from it, has no ~/.codex fallback, and runs `CODEX_HOME_GUARD` inside the
  namespace to compare dev:inode before exec. Any remaining alias or TOCTOU path?
- F2-1/F2-2/F2-3/F2-4: examples/canary_f2.py now uses `engine.worker_preflight` (extracted, unchanged logic);
  per-marker evidence comes from Claude CLI `permission_denials` and Codex `command_execution` events; failed calls
  are INCONCLUSIVE; leaks are scanned in reply, error, structured output, raw logs and worktree files; raw
  artifacts are always deleted and the report is redacted. Can it still produce a false PASS?
- F1-1: `_dispatch_supervisor` gates any unresolved failed/dispatched/legacy-not-ok row under a different key
  (supervisor calls are sequential) and marks it `superseded` after approval. Any bypass or false block?
- MOUNT-1: the test asserts the mount's `ro` flag from mountinfo and statvfs, no link escapes, and SciPy.

Run `py -m pytest -q tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py tests/test_canary_f2.py
tests/test_codex_isolation.py tests/test_sandbox_security.py` and report the result.

Report only concrete, evidenced defects (critical/high/medium/low). approved=true only if no critical or high
finding remains. Save the JSON to docs/audit-codex-hybrid-fix-2.json.
