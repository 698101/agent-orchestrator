# Execution isolation: implemented architecture

This file started as the plan for the sandbox milestone. It now describes what was **built and verified**. The
original plan's milestones M0–M3 are implemented. M4 (independent audit) is recorded in [AUDIT.md](AUDIT.md).

## Verified capabilities of this machine (2026-11-29)

| Capability | Result | How it was verified |
|---|---|---|
| bubblewrap | `bwrap 0.11.1` in WSL `Ubuntu` | `orch sandbox doctor` |
| User namespaces | available (`max_user_namespaces=31005`); nested ones blocked with `--disable-userns` | `test_nested_user_namespaces_blocked` |
| cgroup v2 controllers delegated to the user manager | `memory`, `pids` (**not** `cpu`) | `/sys/fs/cgroup/.../user@1000.service/cgroup.controllers` |
| Limits on a scope in `app.slice` | **NOT enforced**: no `memory.max`/`pids.max`; a fork bomb reached 20,455 processes | probe, 2026-11-29 |
| Limits on a scope in a dedicated slice (`orchsbx.slice`) | **enforced**: `memory.max`/`pids.max` materialise; the fork bomb stops at the limit; the memory bomb is OOM-killed (`Result=oom-kill`) | `orch sandbox doctor` (`limits_enforceable`), `test_fork_bomb_is_contained`, `test_memory_bomb_is_contained` |
| Passwordless sudo | no (so no system-level configuration changes were possible or needed) | `sudo -n true` |

**Blocker found and worked around:** the scope placement systemd uses by default (`app.slice`) silently ignores
`MemoryMax`/`TasksMax`. Every sandbox scope is now placed in `orchsbx.slice`. Before any validation runs,
`orch sandbox doctor` and the engine's readiness check confirm that the limits actually materialise, and the
engine fails closed if they don't.

**Not available:** a CPU quota. The cpu controller isn't delegated in WSL, so CPU use is bounded by the wall-clock
limit (the helper kills the scope).

## Execution boundary

```
Windows orchestrator (trusted)                      WSL Ubuntu (user boss1000)
────────────────────────────────────                ─────────────────────────────────────────────────────────────
Validator ─ WslSandboxExecutor ─ wsl.exe ─────────► orchestrator/sandbox/helper.py (trusted, stdlib only)
            (child created SUSPENDED, put in          1. extract bundle with tarfile filter="data" into
             a kill-on-close job, recorded in            ~/.cache/orch/runs/<id>/work   (0700, disposable)
             the global registry, then resumed)       2. systemd-run --user --scope --slice=orchsbx.slice
                                                         -p MemoryMax -p MemorySwapMax=0 -p TasksMax
                                                      3. bwrap --unshare-{user,pid,net,ipc,uts,cgroup}
                                                         --disable-userns --cap-drop ALL --die-with-parent
                                                         --new-session --clearenv  ro:/usr (+ro toolchain)
                                                         tmpfs:/tmp  rw:/work  --remount-ro /
                                                      4. bounded stdout/stderr; wall-clock limit
                                                      5. SIGKILL the cgroup, VERIFY cgroup.procs empty, reset unit,
                                                         remove scratch -> one JSON result line on stderr
```

What a sandboxed process can see: `/bin /dev /lib /lib64 /proc /sbin /tmp /usr /work` and nothing else. There is
no `/home`, `/mnt` (Windows drives), `/run` (D-Bus/systemd sockets), `/etc`, `/sys` or `/init`. The environment is
cleared, and there is no network interface except loopback.

## Validation methods and their trust level

