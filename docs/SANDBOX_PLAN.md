# Sandbox milestone: plan

**Goal:** close the findings that six audit rounds have shown can't be patched in place:

- **S1 (critical):** submission code (validation, hidden tests, Claude's own pytest runs) executes on the Windows host
  with the user's filesystem and network rights.
- **S2 (high):** the hidden-acceptance verdict is produced inside the process that imports the submission, so it can
  be forged.
- **S3 (high):** POSIX/WSL descendants that call `setsid()` escape process-group cleanup.

Out of scope: anything about the live Fable supervisor (stays unfunded and disabled) and the trading platform.

## What this machine supports (probed 2026-11-28)

| Capability | Windows | WSL `Ubuntu` (user `boss1000`) |
|---|---|---|
| Docker / Podman | not installed | not installed |
| bubblewrap (`bwrap`) | n/a | `/usr/bin/bwrap` |
| Unprivileged user namespaces | n/a | yes (`max_user_namespaces=31005`) |
| cgroup v2 + `systemd --user` + `systemd-run --user --scope` | n/a | yes (`systemctl --user` running) |
| Python | 3.13 (`py`) | 3.14 (`python3`); **no pytest or pydantic** |

**Feasibility probe (passed):** a workload ran as
`systemd-run --user --scope -p MemoryMax=512M -p TasksMax=64 -- bwrap --unshare-all --die-with-parent --new-session …`
with read-only `/usr`, a tmpfs `/tmp` and a single bound work directory:

- The network was unreachable.
- `/home` and `/mnt/c` were not visible.
- A `setsid()` descendant was still inside the scope's cgroup, and `systemctl --user kill -s KILL <scope>` killed it.
  Before the kill there was 1 escapee; after it there were 0.

**Open:** `TasksCurrent` reported `[not set]` for the scope, so we still need to verify that the pids controller is
delegated and `TasksMax` is enforced.

So the plan uses **bubblewrap inside a transient systemd user scope in WSL**. That needs no new daemons and no admin
rights.

## Architecture

```
Windows orchestrator (trusted)                         WSL Ubuntu
───────────────────────────────                        ──────────────────────────────────────────────
engine ── SandboxBackend ── wsl.exe ──► orch-sandbox (trusted helper, Linux python3, stdlib only)
                                          │  1. unpack bundle into ext4 scratch (~/.cache/orch/runs/<id>)
                                          │  2. systemd-run --user --scope orch-<id>.scope
                                          │       MemoryMax, TasksMax, CPUQuota, RuntimeMaxSec
                                          │  3. bwrap --unshare-all --die-with-parent --new-session
                                          │       ro: /usr, toolchain venv   rw: /work only   no /home, /mnt
                                          │  4. stream bounded output; enforce byte cap
                                          │  5. teardown: kill scope, VERIFY cgroup empty, rm scratch
                                          └► JSON result on stdout (exit code, capped output, stats, cleanup_ok)
```

### Key design decisions

1. **Bundles, not mounts.** The exact validated commit is exported with `git archive <sha>` into a tarball and
   unpacked on WSL's ext4. The sandbox never sees `.git`, `.orch`, other worktrees, the Windows filesystem or shared
   git metadata. All writes go to a disposable copy.
2. **Two sandboxes for acceptance (S2).**
   - The **submission sandbox** runs the candidate code as a small RPC server: JSON over a pipe, which exposes only the
     public functions named in the task.
   - The **harness sandbox** holds the supervisor's hidden tests and a trusted pytest plugin that swaps the
     submission's modules for **proxies** forwarding calls over the pipe.
   - Assertions and the JUnit verdict are produced only in the harness sandbox, which the submission can't reach. The
     submission can only return values, and those values are what the tests judge.
   - Supervisor-written test code is itself treated as untrusted and runs sandboxed too, which closes the
     "supervisor hidden_files executed on the host" half of S1.
   - Constraint: hidden tests must exercise JSON-serialisable interfaces (numbers, lists, dicts, strings and named
     exceptions). That fits the planned quant library well. It doesn't fit UI or I/O-heavy code.
3. **Ordinary validation becomes advisory plus sandboxed.** The submission's own test suite runs in the submission
   sandbox. Its exit code is evidence for the supervisor and reviewer, but acceptance depends on the trusted harness
   verdict, a valid independent review and the deterministic invariants.
4. **cgroup is the process boundary (S3).** Every sandboxed run, and the Codex worker process itself, runs in its own
   transient scope. Process records store the scope name. Cleanup and recovery do `systemctl --user kill/stop`, then
   **verify** that `cgroup.procs` is empty before deleting the record. If they can't verify, the record is kept and the
   run fails closed (same contract as today).
5. **Toolchain venv.** A per-project venv (pytest plus the project's pinned dependencies) is built once, by
   `orch sandbox setup`, under `~/.cache/orch/toolchains/<hash>`. It's mounted read-only into every sandbox. Building
   it needs network access, so it's an explicit, approved step that never happens during a run.
6. **Claude's own test runs.** Claude Code runs natively on Windows, and its allowed `Bash(py -m pytest…)` is part of
   S1. Replace that rule with an allowed wrapper (`orch-test`) that sends the worktree's committed-plus-working state
   through the same submission sandbox. Claude keeps a fast test loop without running test code on the host.
7. **Fail closed.** If WSL, bwrap or the user systemd instance is unavailable, validation stops (`worker_unavailable`).
   A `host` backend stays available only for development, behind an explicit `security.validation_backend = "host"`
   setting plus an approval prompt, and is labelled unsafe in every report.

## Milestones

| # | Scope | Done when |
|---|-------|-----------|
| **M0** | Quick fixes from audit 6, before the sandbox: reap orphans under the lease at **every** entry point (`run`, `start`, `resume`, `promote`); move process records to repository scope (git common dir); checkpoint a completed review before its post-checks (S5); bounded, incremental output capture with a byte cap and termination on overflow (S6). | Regression tests for S4, S5 and S6; full suite green. |
| **M1** | `orch-sandbox` helper (Linux, stdlib only) and `SandboxBackend` on the Windows side: bundle export, scope plus bwrap launch, limits, bounded streaming, verified teardown, JSON result, scope-based process records and recovery. Verify pids-controller delegation (`TasksMax`) and add a fallback (`--unit` with a user slice, or document the limitation). | Red-team tests pass inside the sandbox: network blocked; `/mnt/c`, `~/.codex` and `.orch` unreachable; a `setsid` escapee, a fork bomb, a memory bomb and an output flood all contained and cleaned; teardown verified empty. |
| **M2** | Route all ordinary validation and project acceptance through `SandboxBackend`. `orch sandbox setup` builds toolchain venvs (approved, network on). The `orch-test` wrapper replaces Claude's host pytest permission. Run the Codex worker process in its own scope (fixes S3 for Codex). The `host` backend is gated. | The demo scenario passes end to end with validation sandboxed. No test code runs on the Windows host (checked by a canary that tries to write `.orch/state.db` and read `~/.codex/auth.json`). |
| **M3** | Trusted acceptance harness: submission RPC server, harness proxy plugin, exception mapping, call/time/size limits on the pipe, verdict only from the harness sandbox. Migrate the demo's hidden tests to the proxy interface. | Every earlier exploit fails: conftest neutering, rewriting hidden tests, forging JUnit via `sys.argv` plus `os._exit(0)`, and monkeypatching pytest from an imported module. |
| **M4** | Verification: the red-team suite in CI, docs (`README`, `AUDIT.md`), the live demo with real Codex and Claude, then an independent Codex audit. | The audit reports no critical/high findings, or only ones accepted in writing. |

Rough size: M0 is about half a day. M1 and M2 take most of the effort. M3 is the most design-sensitive. M4 is mostly
running and fixing. Each milestone ends with a full test run and a commit, and M1–M4 each end with a Codex audit.

## Risks and open questions

- **pids accounting** (`TasksCurrent` was `[not set]`): if the pids controller isn't delegated to the user manager,
  fork bombs are bounded only by `RuntimeMaxSec` and the namespace. Check this in M1; the fix may be
  `Delegate=yes`-style user-manager configuration.
- **Linux-only validation:** code under test must run on Linux. That's fine for the planned Python quant stack, but
  Windows-specific code would need a different backend (for example Windows Sandbox or AppContainer, which aren't
  available here without extra setup).
- **Proxy-harness expressiveness:** hidden tests limited to JSON-serialisable calls. Richer objects need explicit
  adapters. We need to decide how far to go in M3.
- **Codex token refresh:** the Codex process needs a writable `~/.codex`, so the Codex scope can't use the same
  read-only layout as test sandboxes. Codex's own command sandbox (landlock) still confines the commands it runs.
- **Performance:** archive, unpack and bwrap startup is expected to be well under a second per run on ext4. Toolchain
  venvs are reused.
- **WSL as a trust anchor:** the Linux helper runs as `boss1000`. A sandbox escape there would reach that user's WSL
  files (including `~/.codex`). bwrap plus user namespaces shrink that surface, but they aren't a VM boundary.

## Decisions needed from you before M1

1. **One-time network access** to build the sandbox toolchain in WSL (`python3 -m venv` plus `pip install pytest` and
   the project's dependencies). It's needed in M2, and the command is shown before it runs.
2. **Linux-only validation** for the hedge-fund codebase (recommended), or a requirement for Windows-native validation.
3. **Hidden tests through a JSON proxy interface** (recommended for M3), or a heavier VM-based design that allows
   arbitrary in-process tests.
4. **Claude's own test runs:** route them through the `orch-test` sandbox wrapper (recommended) or remove Claude's
   test permission entirely.
