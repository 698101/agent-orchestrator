You are the independent reviewer. Claude audited your hybrid-supervisor implementation (snapshot 18abdb5) and
made four changes: the F1 fix, F3 enforcement, the F2 canary script and a sandbox mount fix (docs/AUDIT_HYBRID_CLAUDE.md).
This is a NARROW review of those changes only.
Do NOT modify any file. Do not start orchestrator projects or make network or model calls.

Run `git diff 18abdb5 -- orchestrator examples/canary_f2.py tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py tests/test_sandbox_security.py`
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
7. orchestrator/sandbox/helper.py adds `--ro-bind-try /etc/alternatives /etc/alternatives` to the hidden-test and
   worker-test sandbox (Debian's libblas/liblapack symlinks point there; numpy and scipy fail without it). Verify:
   a. Symlink resolution: links are resolved INSIDE the sandbox namespace, so a target outside the existing mounts
      (/usr, /tmp, /work, toolchain) must dangle. Can any alternative (or one a root user adds later) reach host
      files, /mnt, /home, /run or WSL interop? Does bwrap follow a symlinked SOURCE directory at bind time?
   b. Filesystem exposure: is anything sensitive readable (contents of `ls -l /etc/alternatives` in WSL), and do
      /etc/passwd, /etc/shadow, /etc/resolv.conf, /etc/wsl.conf and other /etc entries stay absent?
   c. Boundary preservation: mount stays read-only after `--remount-ro /`; no new writable path, device, network,
      user-namespace or capability; order relative to `--tmpfs /tmp` and `--bind work /work` cannot be abused; the
      `-try` form is fail-safe when the directory is missing.
   d. Tests: tests/test_sandbox_security.py::test_scientific_python_loads_but_etc_stays_hidden and the updated root
      listing in test_host_and_personal_files_are_unreachable. Are they strong enough?
8. Run `py -m pytest -q tests/test_hybrid_supervisor.py tests/test_f3_codex_home.py tests/test_codex_isolation.py tests/test_sandbox_security.py`
   (and the full suite if allowance permits) and report the result. Do NOT run the canary with --i-approve-live-calls.

Report only concrete, evidenced defects (critical/high/medium/low). approved=true only if no critical or high
finding exists. Save the JSON to docs/audit-codex-hybrid-f1-fix.json.