| Method | Where it runs | Trust | Suitable for |
|---|---|---|---|
| **Hidden acceptance via the trusted harness** (`Validator.verify_hidden`, `wsl-sandbox` backend) | two separate sandboxes: the submission's RPC server, and the harness holding the hidden tests. The orchestrator's broker relays only bounded JSON messages between them. | **Trusted** (`CriterionResult.trusted=True`). Assertions, expected values and the verdict never share a process, filesystem or namespace with submission code. | release acceptance of untrusted code |
| Ordinary command criteria (the submission's own pytest suite) | one sandbox | **Untrusted evidence**: the submission produces it and could fake its exit code. Used as feedback and review input, never as the acceptance verdict. | development signal |
| Claude's own test runs (`orchestrator/sandbox/worker_test.py`, the only shell command Claude may run) | one sandbox | advisory to the agent | agent inner loop |
| Codex's own test runs | Codex's vendor sandbox (`--sandbox workspace-write`: no network for commands, writes confined to the worktree) inside an outer bubblewrap namespace (private PID and IPC namespaces; Windows drives, Linux home except `~/.codex`, `/run` and `/tmp` hidden) inside a dedicated cgroup scope (`orch-wrk-*`) | advisory. **Weaker than the validation sandbox:** the Codex process has network access and can read the read-only Linux system and `~/.codex`. | agent inner loop |
| `host` backend (`sandbox.backend = "host"`) | Windows host, no isolation | **Never trusted.** Gated by approval `unsafe_host_validation`, and cannot satisfy `require_strong_isolation`. | trusted workloads and the orchestration-logic test suite only |

**Not claimed:** arbitrary Python can't be validated safely *in-process*. The trusted harness works because the
untrusted code runs in a different, isolated process. Hidden tests must therefore talk to the submission through
plain data: numbers, strings, lists/tuples/dicts/sets, bytes, iterators materialised to lists, and exceptions
reported by type name. Anything else comes back as an opaque value that never compares equal. The harness provides
a small `pytest` subset: `approx`, `raises`, `fail`, `skip`, `mark.parametrize`, `mark.skip`.

## Process containment

| Process | Containment | Reaped by |
|---|---|---|
| Every Windows child (workers, wsl.exe, validation) | created suspended → per-run kill-on-close Job Object → resumed, so no descendant can start outside the job. The job is terminated on every exit path, and closing the orchestrator kills it. | global registry |
| Sandboxed workloads | dedicated cgroup scope (descendants that call `setsid()` stay in it) **and** bwrap's PID namespace (the kernel kills the namespace when its init dies) | helper teardown (verified), then the registry |
| Codex (WSL) | its own cgroup scope `orch-wrk-*` in `orchwrk.slice`. A verified kill runs after every run, including normal exits. | global registry |

The **global process registry** (`%LOCALAPPDATA%\agent-orchestrator\registry`) doesn't depend on any project's
state folder:
- Each entry records its owner as (pid, process creation time), which defeats PID reuse.
- Every entry point (`start`/`run`, `resume`, `promote`, `orch reap`) reaps entries whose owner is gone.
- Entries of live orchestrators are never touched.
- A kill that can't be verified keeps its entry and blocks the run.
- Corrupt entries are quarantined (`*.bad`), not deleted.

## Remaining limitations

- **This is not a VM.** The sandbox is Linux user/mount/PID/net namespaces plus cgroups, running as the Linux user
  `boss1000`. It is suitable for controlled development, but it must **not** be treated as equivalent to a
  dedicated virtual machine: a kernel or bubblewrap escape would reach that user's WSL files, including `~/.codex`.
- **No CPU quota** (the controller isn't delegated). The wall-clock limit bounds CPU time.
- **Linux-only validation.** Code under test must run on Linux (fine for the planned Python quant stack).
- **Hidden-test expressiveness.** The interface carries plain data only; richer objects need explicit adapters.
- **Codex (residual risk).** The Codex process needs network access and its login, so it can't use the validation
  sandbox. It runs with account connectors and plugins switched off, inside a mount namespace that hides Windows
  drives, the Linux home (except `~/.codex`), `/run` and `/tmp` (verified by `tests/test_codex_isolation.py`). It
  can still read the read-only Linux system and `~/.codex`, including history from your other Codex sessions.
  Its output is never trusted without the harness verdict and an independent review.
- **Accepted for the initial controlled development release** (by the project owner): Linux-only validation,
  plain-data hidden-test interfaces, no CPU quota (time, memory and process limits enforced), the skipped
  symlink test (junctions are verified to fail safely instead), and no network during sandboxed validation.
- **Toolchain.** pytest and its pure-Python dependencies are copied from this machine's Python
  (`orch sandbox setup`, no network). Projects that need compiled dependencies (numpy etc.) will need a toolchain
  built with network access, which is an explicit, separate step.
- **Known non-blocking edge cases** (final verification, see [AUDIT.md](AUDIT.md) D1/D2): an archive write failure
  (e.g. disk full) yields an empty bundle, which makes acceptance fail rather than pass; a detached descendant of a
  git command could outlive a git timeout under POSIX semantics (the orchestrator runs git on Windows, and `.git`
  is protected from workers). Operational control: keep free disk space and run `orch sandbox doctor` before runs.
