"""Budget management: pricing, pre-request estimation, ledger, limits, suspension.

Billable spend (supervisor API calls, real or simulated) counts against the
limits. Worker runs on subscription CLIs are recorded as *non-billable*
(their notional list-price figure is kept for visibility only) but still count
toward the hard iteration cap.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import BudgetConfig, ModelPrice
from .models import TokenUsage
from .state import StateStore


class BudgetExceeded(Exception):
    """Raised before a request that would push spend past the suspend threshold."""


class IterationLimitReached(Exception):
    pass


def estimate_tokens(text: str) -> int:
    """Cheap, provider-agnostic estimate (~4 chars/token, rounded up, +5% margin)."""
    return int(len(text) / 4 * 1.05) + 1


@dataclass
class CostEstimate:
    model: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    usd: float


class BudgetManager:
    def __init__(self, cfg: BudgetConfig, store: StateStore, project_id: str | None):
        self.cfg = cfg
        self.store = store
        self.project_id = project_id
        self._warned = False
        # In-flight reservations so concurrent tasks cannot all pass the same check.
        self.reserved_usd = 0.0
        self.reserved_tokens = 0
        self.inflight_runs = 0
        self.reserved_calls = 0

    # ------------------------------------------------------------- pricing

    def price(self, model: str) -> ModelPrice:
        if model in self.cfg.prices:
            return self.cfg.prices[model]
        # Unknown model: assume the most expensive configured price (fail safe).
        return max(self.cfg.prices.values(), key=lambda p: p.output)

    def cost(self, model: str, usage: TokenUsage) -> float:
        p = self.price(model)
        return (
            usage.input_tokens * p.input
            + usage.output_tokens * p.output
            + usage.cache_write_tokens * p.cache_write
            + usage.cache_read_tokens * p.cache_read
        ) / 1_000_000

    def estimate(self, model: str, prompt_text: str, cached_prefix_chars: int = 0, max_output_tokens: int | None = None) -> CostEstimate:
        total_in = estimate_tokens(prompt_text)
        cached = min(total_in, estimate_tokens("x" * cached_prefix_chars)) if cached_prefix_chars else 0
        # Reserve against the request's real output ceiling (max_tokens), not a typical value.
        out = max_output_tokens or self.cfg.expected_output_tokens
        # Conservative: price the cacheable prefix as a cache *write* (worst case).
        usd = self.cost(model, TokenUsage(input_tokens=total_in - cached, cache_write_tokens=cached, output_tokens=out))
        return CostEstimate(model, total_in, cached, out, usd)

    # ------------------------------------------------------------- state

    def spent(self) -> dict[str, float]:
        return self.store.ledger_totals(self.project_id, billable=True)

    def remaining_usd(self) -> float:
        return self.cfg.max_usd - self.spent()["cost_usd"]

    def check_before(self, est: CostEstimate, source: str = "supervisor") -> None:
        s = self.spent()
        calls = (self.store.count_ledger(self.project_id, source) if self.project_id else 0) + self.reserved_calls
        if calls >= self.cfg.max_supervisor_calls:
            raise BudgetExceeded(f"supervisor call limit reached ({calls}/{self.cfg.max_supervisor_calls})")
        projected_usd = s["cost_usd"] + self.reserved_usd + est.usd
        projected_tok = s["tokens"] + self.reserved_tokens + est.input_tokens + est.output_tokens
        if projected_usd > self.cfg.max_usd * self.cfg.suspend_fraction:
            raise BudgetExceeded(
                f"projected spend ${projected_usd:.4f} would exceed {self.cfg.suspend_fraction:.0%} of "
                f"${self.cfg.max_usd:.2f} limit (spent ${s['cost_usd']:.4f}, next ~${est.usd:.4f})"
            )
        if projected_tok > self.cfg.max_tokens * self.cfg.suspend_fraction:
            raise BudgetExceeded(f"projected tokens {projected_tok} exceed token limit {self.cfg.max_tokens}")
        if not self._warned and projected_usd > self.cfg.max_usd * self.cfg.warn_fraction:
            self._warned = True
            self.store.log_event(
                self.project_id, "budget_warning",
                f"spend approaching limit: ${projected_usd:.4f} of ${self.cfg.max_usd:.2f}",
            )
        self.reserved_usd += est.usd
        self.reserved_tokens += est.input_tokens + est.output_tokens
        self.reserved_calls += 1

    def release(self, est: CostEstimate) -> None:
        """Drop a reservation once the request finished (its actual usage is in the ledger)."""
        self.reserved_usd = max(0.0, self.reserved_usd - est.usd)
        self.reserved_tokens = max(0, self.reserved_tokens - est.input_tokens - est.output_tokens)
        self.reserved_calls = max(0, self.reserved_calls - 1)

    def record(self, source: str, model: str, usage: TokenUsage, *, billable: bool, simulated: bool,
               cost_usd: float | None = None, note: str = "") -> float:
        cost = self.cost(model, usage) if cost_usd is None else cost_usd
        self.store.add_ledger(
            self.project_id, source=source, model=model,
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
            cost_usd=cost if billable else 0.0, billable=int(billable), simulated=int(simulated),
            note=note if billable else (f"notional ${cost:.4f} (subscription, not billed) " + note).strip(),
        )
        return cost

    def check_worker_run(self) -> None:
        if self.project_id is None:
            return
        runs = self.store.count_ledger(self.project_id, "worker:") + self.inflight_runs
        if runs >= self.cfg.max_worker_runs:
            raise IterationLimitReached(f"worker run limit reached ({runs}/{self.cfg.max_worker_runs})")
        self.inflight_runs += 1

    def release_worker_run(self) -> None:
        self.inflight_runs = max(0, self.inflight_runs - 1)

    def summary(self) -> dict[str, float | int]:
        b = self.spent()
        nb = self.store.ledger_totals(self.project_id, billable=False)
        return {
            "billable_usd": round(b["cost_usd"], 6),
            "billable_calls": int(b["calls"]),
            "billable_tokens": int(b["tokens"]),
            "limit_usd": self.cfg.max_usd,
            "worker_runs": int(nb["calls"]),
            "worker_tokens": int(nb["tokens"]),
        }
