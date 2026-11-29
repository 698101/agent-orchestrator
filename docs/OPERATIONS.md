# Operations: activating Fable and launching the first supervised project

Nothing in this repository makes a paid API call until **you** complete section 1. Every step below is explicit.

## 0. Pre-flight (no cost)

```powershell
cd C:\Users\bossb\agent-orchestrator
py -m pytest -q                       # expect: all passed (1 skipped: Windows symlink test)
py -m orchestrator check-workers      # codex OK (WSL Ubuntu / boss1000), claude OK (claude.ai login)
py -m orchestrator sandbox doctor     # "ok": true, "limits_enforceable": true, "toolchain_installed": true
py -m orchestrator reap               # "nothing to reap"
```

If `sandbox doctor` fails, run `py -m orchestrator sandbox setup` once and re-run it. Validation fails closed while
the doctor reports a problem.

## 1. Activate Fable with a $25 budget (paid; do this only when funded)

1. Install the official SDK into the Windows Python that runs the orchestrator:
   `py -m pip install --upgrade anthropic`
2. Create an API key in the Anthropic Console, then set a **workspace spend limit of $25** there as well. The
   orchestrator enforces $25 locally, and the Console limit is an independent backstop.
3. Put the key in the orchestrator's environment only, for the session that runs it. It's never forwarded to
   Codex or Claude Code: the environment allowlist and a hard deny-list strip it, and Claude Code keeps using your
   subscription.
   ```powershell
   $env:ANTHROPIC_API_KEY = "<your key>"
   ```
4. In the target project's `.orch\config.toml` (created by `orch init`, see section 2) set:
   ```toml
   [supervisor]
   kind = "anthropic"
   routine_local_decisions = true   # routine fixes cost no supervisor calls

   [supervisor.anthropic]
   enabled = true                   # the explicit switch; false = no live calls possible
   transport = "live"
   model = "claude-fable-5-2"
   effort = "high"
   max_tokens = 8000                # each call reserves its maximum cost up front: smaller = more calls fit
   request_timeout_s = 900
   use_refusal_fallbacks = false    # default; if enabled, list models explicitly (fallback_models) -- each
                                    # listed model's full run is reserved up front

   [budget]
   max_usd = 25.0                   # hard local limit (suspends at 95%: $23.75 committed)
   warn_fraction = 0.8
   max_supervisor_calls = 120
   ```
5. If this state folder was used before, re-trust the changed control file after reviewing it:
   `py -m orchestrator trust-controls --repo <project>`.
6. Optional but recommended: first run with `max_usd = 1.0` on a tiny objective to confirm the live request shape
   works with your SDK version, then raise it to `25.0`.

**What the budget guarantees:**
- Before each request, its maximum possible cost (every request byte as a token at the cache-write rate, the full
  `max_tokens`, plus one worst-case fallback run) is reserved atomically and persisted.
- A request whose outcome is unknown (timeout, connection loss, crash) stays counted at that maximum until you
  reconcile it:
  ```powershell
  py -m orchestrator reservations --repo <project>
  py -m orchestrator reconcile <id> --repo <project> --actual-usd 0.07 --evidence "Console usage, request msg_..."
  ```
- There are no automatic retries of possibly-billed requests.
- **Reservation sizes** (measured, `max_tokens = 8000`, Fable 5.2 prices):

  | Evidence size | With one explicit fallback model | Default (no fallbacks) |
  |---|---|---|
  | 2 KB | $0.80 | $0.40 |
  | 20 KB | $1.16 | $0.58 |
  | 60 KB | $1.96 | $0.98 |

  Fallbacks are off by default. If you enable them (`use_refusal_fallbacks = true` with an explicit
  `fallback_models` list), each listed model's full run is reserved too, roughly doubling the reservation.
  Open-ended `"default"` fallback routing is refused because its cost can't be bounded.
  Reservations are transient: each one is settled to the actual reported usage (typically a few cents) as soon as
  the response arrives. Only *uncertain* requests keep their full reservation until you reconcile them.

## 2. Launch the first supervised development project

```powershell
# a fresh git repository for the project (example path)
mkdir C:\Users\bossb\quant-research; cd C:\Users\bossb\quant-research
git init -b main; New-Item README.md -Value "# quant-research`n"; git add -A; git commit -m "initial"

cd C:\Users\bossb\agent-orchestrator
py -m orchestrator init --repo C:\Users\bossb\quant-research      # writes .orch\config.toml
# edit C:\Users\bossb\quant-research\.orch\config.toml as in section 1, step 4
py -m orchestrator run --repo C:\Users\bossb\quant-research --objective "<first, small, research-only objective>"
```

Then monitor and control it:

```powershell
py -m orchestrator status       --repo C:\Users\bossb\quant-research
py -m orchestrator budget       --repo C:\Users\bossb\quant-research   # settled ledger
py -m orchestrator reservations --repo C:\Users\bossb\quant-research   # in-flight / uncertain
py -m orchestrator pause        --repo C:\Users\bossb\quant-research   # stops at the next phase boundary
py -m orchestrator resume       --repo C:\Users\bossb\quant-research
py -m orchestrator approvals    --repo C:\Users\bossb\quant-research   # approve / deny pending operations
py -m orchestrator promote      --repo C:\Users\bossb\quant-research   # merge the assessed commit into main (asks)
```

**What to expect:**
- Fable plans the tasks and must give each task supervisor-held hidden tests (`hidden_files`) with plain-data
  interfaces. Without a trusted hidden-test verdict, `require_strong_isolation` escalates the task to you instead
  of accepting it.
- Codex and Claude implement, test (in the sandbox) and cross-review.
- Routine corrections happen without Fable.
- Fable is consulted for acceptance, escalation and the project verdict.
- Work lands on `orch/integration`, and only `promote` (with your approval) touches `main`.
- No live trading: code that places orders is denied and escalated.

## Deactivating

Set `enabled = false` (or `kind = "mock"`) and remove `ANTHROPIC_API_KEY` from the environment. The live transport
then refuses to start.
