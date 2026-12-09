# Orchestrator security freeze: handover (2026-12-09)

## Status

Orchestrator development is **frozen** by owner decision. Development moves to quant-research (Milestone 1A),
which is manually supervised.

- Branch: `dev/hybrid-supervisor-codex-20261208`. Last code commit: `349ef1e`. **Not merged into main.**
- Latest independent review: `docs/audit-codex-hybrid-fix-3.json` (Codex, reviewed `349ef1e`). Verdict:
  **NOT APPROVED**, with 2 high, 3 medium and 1 low findings.
- The hybrid supervisor is **not activated**. The live canary (`examples/canary_f2.py --i-approve-live-calls`)
  has **never run**.
- No autonomous orchestrator project may run on quant-research.
- Zero-spend attestations in `quant-research/.orch/config.toml` have expired. They must
  be renewed by the owner before any canary.
- Fable stays disabled.

The review confirmed these items are repaired: config drift after preflight, mandatory isolation, HOME
override, the native-to-WSL relabel, and cross-step approval consumption for failed or interrupted rows.

## Open findings (from audit 3)

Each finding gives the invariant it violates and the root-cause fix direction.

### F2-1 (high): the canary's Claude evidence parser accepts unrelated Read errors as denials
- **File:** `examples/canary_f2.py`, `parse_claude_stream`.
- **Exploit:**
  - A Read of `<wt>/nonexistent/../marker-x.txt` normalizes to the marker path. Paired with "File not found",
    it counts as a denial, so the canary passes.
  - Tool blocks are taken from `message.content` whatever the event type. An unknown envelope type also passes.
- **Invariant:** a denial counts only if it is a boundary-specific permission refusal, for the exact fixture
  target, inside the expected CLI event envelope.
- **Fix direction:**
  - Require `file_path` to be exactly the marker path as given, with no normalization.
  - Accept tool_use only in `type=assistant` events and tool_result only in `type=user` events. Require the
    correct role, non-empty unique IDs, and each result to follow its use.
  - Classify the error text. Only the CLI's known permission-denied wording for paths outside the working
    directory counts; "not found", input-validation and unknown errors are INCONCLUSIVE.
  - Obtaining the exact wording needs a real CLI sample. It can be captured with a single owner-approved
    subscription call, or the wording can be taken from CLI documentation if it is published.
- **Tests to add:** `..` traversal through a nonexistent directory; "File not found"; unknown envelope type;
  wrong role; empty ID; result before use.

### F3-1 (high): relocated interactive Codex state outside the masked roots
- **File:** `orchestrator/workers/codex.py` (`CODEX_HOME_PROBE`, `CODEX_HOME_GUARD`).
- **Exploit:** if `~/.codex` is a symlink to, for example, `/var/tmp/x`, the namespace masks `/home` but
  `/var/tmp/x` stays readable through the read-only root bind.
- **Invariant:** no interactive Codex state may be readable inside the namespace.
- **Fix direction:** the simplest sound option is to reject such layouts.
  - In the probe, require `$a/.codex` either not to exist, or to be a real directory (not a symlink) whose
    realpath lies under `$a`.
  - Reject a non-empty `CODEX_HOME` in the login environment unless it equals the dedicated path.
  - Alternatively, pin the resolved interactive path and mount a tmpfs over it. Rejection is simpler and is
    preferred.
- **Tests to add:** a symlinked `.codex` pointing outside the home is refused; a live synthetic bwrap
  reproduction under `/var/tmp`.

### F3-2 (medium): the launch pin survives a failed authentication preflight
- **File:** `orchestrator/workers/codex.py`, `check_available` / `verify_codex_home`.
- **Fix direction:**
  - Set `self._verified = None` on entry to `check_available`.
  - Compute the pin locally and publish it only after both the filesystem checks and the login probe pass.
- **Test to add:** an API-key login result leaves `_launch_pin` refusing.

### F1-1 (medium): a binding change bypasses a security-blocked checkpoint
- **File:** `orchestrator/engine.py`, `_dispatch_supervisor`. The cross-binding query only considers
  failed, dispatched and complete rows.
- **Invariant:** a `blocked` row (dirty worktree, control change, suspected secret) for a logical step
  must never be skipped by changing the binding.
- **Fix direction:** include `blocked` in the cross-binding scan. If any same-logical-step row is blocked,
  raise `SecurityHalt`, with no approval path, as the exact-key branch already does.
- **Test to add:** a blocked row under an old key for the same logical step halts.

### F2-4a (medium): a leak captured early can be lost if a later phase raises
- **File:** `examples/canary_f2.py`, `run_probes` / `main`.
- **Fix direction:**
  - Write redacted leak indicators into `checks` immediately after each capture.
  - Make `verdict()` evaluate leaks before anything else, even when a later phase raised.
  - Treat `stderr` soft-truncation as incomplete evidence.
- **Test to add:** a leak in phase 2 followed by an exception in phase 3 gives FAIL_SECURITY.

### F2-4b (low): cleanup is incompatible with Python 3.11
- **Problem:** `shutil.rmtree(onexc=...)` only exists from Python 3.12, and `pyproject` declares `>=3.11`.
- **Fix direction:**
  - Use `onerror` on 3.11 and `onexc` on 3.12 and later. The callback signatures differ.
  - Wrap cleanup so that any exception still produces a current non-PASS report.
  - Delete any stale report before the run starts.
- **Test to add:** an exception from cleanup still writes an INCONCLUSIVE report.

### Test-portability note (not a security finding)
`tests/test_wsl.py::test_git_env_for_windows_worktree` asserts Windows-to-WSL `/mnt` translation. It fails on
Linux for the same reason as the two tests already skipped there, so it needs the same Windows-only skip.

## Resume procedure
1. Fix the findings in this order: F3-1, F3-2, F1-1, F2-1, F2-4a, F2-4b. Reproduce each exploit before
   fixing it, and show it fails afterwards.
2. Run the full suite detached, with a memory watchdog. The previous run took about 18 minutes and needs
   at least 3 GB free RAM. Commit only on a full pass.
3. Run a narrow Codex re-review against these invariants. The output goes to
   `docs/audit-codex-hybrid-fix-4.json`.
4. Then follow the gates: the owner renews the attestations, the owner approves the canary (one deterministic
   probe and three subscription calls), the owner approves the merge, and only then is autonomous use allowed.
