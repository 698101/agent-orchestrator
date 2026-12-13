# agent-orchestrator

A small Python framework that coordinates a **supervisor** and two interchangeable
**coding-agent workers**: OpenAI Codex CLI and Claude Code. They plan, implement,
cross-review, validate and correct software in isolated git worktrees, with
persistent state, budget controls and human approval gates.

The supervisor is currently a deterministic **MockSupervisor**. Optionally it runs as a
**simulated Fable 5.2 adapter**, which builds real Messages API requests but answers
them offline. Nothing makes paid API calls. The workers run through their official
CLIs on your existing subscriptions.

> **Status: frozen.** The latest independent audit of the hybrid supervisor returned **NOT APPROVED** (2 high, 3 medium,
> 1 low finding open). Do not activate it, run the live canary, run it on another project or merge the development
> branch into `main`. See [Project status](#project-status).

> Scope: orchestration infrastructure only. It contains no trading system, and live trading
> is actively blocked (see Security).

## Vision and repositories

The long-term goal is an AI-driven systematic research platform ("AI hedge fund"). AI agents will propose, implement
and test investment strategies, and an independent, reproducible validation pipeline decides what survives.

| Repository | Purpose | State |
|---|---|---|
| `agent-orchestrator` (this one) | Coordinates Claude Code and Codex as coding agents, with sandboxing, cross-review, budgets and approval gates | **Frozen** |
| [`quant-research`](https://github.com/698101/quant-research) | Point-in-time market data, quality checks, backtester and metrics | Active development, manually supervised; its audit is also not approved yet |

New contributors should normally start with `quant-research`.

## Project status

| Branch | Content | Review |
|---|---|---|
| `main` | Orchestrator with the mock supervisor, sandboxed validation and trusted acceptance harness | Final narrow Codex verification: no critical or high finding; two medium findings accepted as non-blocking ([docs/AUDIT.md](docs/AUDIT.md)) |
| `dev/hybrid-supervisor-codex-20261208` | Adds the hybrid supervisor (Claude plans, Codex challenges) on subscription logins | Third audit: **NOT APPROVED**. Never activated, never merged |

**Implemented:** planning and review loop, git-worktree isolation, SQLite state and recovery, budget ledger, WSL sandbox,
hidden acceptance harness, mock and simulated supervisors. On the development branch also the hybrid supervisor and
its canary script. The canary has never been run live.

**Not done:** closing the six open findings, the live canary, activation, any autonomous project run.

Open findings ([docs/SECURITY_FREEZE_HANDOVER.md](https://github.com/698101/agent-orchestrator/blob/dev/hybrid-supervisor-codex-20261208/docs/SECURITY_FREEZE_HANDOVER.md) has causes and fix directions):

| ID | Severity | Finding |
|---|---|---|
| F2-1 | High | The canary's evidence parser accepts unrelated read errors as denials |
| F3-1 | High | Interactive Codex state behind a symlink can stay readable inside the namespace |
| F3-2 | Medium | The launch pin survives a failed authentication preflight |
| F1-1 | Medium | Changing the binding bypasses a security-blocked checkpoint |
| F2-4a | Medium | A leak captured early can be lost if a later phase raises |
| F2-4b | Low | Cleanup is incompatible with Python 3.11 |

**Roadmap:** frozen until the owner lifts the freeze; then fix the findings, re-audit, owner-approved canary,
owner-approved merge, and only then supervised use on `quant-research`.

## Repository structure

```
orchestrator/    engine, state, budget, security, validation, worktrees, CLI
  workers/       Claude Code and Codex adapters, WSL runtime, fake worker
  supervisor/    mock, simulated Anthropic and hybrid supervisors
  sandbox/       WSL sandbox backend and acceptance harness
tests/           unit, end-to-end and adversarial sandbox tests
examples/        offline demo scenario, sample project, audit and canary scripts
docs/            audits (reports are kept unmodified), design, operations, freeze handover
```

How the AI tools are used: Claude Code and Codex both implement; the one that did not write a change reviews it; Codex
performs the independent audits; the owner approves merges, spending and activation. Contribution rules are in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Requirements

- Python 3.11+ (tested on 3.13), `pydantic>=2`, `pytest`. No other runtime dependencies.
- git ≥ 2.30
- Claude Code CLI logged in with a claude.ai subscription (`claude auth status` shows `"authMethod": "claude.ai"`).
- Codex CLI logged in with ChatGPT (`codex login status`).
- The sandbox tests need Windows with WSL 2 (Ubuntu, systemd, bubblewrap).

Neither CLI login is needed to read the code, run the unit tests or run the offline demo.

Several tests contain the original developer's WSL user name and paths, so expect failures in the WSL-dependent test
files on another machine. The pure-Python tests and `py -m orchestrator demo` need no such setup, apart from the
sandbox backend that the demo's validation uses.

## Quick start

```powershell
git clone https://github.com/698101/agent-orchestrator.git
cd agent-orchestrator
py -m venv .venv; .venv\Scripts\Activate.ps1
py -m pip install -e ".[dev]"
Copy-Item local.example.toml local.toml   # then set your own WSL distribution and user
py -m pytest -q                       # orchestration logic + adversarial tests on the real sandbox (about 18 minutes)
py -m orchestrator check-workers      # verifies both CLIs are installed + subscription-authenticated
py -m orchestrator sandbox setup      # one-time: install the offline pytest toolchain into the WSL sandbox
py -m orchestrator sandbox doctor     # verifies isolation limits are ACTUALLY enforced (fails closed if not)
py -m orchestrator reap               # clean up processes left by crashed orchestrators (never live runs)
py examples/verify_workers.py         # live: each worker does a tiny implement + read-only review
py -m orchestrator demo               # offline end-to-end demo (deterministic scripted workers)
py -m orchestrator demo --live        # same scenario with the real Codex + Claude Code CLIs
```

On your own repository:

```powershell
py -m orchestrator init   --repo C:\path\to\repo          # writes .orch/config.toml
py -m orchestrator run    --repo C:\path\to\repo --objective "Add X with tests"
py -m orchestrator run    --repo C:\path\to\repo --scenario plan.json   # explicit mock-supervisor plan
py -m orchestrator status --repo C:\path\to\repo
py -m orchestrator pause  --repo C:\path\to\repo          # from another terminal; stops at next phase boundary
py -m orchestrator resume --repo C:\path\to\repo
py -m orchestrator approvals / approve <id> / deny <id> --repo ...
py -m orchestrator budget --repo C:\path\to\repo          # per-call token/cost ledger
py -m orchestrator promote --repo C:\path\to\repo         # merge the assessed integration commit into your branch (approval required)
py -m orchestrator trust-controls --repo C:\path\to\repo  # after reviewing changed orchestrator code/config, re-trust them
```

## Architecture

```
            objective
                │
        ┌───────▼────────┐   plan / assess_task / assess_project  (Pydantic-validated JSON)
        │   Supervisor   │◄──────────────────────────────────────────────┐
        │ mock | anthropic(simulated|live)                               │
        └───────┬────────┘                                               │
                │ Plan: tasks, assignee, reviewer, acceptance criteria,  │ evidence (compressed)
                │       hidden acceptance tests, dependencies            │
        ┌───────▼──────────────────────── Engine ─────────────────────────┴──┐
        │ scheduler (deps + asyncio concurrency)  →  per-task attempt loop:   │
        │  1 implement  (assignee, own worktree, write-sandboxed)  ─ checkpoint│
        │  2 security   (protected paths, integrity hashes, live-trading scan) │
        │  3 validate   (allowlisted commands + supervisor-held hidden tests) ─ checkpoint │
        │  4 review     (the OTHER worker, read-only, JSON schema)            ─ checkpoint │
        │  5 decide     (supervisor: accept / revise / fail / escalate)       ─ checkpoint │
        │  accept → merge into orch/integration; revise → corrective prompt   │
        │ final: project acceptance on integration branch → supervisor verdict│
        └───────┬──────────────────────────────┬──────────────────────────────┘
                │                              │
     ┌──────────▼─────────┐        ┌───────────▼─────────┐
     │ CodexWorker         │        │ ClaudeCodeWorker     │   both implement Worker.run(req)
     │ codex exec --json   │        │ claude -p --output-  │   → WorkerResult (untrusted)
     │ --sandbox …         │        │ format json …        │
     └─────────────────────┘        └──────────────────────┘
   SQLite (.orch/state.db): projects, tasks, attempts(phase), events, ledger, approvals
```

| Module | Responsibility |
|---|---|
| `models.py` | Pydantic models for plans, tasks, evidence, decisions, worker I/O |
| `config.py` | TOML config → validated model; prices, limits, approval policy |
| `state.py` | SQLite persistence; every transition committed immediately (WAL) |
| `engine.py` | Scheduler, attempt pipeline, checkpoints, recovery, final assessment |
| `workers/` | `claude_code.py`, `codex.py` (CLI adapters), `fake.py` (deterministic), `base.py` (subprocess runner, kill-tree, limit detection) |
| `supervisor/` | `base.py` interface, `mock.py` rules, `anthropic_adapter.py` (Fable, dormant), factory |
| `budget.py` | Pricing, pre-request estimation, ledger, suspension, iteration caps |
| `context.py` | Deterministic evidence compression to fit a token budget |
| `security.py` | Env scrubbing, path guard, integrity monitor, allowlist, approvals, live-trading scan |
| `validation.py` | Runs allowlisted validation commands; injects/removes hidden acceptance files |
| `worktree.py` | Per-task git worktrees/branches; integration branch; promote |
| `cli.py` | Terminal interface |

### Worker CLI invocation (verified on Claude Code 2.1.332 / codex-cli 0.145.0)

| | Claude Code | Codex |
|---|---|---|
| Headless | `claude -p --output-format json` (prompt on stdin) | `codex exec --json -o last.txt -` (prompt on stdin) |
| Implement sandbox | `--permission-mode acceptEdits` (edits only inside cwd), tools `Read,Edit,Write,Glob,Grep,Bash`, Bash limited to `pytest` patterns | `--sandbox workspace-write -C <worktree>` (writes in cwd only, no network) |
| Review sandbox | `--tools Read,Glob,Grep --permission-mode dontAsk` | `--sandbox read-only` |
| Structured output | `--json-schema` → `structured_output` | `--output-schema file` → last message |
| Isolation | `--setting-sources "" --strict-mcp-config --no-session-persistence --disable-slash-commands`; no WebFetch/WebSearch | `--ignore-user-config --ephemeral` |
| Auth | subscription OAuth; `check_available` refuses any non-`claude.ai` auth method | ChatGPT login; refuses API-key login |

`--bare` is deliberately **not** used: it forces `ANTHROPIC_API_KEY` auth, which would bill per token.

### Codex inside WSL (this machine's setup)

On this machine Claude Code runs natively on Windows and Codex runs inside WSL. A gitignored machine profile, `local.toml` (template: `local.example.toml`), selects the runtime. It sits beneath every project config, and the integrity monitor watches it:

```toml
[workers.codex]
runtime = "wsl"
[workers.codex.wsl]
distro = "Ubuntu"                                 # `wsl -l -v`
user = "boss1000"                                 # owner of the existing ChatGPT login (~/.codex)
executable = "/home/boss1000/.local/bin/codex"
```

`workers/wsl.py` handles the WSL side:

| Concern | Handling |
|---|---|
| Distro / user | `wsl.exe -d <distro> -u <user>`. `check-workers` verifies that the distro exists, `timeout(1)` is present, `codex --version` works and `codex login status` reports a ChatGPT login (an API-key login is refused). |
| Paths | `C:\x\y` → `/mnt/c/x/y` (`mount_root` is configurable). This applies to the workspace (`-C`, `--cd`), the `-o` last-message file and `--output-schema`. UNC and relative paths are rejected. |
| Git worktrees | Windows worktrees store a `gitdir: C:/…` that Linux git can't follow. The adapter passes `GIT_DIR` and `GIT_WORK_TREE` as translated paths, plus `core.filemode=false` (drvfs shows files as 0777) and `safe.directory`. Verified: Linux git inside the worktree shows only real changes. |
| Environment | `env -i` with an explicit allowlist: `HOME`, `USER`, `LOGNAME`, `PATH=/usr/local/bin:/usr/bin:/bin`, `LANG`, `TERM`, `NO_COLOR` and the git variables above. The Windows PATH and `WSLENV`-forwarded variables never reach Codex. The Windows-side `wsl.exe` also gets the scrubbed allowlisted environment. |
| Processes | Linux `timeout -k 15 <n>s` owns the process group. Its pid goes to a pid file, and on cancel or timeout the orchestrator runs `kill -TERM pid; kill -KILL -pgid` inside WSL before killing `wsl.exe`. Verified: no Linux processes remain after a cancel. Exit code 124/137 is reported as a timeout. |
| Output | Same as native: `--json` events for usage, `-o` for the final message, `--output-schema` for reviews. |
| Tests | Windows `py` isn't on the Linux PATH, so Codex is told to use `python3 -m pytest` if it's available. The orchestrator always re-runs validation itself on Windows. |

`py examples/verify_workers.py codex` runs a real implement and review task through WSL inside a worktree created by Windows git.

### Recovery model

Each attempt records a phase: `started → implemented → validated → reviewed → decided`.
On `resume` (after Ctrl-C, a crash, a pause, a budget suspension, a provider usage limit or an approval):

- `started`: partial uncommitted edits are discarded (approval category `reset_worktree`), and the implementer runs again.
- `implemented` / `validated` / `reviewed`: the work is resumed from the next phase. Completed worker runs are never repeated.
- Stale `index.lock` files are removed. Running subprocesses are killed as a process tree on cancel or timeout.

### Supervisor → Fable transition (configuration only)

```toml
[supervisor]
kind = "anthropic"
[supervisor.anthropic]
transport = "simulated"   # today: real request building + budget enforcement, mocked answers
# Later, after funding:
# enabled = true
# transport = "live"      # requires `pip install anthropic` and ANTHROPIC_API_KEY in the orchestrator's env
model = "claude-fable-5-2"
effort = "high"
```

The adapter sends `claude-fable-5-2` with adaptive thinking (no `thinking` or sampling params, as the model requires).
It sets `output_config.effort`, a strict `output_config.format` JSON schema per operation, and `cache_control`
on the stable system and plan prefix. It enables server-side refusal fallbacks
(`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`), which you can turn off with
`use_refusal_fallbacks = false`. It treats `stop_reason: refusal` / `max_tokens` as errors.
`LiveAnthropicTransport` refuses to start unless `enabled = true`, `transport = "live"` **and** the key is set.

`ANTHROPIC_API_KEY` is never passed to workers: the env allowlist plus a hard deny-list prevent it.
If it reached Claude Code, Claude Code would switch from subscription billing to API billing.

### Budget controls (tested with simulated spend)

- `max_usd`, `max_tokens`, `max_supervisor_calls`: these cover billable supervisor calls (simulated calls count, so they can be tested).
- Pre-request estimation: chars/4 + 5%, output priced at `expected_output_tokens`, and the cacheable prefix priced as a cache write (worst case).
- The project is suspended (`suspended_budget`) **before** any request whose estimate would cross `suspend_fraction` of the limit. There is a warning event at `warn_fraction`.
- `max_worker_runs` is a hard iteration cap across implement and review runs.
- Worker CLI usage is logged as non-billable. The "notional" list-price figure Claude Code reports is kept for visibility only.
- **Durable spend reservations (V8)**: before any paid supervisor request, its conservative maximum cost is
  reserved atomically in SQLite and marked `dispatched` before it is sent. Success settles it to the actual
  usage. A timeout, connection error, crash or missing usage keeps the full amount as `uncertain` spend until
  `orch reconcile <id> --actual-usd X --evidence ...` closes it. Retries always need a new reservation. `orch reservations` lists them.
- **Supervisor calls are reserved for judgement** (`supervisor.routine_local_decisions`, default on). Routine
  corrections (failed tests, blocking review issues) are decided locally with deterministic corrective
  instructions, so Codex and Claude iterate without a supervisor call. The supervisor is consulted for the plan,
  for acceptance, for escalation and for the project verdict. The demo uses 5 simulated supervisor calls
  (about $0.20 simulated) against the planned $25 Fable budget, and every request is estimated at its full
  `max_tokens` ceiling before it is sent.
- Context compression (`context.py`) shrinks evidence to `context_token_budget`. Simulated prompt caching reports cache writes and then cache reads.
- Raise a limit in config, then `orch resume`.

### Security and reliability

- **Isolation**: one git worktree and branch per task under `.orch/worktrees`. Accepted work merges into `orch/integration`. Your base branch changes only through `orch promote`, which needs approval.
- **Directory restriction**: workers run with cwd set to their worktree under the CLI's own sandbox (acceptEdits / workspace-write / read-only).
- **Credentials**: child processes get an allowlisted environment. Names matching `*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*` and similar are always dropped.
- **Protected paths**: after every run, changes to `.git`, `.orch`, `orchestrator.toml`, CI workflows and hidden acceptance tests are reverted. The task is escalated to a human.
- **Control integrity**: the orchestrator's code and config file are SHA-256-hashed at startup and re-checked after every worker run. Any change halts the project (`security halt`).
- **Untrusted output**: worker and supervisor output is sanitised, size-capped and schema-validated. It is never executed. Diffs are framed as untrusted when shown to reviewers. Worker names in supervisor decisions are clamped, and reviewers are forced to differ from implementers.
- **Commands**: validation commands must match the allowlist (`{python} -m pytest …`). Anything else needs approval.
- **Approvals** (`[approvals.policy]`, values `auto` / `ask` / `deny`): `promote_to_base`, `delete_worktree` and `run_unlisted_command` default to **ask**. `protected_path_change` and `live_trading_code` default to **deny**. A pending approval pauses the project until `orch approve <id>`.
- **No live trading**: added diff lines are scanned for broker and order APIs (`submit_order`, alpaca, ib_insync, ccxt…). Matches are denied and escalated.
- **Provider limits**: usage-limit and auth errors put the project in `worker_unavailable`. The engine never retries around them or switches auth.
- **Execution isolation**: every validation command, the hidden acceptance tests, and Claude's own test runs
  execute in a disposable WSL sandbox: bubblewrap namespaces with no network, no host or personal files and a
  read-only system, inside a cgroup scope that enforces memory, process-count and time limits and is verified
  empty on teardown. Adversarial tests demonstrate each property (see [docs/SANDBOX_PLAN.md](docs/SANDBOX_PLAN.md)).
  If the sandbox can't enforce its limits, validation **fails closed** and names the blocker. The `host` backend
  exists for trusted workloads only, is approval-gated, and never yields trusted evidence.
- **Trusted acceptance**: hidden tests run in a separate harness sandbox and call the submission (an RPC server in
  its own sandbox) through a bounded JSON broker. The submission can't see the tests or touch the verdict. Its own
  test results are treated as untrusted evidence. By default (`sandbox.require_strong_isolation`), nothing is
  accepted without a trusted verdict.
- **Remaining limitations**: WSL user namespaces are not a VM boundary; there's no CPU quota (the wall-clock
  limit applies); Codex's own command sandbox is vendor-provided and allows WSL filesystem reads; hidden tests
  must use plain-data interfaces. See [docs/SANDBOX_PLAN.md](docs/SANDBOX_PLAN.md).
- **Deterministic gates**: the engine overrides any supervisor ACCEPT, or project completion, when criteria fail, a security violation exists, or the independent review is missing or has high/critical issues. Decisions are persisted and then applied idempotently. Merges use the exact validated commit. A repository lease (`.orch/run.lock`) allows one orchestrator process per repo.

## Demo scenario (`examples/scenario_pricestats.json`)

The sample library `pricestats` gets three tasks:

1. `t1-max-drawdown`: Codex implements it, Claude reviews.
2. `t2-volatility`: Claude implements it, Codex reviews. It runs **concurrently** with t1.
3. `t3-risk-report`: depends on t1 and t2. Codex implements, Claude reviews.

Each task has supervisor-held hidden acceptance tests (`examples/acceptance/`). The implementer never sees them. The orchestrator injects them only during validation and then removes them.

The offline demo's first t1 implementation is deliberately deficient: it returns a negative drawdown and doesn't validate inputs. The run shows the whole loop:
hidden tests fail → independent reviewer flags two high-severity issues → supervisor issues REVISE with
corrective instructions → attempt 2 passes → reviewer approves → merge → project acceptance on the
integration branch → supervisor marks the project complete.

## Operations

Activating Fable with a $25 budget and launching the first supervised project: see [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Independent audit

Codex audits the orchestrator read-only (`py examples/independent_audit.py codex`). Each round's findings, and what was done about each one, are in [docs/AUDIT.md](docs/AUDIT.md). The one finding that stays open is host-side validation, which needs an OS sandbox.

## Tests

`py -m pytest -q` runs the suite. Last full run on the development branch (`349ef1e`): 309 passed, 1 skipped (the skip occurs on Windows without symlink permission; junctions are tested instead). Orchestration-logic tests use fake workers on the gated host backend; the security suites (`test_sandbox_security`, `test_acceptance_integrity`, `test_global_registry`, `test_release_e2e`) run hostile code in the REAL WSL sandbox and check its effects from outside. There is no network and no paid API; the CLIs. They cover:

- the full correction loop
- real concurrency
- worker interchangeability
- pause/resume
- Ctrl-C mid-implementation → recovery
- a crash after implementation → resume without re-running the worker
- protected-path tampering
- reviewer edits being reverted
- the live-trading block
- control-file tampering halting the project
- merge and promote approvals
- the attempt limit with worker rotation
- a provider usage limit
- simulated Fable budget suspension → raise the limit → resume
- the iteration cap
- adapter argv and output parsing for both CLIs
- the mock supervisor rules
- the Fable request shape, caching, refusal and invalid output
- the live transport staying disabled by default
- audit regressions: decision recovery, atomic planning, task-id grammar, invariant gates, reviewer commits, lease, budget reservations, CLI state dir, WSL identity
- WSL path translation, worktree git env, env isolation, process-group kill, availability checks and machine-profile layering
