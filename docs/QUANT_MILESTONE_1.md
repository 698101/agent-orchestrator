# Quant-research milestone 1: market data and first validation pipeline

Approved by the owner on 2026-12-08: the architecture and the split into objectives 1a and 1b.

**Purpose.** This milestone builds the data and validation substrate on which later AI research and trading agents
operate. Their outputs (signals, research claims) are accepted only if they pass this pipeline. It is research
only: no broker connectivity, no orders, no live trading. The orchestrator denies live-trading code
(`live_trading_code = "deny"`).

**Launch conditions** (none met yet): independent Codex review approved; F2 canary verdict `PASS`; owner approval
of the orchestrator merge to `main`; valid attestations (24 h).

## Sandbox environment (verified 2026-12-08 inside the real orchestrator sandbox)

python 3.14.4, numpy 2.3.5, pandas 2.3.3, pyarrow 23.0.1 and scipy 1.16.3 load from `/usr` (apt). Pytest 9.2.0 comes
from the toolchain. The Parquet round-trip works. There is no network. User site-packages are disabled, so
`~/.local` pandas 3.x is invisible. Code must be **pandas 2.3 compatible**.

This required a one-line sandbox fix: a read-only mount of `/etc/alternatives`, because Debian's BLAS/LAPACK
symlinks point there. A test pins `/etc` to that directory only. The fix is part of the Codex review.

## Acceptance criteria (each maps to hidden tests the implementers cannot see)

| # | Requirement | 1a acceptance | 1b acceptance |
|---|---|---|---|
| A1 | Look-ahead bias and point-in-time availability | Every bar carries `available_at`. As-of accessors never return rows with `available_at` later than the as-of time, and a request for future data raises. A signal that peeks one bar ahead gains nothing. | Signals receive only an as-of view. A planted look-ahead signal is detected (its performance collapses under the point-in-time view). |
| A2 | Signal versus execution timestamps | `decision_time` (close of t) and `execution_time` (next bar's open or close, configurable) are separate, explicit columns. Trades never execute at or before the decision time. | Reports record both timestamps per rebalance. |
| A3 | Corporate actions; adjusted versus executable prices | Splits and dividends are explicit inputs. Signals may use adjusted prices; fills and position sizing use raw (executable) prices. Share counts adjust on splits and dividends are credited as cash. Total return matches the hand-computed value on a synthetic split-plus-dividend series. | Unchanged. |
| A4 | Missing or invalid data | The quality report flags gaps, NaN or non-positive prices, unexplained jumps, stale series and duplicate dates. Data is never silently repaired. The backtester refuses (raises) or explicitly excludes flagged assets according to a declared policy. | The validation run fails closed on unresolved critical flags. |
| A5 | Survivorship bias | The universe is defined per date (membership with start and end dates). Delisted assets stay in history and positions in them are closed at their last price. | Every report states `survivorship: "point-in-time universe"` or `"static universe: BIASED"`. |
| A6 | Realistic transaction costs | Commission (per share with minimum, or bps), half-spread and slippage in bps of traded notional, and an optional participation cap against volume. Doubling costs reduces net return by the expected amount. | Performance is reported both gross and net, with a cost sensitivity at 1×, 2× and 3×. |
| A7 | Determinism and reproducibility | The same seed and data give byte-identical outputs. No wall-clock time or unseeded randomness affects results. | Each report stores seed, data SHA-256, config hash, code version and package versions. Rerunning reproduces the same report hash. |
| A8 | Train / validation / out-of-sample separation | Not applicable. | Three-way split: parameters fitted on train, selected on validation, and the out-of-sample segment used **once**, with a lock file stopping it from being reused. Walk-forward windows never overlap and an embargo gap is enforced. The deflated Sharpe counts every configuration tried. |

Also in 1b: a shuffled-signal placebo (a random signal's percentile is near uniform; a signal planted in synthetic
data ranks in the top decile) and a bootstrap confidence interval for Sharpe.

## Bounded tasks (subscription efficiency)

Each task is small and self-contained, has its own hidden tests, and needs only its own module plus the interfaces
it consumes, so context is not reloaded repeatedly.

**1a** (about 5 tasks; caps: 10 supervisor calls, 60 worker runs, 3 project rounds, 5 attempts per task)
1. `qr/data/model.py`: bar and corporate-action schema, `available_at`, as-of accessor (A1, A3).
2. `qr/data/sources.py`: `PriceSource`, `CsvSource`, seeded `SyntheticSource`, cache (A7).
3. `qr/data/quality.py`: quality report and exclusion policy (A4), with per-date universe membership (A5).
4. `qr/backtest/engine.py`: decision/execution separation, raw-price fills, corporate actions, costs (A2, A3, A6).
5. `qr/metrics.py`: return and risk metrics.

**1b** (about 4 tasks): splits and embargo (A8); deflated Sharpe, placebo and bootstrap; baseline strategies
(buy-and-hold, 12-1 momentum, 200-day trend); `python -m qr.validate` with a reproducible report (A7).

Model and effort settings:
- Claude worker (planner, reviewer, implementer): `model = "sonnet"`, `effort = "medium"`, set in the
  quant-research config.
- Codex: subscription default model.
- Routine fixes are decided locally at no supervisor cost.
- When a provider limit is hit, the project pauses and resumes later, and never uses paid usage.

## Documented limitations (later milestones)

- **Data:** daily bars only, from owner-supplied CSV. No intraday, fundamentals, alternative data or licensed vendor
  feed. No automatic corporate-action sourcing. Calendar and holiday handling is basic.
- **Survivorship:** the pipeline can only be as good as the membership data supplied. A static universe is
  labelled as biased; it is not corrected.
- **Costs:** a parametric model only. No order-book or market-impact model, borrow costs, short-sale constraints
  or financing rates.
- **Statistics:** no regime analysis, capacity analysis, factor attribution, or multiple-testing control across
  separate projects.
- **Portfolio and risk:** no optimiser, risk model, position limits or drawdown controls (milestone 2+).
- **Execution:** no paper trading, no broker, no order management (a later milestone, behind explicit approvals).
- **AI agents:** no autonomous research agents yet. This milestone provides the validated data, backtest and
  evaluation interfaces they will use.

## Market data sourcing (owner)

Agents never download data or hold data-vendor keys. You place daily CSVs (OHLCV plus splits and dividends, and
optional universe membership) under `quant-research/data/raw/` (git-ignored), from a source whose terms you have
checked.

## Objective 1a (ready; launch only after the launch conditions)

```powershell
cd C:\Users\bossb\agent-orchestrator
py -m orchestrator run --repo C:\Users\bossb\quant-research --objective (Get-Content -Raw docs\objective_1a.txt)
py -m orchestrator status --repo C:\Users\bossb\quant-research
```
