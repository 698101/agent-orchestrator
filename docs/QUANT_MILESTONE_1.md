# Quant-research milestone 1: market data and first validation pipeline

This is the first objective for the hybrid orchestrator once activation is approved. It is research only: no
broker connectivity, no order placement and no live trading. The orchestrator denies live-trading code outright
(`live_trading_code = "deny"`, `security.scan_for_live_trading`).

## Prerequisite: scientific Python inside the test sandbox (owner, one-time, free)

Hidden acceptance tests run in the WSL sandbox. It mounts only `/usr`, sets `PYTHONNOUSERSITE=1` and has no
network. Today `python3` there has **no numpy, pandas, pyarrow or scipy**: your copies are in `~/.local`, which the
sandbox hides. Install the distro packages system-wide. This changes the environment only, not the orchestrator.

```powershell
wsl -d Ubuntu -u root -- apt-get install -y python3-numpy python3-pandas python3-pyarrow python3-scipy
```

The Ubuntu 26.04 candidates are numpy 2.3.5, pandas 2.3.3, pyarrow 23.0.1 and scipy 1.16.3. Code must stay
compatible with **pandas 2.3**, because the sandbox uses the apt versions. Your `~/.local` has pandas 3.0.6, and it
only shadows apt outside the sandbox.

Verify inside the real sandbox conditions:

```powershell
wsl -d Ubuntu -u boss1000 -- env -i PATH=/usr/bin PYTHONNOUSERSITE=1 HOME=/tmp python3 -c "import numpy, pandas, pyarrow, scipy; print(pandas.__version__)"
```

## Split into two objectives (usage conservation)

Each project is capped at 10 supervisor calls, 60 worker runs, 3 project rounds and 5 attempts per task. Two
smaller objectives fit comfortably inside those caps and give a human checkpoint (promote to `main`) between them.

### 1a. Market data layer and backtest core

- `qr/data/`
  - A `PriceSource` interface.
  - `CsvSource`, which imports user-supplied daily OHLCV files.
  - A deterministic `SyntheticSource` (seeded geometric Brownian motion, with splits and dividends) for tests.
  - A local cache, Parquet when `pyarrow` is available, otherwise CSV.
- Point-in-time discipline: each bar has `date` and `available_at`; accessors never return rows whose
  `available_at` is later than the as-of time.
- Data-quality report covering business-day gaps, non-positive or NaN prices, unexplained jumps above a threshold,
  stale (constant) series and duplicate dates. Problems are **reported, never silently repaired**.
- Adjusted and raw prices are kept separate; corporate-action adjustment comes from explicit split and dividend
  inputs.
- `qr/backtest/`: a vectorised daily engine.
  - Target weights are decided at the close of day t and executed at the next bar (t+1).
  - Costs: commission plus bps slippage applied to traded notional.
  - Accounting for cash, turnover and gross/net exposure.
- `qr/metrics.py`: CAGR, annualised volatility, Sharpe, Sortino, max drawdown with duration, turnover and hit rate.

Hidden acceptance tests for 1a, all offline and under 60 s:
- A signal that uses day t+1 data at day t cannot gain from it: the engine executes at t+1, and a point-in-time
  accessor that is asked for future rows raises an error.
- On a synthetic series, doubling costs lowers net return by the expected `turnover × cost` amount.
- Metrics equal hand-computed values on fixed return vectors.
- The data-quality report flags each injected defect exactly once and leaves clean data unchanged.
- The synthetic source is reproducible for the same seed.

### 1b. Validation pipeline and baseline strategies

- `qr/validate/`
  - Walk-forward splits (train strictly precedes test; test windows never overlap).
  - Deflated Sharpe ratio (Bailey and López de Prado), counting the number of configurations tried.
  - Shuffled-signal placebo distribution.
  - Bootstrap confidence interval for Sharpe.
- Baseline strategies, as baselines rather than alpha claims: buy-and-hold, 12-1 cross-sectional momentum on an ETF
  universe, and a 200-day moving-average trend filter.
- `python -m qr.validate --strategy <name> --data <csv dir> --out report.json` writes a reproducible report with
  metrics, walk-forward results, deflated Sharpe, placebo percentile, seed, data hashes and package versions.

Hidden acceptance tests for 1b:
- No split leaks test dates into training.
- On a known strategy count, the deflated Sharpe stays below the raw Sharpe.
- A random signal's placebo percentile is uniform-ish, and a signal planted in synthetic data ranks in the top
  decile.
- The same inputs produce the same report hash.

## Market data sourcing (owner decision, outside the agents)

The agents never download data and never receive data-vendor keys. You place daily CSV files under
`quant-research/data/raw/` (git-ignored), from a source whose terms you have checked. A licensed vendor adapter
can be added later behind `PriceSource`, as a separate, explicitly approved objective.

## Run commands (after final approval and the prerequisite)

```powershell
cd C:\Users\bossb\agent-orchestrator
py -m orchestrator run --repo C:\Users\bossb\quant-research --objective "<1a text>"
py -m orchestrator status --repo C:\Users\bossb\quant-research
```

1a objective text:

> Build a research-only Python package `qr` (Python 3.14, numpy/pandas 2.3 compatible, optional pyarrow): a market
> data layer with a PriceSource interface, a CsvSource for user-supplied daily OHLCV files, a seeded SyntheticSource
> with splits and dividends, a local cache, point-in-time access (no row with available_at after the as-of time),
> separate raw and adjusted prices, and a data-quality report that flags gaps, bad prices, jumps, stale series and
> duplicates without modifying data; plus a vectorised daily backtester (decide at close t, execute at t+1,
> commission and bps slippage, cash/turnover/exposure accounting) and a metrics module (CAGR, volatility, Sharpe,
> Sortino, max drawdown and duration, turnover, hit rate). No network access, data downloads, broker, order or
> live-trading code. All tests offline.

Start 1b only after 1a has been promoted to `main` with your approval.

## Usage conservation

- Routine fixes are decided locally (`routine_local_decisions = true`) and cost no supervisor call.
- On a provider limit the project pauses (`py -m orchestrator limits`); it never falls back to paid usage.
  Resume with `py -m orchestrator resume --repo C:\Users\bossb\quant-research`.
- The attestations expire 24 hours after you record them. Before each run, refresh them (step 2 of
  `docs/ACTIVATION_CHECKLIST.md`).
