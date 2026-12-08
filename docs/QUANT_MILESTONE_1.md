# Quant-research milestone 1: market data and first validation pipeline

First objective for the hybrid orchestrator once activation is approved. It is research only: no broker
connectivity, no order placement and no live trading. The orchestrator denies live-trading code outright
(`live_trading_code = "deny"`).

## Scope

1. **Market data layer** (`qr/data/`)
   - Provider interface plus one free, keyless source: daily OHLCV for US equities and ETFs, cached locally as
     Parquet. Adjusted and raw prices are kept apart.
   - Deterministic offline fixtures, so every test runs without network access.
   - Data-quality checks: missing days against the exchange calendar, non-positive prices, split and dividend
     jumps, stale series. The checks report problems; they never silently repair data.
   - Point-in-time discipline: every bar carries the time it became known, which prevents look-ahead.
2. **Research and validation pipeline** (`qr/research/`)
   - Signal interface that returns target weights per date, using only data available at that date.
   - Vectorised daily backtester with next-bar execution, transaction costs (commission plus bps slippage),
     turnover accounting and cash.
   - Metrics: CAGR, annualised volatility, Sharpe, Sortino, max drawdown, turnover, hit rate.
   - Validation: walk-forward train/test splits, a deflated Sharpe ratio (multiple-testing aware) and a
     shuffled-signal placebo test.
   - First strategies, as baselines rather than alpha claims: buy-and-hold benchmark, 12-1 cross-sectional
     momentum on a small ETF universe, and a moving-average trend filter.
3. **Reproducibility**
   - A CLI entry `py -m qr.validate --strategy momentum --config ...` that writes a JSON report.
   - Pinned dependencies (pandas, numpy, pyarrow, pytest).
   - Seeds and data hashes are recorded in every report.

## Hidden acceptance tests (written by the planner, unseen by implementers)

- No look-ahead: a signal that peeks one bar ahead must be detected or produce a test failure.
- Costs: doubling costs reduces returns by the expected turnover × cost amount on a synthetic series.
- Metrics match hand-computed values on fixed synthetic returns.
- Walk-forward splits never overlap test windows, and train always precedes test.
- The placebo test leaves a random signal's Sharpe distribution centred near zero.
- All tests run offline in under 60 s.

## Run command (after final approval)

```powershell
cd C:\Users\bossb\agent-orchestrator
py -m orchestrator run --repo C:\Users\bossb\quant-research --objective "<objective text below>"
```

Objective text:

> Build a research-only Python package `qr` in this repository: (1) a market-data layer with a provider interface,
> a free keyless daily OHLCV source cached as Parquet, offline fixtures and data-quality checks with point-in-time
> timestamps; (2) a vectorised daily backtester with next-bar execution, commission and slippage costs, and standard
> metrics; (3) a validation pipeline with walk-forward splits, a deflated Sharpe ratio and a shuffled-signal placebo;
> (4) baseline strategies: buy-and-hold, 12-1 momentum on an ETF universe and a moving-average trend filter;
> (5) `python -m qr.validate` producing a reproducible JSON report. No broker, order or live-trading code. All tests
> offline.

## Usage conservation

- Caps from config: `max_supervisor_calls = 10`, `max_worker_runs = 60`, `max_project_rounds = 3`,
  `max_task_attempts = 5`.
- Routine fixes are decided locally (`routine_local_decisions = true`) and cost no supervisor call.
- On a provider limit the project pauses (`py -m orchestrator limits`). It never falls back to paid usage.
