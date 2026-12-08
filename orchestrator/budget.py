"""Budget management: pricing, pre-request estimation, ledger, limits, suspension.

Paid supervisor requests follow a durable reservation protocol (audit V8):

    reserve  -> the conservative MAXIMUM possible cost is admitted atomically against
                settled spend + all outstanding reservations, and persisted (status `reserved`)
    dispatch -> status `dispatched` is committed BEFORE the request is sent
    settle   -> actual usage replaces the reservation in one transaction (`settled`)
    failure after dispatch (timeout, connection error, cancellation, crash, missing usage)
             -> `uncertain`: the full reservation stays counted as spent
    recover  -> on restart, `reserved` (provably never sent) is released; `dispatched` rows whose owner
                process is gone become `uncertain`
    reconcile-> an `uncertain` reservation is closed only with verified billing data or explicit human
                approval (`orch budget reconcile`), recording the actual amount
A retry is a new request with its own reservation: uncertain expenditure is never released automatically.

Billable spend (supervisor API calls, real or simulated) counts against the
limits. Worker runs on subscription CLIs are recorded as *non-billable*
(their notional list-price figure is kept for visibility only) but still count
toward the hard iteration cap.
"""

from __future__ import annotations

import json
import os
import uuid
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
        self.inflight_runs = 0
        self._legacy: list[tuple[str, float]] = []  # (reservation id, usd) for check_before/release callers
        from .registry import process_created
        self._owner = (os.getpid(), process_created(os.getpid()))

    # ------------------------------------------------------------- pricing

    def worst_price(self) -> ModelPrice:
        """Componentwise maximum over every configured model (each rate independently at its worst)."""
        ps = list(self.cfg.prices.values())
        return ModelPrice(input=max(p.input for p in ps), output=max(p.output for p in ps),
                          cache_write=max(p.cache_write for p in ps), cache_read=max(p.cache_read for p in ps))

    def price(self, model: str) -> ModelPrice:
        if model in self.cfg.prices:
            return self.cfg.prices[model]
        return self.worst_price()  # unknown model: every rate at its configured worst (fail safe)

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

    def max_cost(self, model: str, request: dict, *, fallback_runs: int | None = None) -> CostEstimate:
        """Conservative upper bound on what one request can cost:
        * input tokens <= UTF-8 bytes of the whole serialised request (+ fixed scaffolding margin), all priced at
          the higher of the input and cache-WRITE rates (prompt caching can only make it cheaper);
        * output (including thinking) at the request's full max_tokens;
        * with refusal fallbacks, every possible extra run priced at the MOST expensive configured model."""
        body = json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
        in_tok = len(body) + 4096
        out_tok = int(request.get("max_tokens") or self.cfg.expected_output_tokens)
        def run_cost(pr: ModelPrice) -> float:
            return (in_tok * max(pr.input, pr.cache_write, pr.cache_read) + out_tok * pr.output) / 1_000_000

        one = run_cost(self.price(model))
        fb = request.get("fallbacks")
        if fb is None or fb == []:
            fb_models: list[str] = []
        elif isinstance(fb, list):
            fb_models = [str(x.get("model")) if isinstance(x, dict) else "?" for x in fb]
        else:
            # open-ended routing (e.g. "default"): the chain is not bounded by us -> refuse to price it
            raise BudgetExceeded(f"unbounded fallback routing {fb!r} cannot be reserved; list fallback models explicitly")
        if fallback_runs is not None:
            fb_models = (fb_models + ["?"] * fallback_runs)[:fallback_runs]
        # each fallback may be billed in full, at its own rates (unknown models: componentwise worst)
        extra = sum(run_cost(self.price(m)) for m in fb_models)
        runs = 1 + len(fb_models)
        return CostEstimate(model, in_tok * runs, 0, out_tok * runs, one + extra)

    # ------------------------------------------------------------- durable reservations (V8)

    def reserve(self, est: CostEstimate, source: str = "supervisor") -> str:
        """Atomically admit and persist a reservation for `est.usd`; raises BudgetExceeded."""
        rid = uuid.uuid4().hex
        res = self.store.reserve_api(
            self.project_id, rid=rid, source=source, model=est.model, usd=est.usd,
            tokens=est.input_tokens + est.output_tokens, owner_pid=self._owner[0], owner_created=self._owner[1],
            limit_usd=self.cfg.max_usd * self.cfg.suspend_fraction,
            limit_tokens=int(self.cfg.max_tokens * self.cfg.suspend_fraction),
            max_calls=self.cfg.max_supervisor_calls, call_prefix="supervisor")
        if not res["ok"]:
            raise BudgetExceeded(res["reason"])
        if not self._warned and res["committed_usd"] > self.cfg.max_usd * self.cfg.warn_fraction:
            self._warned = True
            self.store.log_event(self.project_id, "budget_warning",
                                 f"committed spend ${res['committed_usd']:.4f} (incl. outstanding reservations) "
                                 f"approaching limit ${self.cfg.max_usd:.2f}")
        return rid

    def mark_dispatched(self, rid: str) -> None:
        """Commit the 'sent' marker BEFORE transmitting: anything not marked was provably never sent."""
        if not self.store.set_reservation(rid, "dispatched", expect=("reserved",)):
            raise BudgetExceeded(f"reservation {rid} is not in state 'reserved'; refusing to dispatch")

    def mark_uncertain(self, rid: str, reason: str) -> None:
        self.store.set_reservation(rid, "uncertain", expect=("dispatched",), note=reason[:500])
        self.store.log_event(self.project_id, "budget_uncertain",
                             f"request {rid[:12]} outcome unknown ({reason[:120]}); full reservation kept as spent")

    def settle(self, rid: str, source: str, model: str, usage: TokenUsage, *, simulated: bool,
               response_id: str | None = None, note: str = "") -> float:
        cost = self.cost(model, usage)
        row = self.store.reservation(rid)
        if row is not None and cost > row["reserved_usd"] + 1e-9:
            self.store.log_event(self.project_id, "budget_overrun",
                                 f"request {rid[:12]} cost ${cost:.4f} exceeded its reservation ${row['reserved_usd']:.4f}")
        ok = self.store.settle_reservation(rid, {
            "source": source, "model": model, "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_tokens, "cache_write_tokens": usage.cache_write_tokens,
            "cost_usd": cost, "billable": 1, "simulated": int(simulated),
            "note": (note + f" reservation={rid[:12]}").strip()}, cost, response_id)
        if not ok:
            raise BudgetExceeded(f"reservation {rid} could not be settled (unexpected state)")
        return cost

    def release_unsent(self, rid: str) -> bool:
        """Release a reservation that was never dispatched (only state 'reserved' can be released)."""
        return self.store.set_reservation(rid, "released", expect=("reserved",), note="never dispatched")

    def recover(self) -> list[str]:
        """Restart reconciliation of reservations left by a crashed orchestrator process."""
        from .registry import alive
        log = []
        for r in self.store.reservations(self.project_id, ("reserved", "dispatched")):
            if alive(r["owner_pid"], r["owner_created"]):
                continue  # owned by a live process
            if r["status"] == "reserved":
                self.store.set_reservation(r["id"], "released", expect=("reserved",),
                                           note="owner crashed before dispatch; provably never sent")
                log.append(f"released reservation {r['id'][:12]} (crash before dispatch)")
            else:
                self.store.set_reservation(r["id"], "uncertain", expect=("dispatched",),
                                           note="owner crashed after dispatch; outcome unknown")
                log.append(f"reservation {r['id'][:12]} ${r['reserved_usd']:.4f} UNCERTAIN (crash after dispatch); "
                           f"kept as spent until reconciled")
        return log

    def reconcile(self, rid: str, actual_usd: float, *, evidence: str, approver: str) -> None:
        """Close an UNCERTAIN reservation with verified billing data or explicit human approval."""
        if actual_usd < 0:
            raise ValueError("actual_usd must be >= 0")
        if not evidence.strip() or not approver.strip():
            raise ValueError("reconciliation requires evidence and an approver")
        row = self.store.reservation(rid)
        if row is None or row["status"] != "uncertain":
            raise ValueError(f"reservation {rid} is not uncertain")
        with self.store.transaction():
            if not self.store.set_reservation(rid, "reconciled", expect=("uncertain",), actual_usd=actual_usd,
                                              note=f"reconciled by {approver}: {evidence}"[:500]):
                raise ValueError("concurrent reconciliation")
            self.store.add_ledger(self.project_id, source=f"{row['source']}:reconciled", model=row["model"],
                                  cost_usd=actual_usd, billable=1, simulated=0,
                                  note=f"reconciled reservation {rid[:12]} by {approver}: {evidence}"[:500])
        self.store.log_event(self.project_id, "budget_reconciled",
                             f"reservation {rid[:12]} reconciled at ${actual_usd:.4f} by {approver}")

    # ------------------------------------------------------------- state

    def spent(self) -> dict[str, float]:
        return self.store.ledger_totals(self.project_id, billable=True)

    def remaining_usd(self) -> float:
        return self.cfg.max_usd - self.spent()["cost_usd"]

    def committed_usd(self) -> float:
        """Settled spend plus every outstanding (reserved / dispatched / uncertain) reservation."""
        return self.spent()["cost_usd"] + self.store.outstanding_usd(self.project_id)

    def check_before(self, est: CostEstimate, source: str = "supervisor") -> None:
        """Compatibility wrapper: durable reservation for callers that pair it with `release(est)`."""
        self._legacy.append((self.reserve(est, source), est.usd))

    def release(self, est: CostEstimate) -> None:
        """Compatibility wrapper: release the most recent unsent reservation of this size."""
        for i in range(len(self._legacy) - 1, -1, -1):
            rid, usd = self._legacy[i]
            if abs(usd - est.usd) < 1e-12:
                self._legacy.pop(i)
                self.release_unsent(rid)
                return

    def record(self, source: str, model: str, usage: TokenUsage, *, billable: bool, simulated: bool,
               cost_usd: float | None = None, note: str = "") -> float:
        cost = self.cost(model, usage) if cost_usd is None else cost_usd
        self.store.add_ledger(
            self.project_id, source=source, model=model,
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
            cost_usd=cost if billable else 0.0, billable=int(billable), simulated=int(simulated),
            note=note if billable else (f"notional ${cost:.4f} (subscription; provider billing unverified) " + note).strip(),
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
        outstanding = self.store.reservations(self.project_id, ("reserved", "dispatched", "uncertain"))
        return {
            "billable_usd": round(b["cost_usd"], 6),
            "uncertain_usd": round(sum(r["reserved_usd"] for r in outstanding if r["status"] == "uncertain"), 6),
            "outstanding_reservations": len(outstanding),
            "billable_calls": int(b["calls"]),
            "billable_tokens": int(b["tokens"]),
            "limit_usd": self.cfg.max_usd,
            "worker_runs": int(nb["calls"]),
            "worker_tokens": int(nb["tokens"]),
        }
