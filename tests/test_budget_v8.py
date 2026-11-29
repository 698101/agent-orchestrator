"""V8: durable, conservative accounting of paid supervisor requests (simulated API responses only)."""

import asyncio
import os
import sys
import threading
import types

import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager
from orchestrator.config import AnthropicSupervisorConfig, BudgetConfig, SupervisorConfig
from orchestrator.models import SupervisorContext, TokenUsage
from orchestrator.state import StateStore
from orchestrator.supervisor import AnthropicSupervisor, MockSupervisor, SimulatedTransport
from orchestrator.supervisor.base import SupervisorUnavailable

from .conftest import run

CTX = SupervisorContext(available_workers=["codex", "claude"])


class ScriptedTransport(SimulatedTransport):
    """Simulated API. `fail` = None | 'timeout' | 'connection' | 'interrupt' | 'no_usage' | 'hang'."""

    def __init__(self, scenario, store=None, fail=None):
        super().__init__(MockSupervisor(SupervisorConfig(), scenario))
        self.fail, self.store, self.sent, self.states_at_send = fail, store, 0, []

    async def send(self, op, request, context):
        self.sent += 1
        if self.store is not None:  # what was durably recorded at the moment of transmission?
            self.states_at_send.append([r["status"] for r in self.store.reservations()])
        if self.fail == "timeout":
            raise asyncio.TimeoutError("read timed out")
        if self.fail == "connection":
            raise ConnectionResetError("connection reset by peer")
        if self.fail == "interrupt":
            raise KeyboardInterrupt
        if self.fail == "hang":
            await asyncio.sleep(3600)
        resp = await super().send(op, request, context)
        if self.fail == "no_usage":
            resp.pop("usage")
        return resp


def adapter(tmp_path, scenario, fail=None, **budget):
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    bm = BudgetManager(BudgetConfig(**budget), store, "p1")
    t = ScriptedTransport(scenario, store, fail)
    return AnthropicSupervisor(AnthropicSupervisorConfig(), bm, t), t, store, bm


def statuses(store):
    return [r["status"] for r in store.reservations("p1")]


# ------------------------------------------------ conservative maximum


def test_max_cost_bounds_actual_cost_including_cache_and_fallbacks(tmp_path, scenario):
    sup, t, store, bm = adapter(tmp_path, scenario)
    run(sup.plan("obj", CTX))
    r = store.reservations("p1")[0]
    led = store.ledger_rows("p1")[0]
    assert r["status"] == "settled" and led["cost_usd"] <= r["reserved_usd"]
    req = t.requests[0]
    assert "fallbacks" not in req  # off by default
    with_fb = bm.max_cost("claude-fable-5-2", {**req, "fallbacks": [{"model": "claude-fable-5-2"}]})
    no_fb = bm.max_cost("claude-fable-5-2", req)
    assert with_fb.usd > 1.9 * no_fb.usd  # a worst-case fallback run is reserved too
    p = bm.price("claude-fable-5-2")
    floor = (len(str(req)) / 4) * p.input / 1e6 + req["max_tokens"] * p.output / 1e6
    assert no_fb.usd >= floor  # >= a naive estimate; input priced at the cache-write rate
    assert no_fb.output_tokens == req["max_tokens"] == 16000


# ------------------------------------------------ persistence ordering


def test_reservation_is_durably_dispatched_before_transmission(tmp_path, scenario):
    sup, t, store, _ = adapter(tmp_path, scenario)
    run(sup.plan("obj", CTX))
    assert t.states_at_send == [["dispatched"]]  # committed to SQLite before the request left
    assert statuses(store) == ["settled"]


def test_crash_before_dispatch_is_released_on_recovery(tmp_path, scenario):
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    bm = BudgetManager(BudgetConfig(), store, "p1")
    rid = bm.reserve(bm.max_cost("claude-fable-5-2", {"max_tokens": 16000, "messages": []}))
    store.conn.execute("UPDATE api_reservations SET owner_pid=999999, owner_created=1 WHERE id=?", (rid,))  # crashed
    assert bm.committed_usd() > 0
    log = BudgetManager(BudgetConfig(), store, "p1").recover()
    assert store.reservation(rid)["status"] == "released" and "crash before dispatch" in log[0]
    assert bm.committed_usd() == 0  # provably never sent -> not spent


def test_crash_after_dispatch_becomes_uncertain_and_stays_spent(tmp_path, scenario):
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    bm = BudgetManager(BudgetConfig(), store, "p1")
    est = bm.max_cost("claude-fable-5-2", {"max_tokens": 16000, "messages": []})
    rid = bm.reserve(est)
    bm.mark_dispatched(rid)
    store.conn.execute("UPDATE api_reservations SET owner_pid=999999, owner_created=1 WHERE id=?", (rid,))
    BudgetManager(BudgetConfig(), store, "p1").recover()
    assert store.reservation(rid)["status"] == "uncertain"
    assert bm.committed_usd() == pytest.approx(est.usd) and bm.spent()["cost_usd"] == 0
    # a live owner's dispatched request is never touched by recovery
    rid2 = bm.reserve(est)
    bm.mark_dispatched(rid2)
    BudgetManager(BudgetConfig(), store, "p1").recover()
    assert store.reservation(rid2)["status"] == "dispatched"


@pytest.mark.parametrize("fail", ["timeout", "connection", "no_usage"])
def test_interrupted_or_failed_responses_keep_the_full_reservation(tmp_path, scenario, fail):
    sup, t, store, bm = adapter(tmp_path, scenario, fail)
    with pytest.raises(SupervisorUnavailable):
        run(sup.plan("obj", CTX))
    r = store.reservations("p1")[0]
    assert r["status"] == "uncertain" and t.sent == 1
    assert bm.committed_usd() == pytest.approx(r["reserved_usd"]) and bm.spent()["cost_usd"] == 0


def test_keyboard_interrupt_and_cancellation_after_dispatch_are_uncertain(tmp_path, scenario):
    sup, t, store, bm = adapter(tmp_path, scenario, "interrupt")
    with pytest.raises(KeyboardInterrupt):
        run(sup.plan("obj", CTX))
    assert statuses(store) == ["uncertain"]
    (tmp_path / "c").mkdir()
    sup3, t3, store3, bm3 = adapter(tmp_path / "c", scenario, "hang")

    async def cancel_midflight():
        task = asyncio.ensure_future(sup3.plan("obj", CTX))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(cancel_midflight())
    assert [r["status"] for r in store3.reservations("p1")] == ["uncertain"]


# ------------------------------------------------ retries need new budget


def test_retry_after_uncertain_request_requires_a_new_reservation(tmp_path, scenario):
    one = BudgetManager(BudgetConfig(), StateStore(tmp_path / "probe.db"), None).max_cost(
        "claude-fable-5-2", {"max_tokens": 16000, "messages": [], "pad": "x" * 20000})
    sup, t, store, bm = adapter(tmp_path, scenario, "timeout", max_usd=one.usd * 1.5, suspend_fraction=1.0)
    with pytest.raises(SupervisorUnavailable):
        run(sup.plan("obj", CTX))
    t.fail = None  # the API would answer now...
    with pytest.raises(BudgetExceeded):
        run(sup.plan("obj", CTX))  # ...but the retry cannot reserve: the uncertain charge is still counted
    assert t.sent == 1  # the retry was never transmitted
    assert statuses(store) == ["uncertain"]


# ------------------------------------------------ concurrency


def test_concurrent_requests_admit_only_what_fits(tmp_path, scenario):
    probe = BudgetManager(BudgetConfig(), StateStore(tmp_path / "probe.db"), None)
    sup, t, store, bm = adapter(tmp_path, scenario, "hang")
    req = sup.build_request("plan", {"objective": "obj", "available_workers": CTX.available_workers, "repo_files": []},
                            {"type": "object"})
    each = probe.max_cost("claude-fable-5-2", req).usd
    bm.cfg.max_usd, bm.cfg.suspend_fraction = each * 3.5, 1.0

    async def many():
        tasks = [asyncio.ensure_future(sup.plan("obj", CTX)) for _ in range(10)]
        await asyncio.sleep(0.5)
        for x in tasks:
            x.cancel()
        return await asyncio.gather(*tasks, return_exceptions=True)
    results = run(many())
    refused = [r for r in results if isinstance(r, BudgetExceeded)]
    assert len(refused) == 7 and t.sent == 3
    assert statuses(store).count("uncertain") == 3  # the three in flight were cancelled after dispatch


def test_reservations_are_atomic_across_processes(tmp_path):
    """Two independent connections (as two orchestrator processes would have) race to reserve."""
    path = tmp_path / "s.db"
    StateStore(path).create_project("x", "p1")
    probe = BudgetManager(BudgetConfig(), StateStore(path), "p1")
    est = probe.max_cost("claude-fable-5-2", {"max_tokens": 16000, "messages": []})
    cfg = BudgetConfig(max_usd=est.usd * 5.5, suspend_fraction=1.0)
    admitted, refused = [], []

    def worker():
        bm = BudgetManager(cfg, StateStore(path), "p1")
        for _ in range(5):
            try:
                admitted.append(bm.reserve(est))
            except BudgetExceeded:
                refused.append(1)
    ts = [threading.Thread(target=worker) for _ in range(4)]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert len(admitted) == 5 and len(refused) == 15
    assert probe.committed_usd() <= cfg.max_usd + 1e-9


# ------------------------------------------------ reconciliation


def test_reconciliation_requires_evidence_and_records_actual(tmp_path, scenario):
    sup, t, store, bm = adapter(tmp_path, scenario, "timeout")
    with pytest.raises(SupervisorUnavailable):
        run(sup.plan("obj", CTX))
    rid = store.reservations("p1")[0]["id"]
    with pytest.raises(ValueError):
        bm.reconcile(rid, 0.05, evidence="", approver="me")
    bm.reconcile(rid, 0.05, evidence="console usage: msg_x 1200 in / 300 out", approver="me")
    r = store.reservation(rid)
    assert r["status"] == "reconciled" and r["actual_usd"] == 0.05
    assert bm.committed_usd() == pytest.approx(0.05) and bm.spent()["cost_usd"] == pytest.approx(0.05)
    with pytest.raises(ValueError):
        bm.reconcile(rid, 0.0, evidence="again", approver="me")  # only uncertain charges can be reconciled
    # settled / released reservations can never be "reconciled" away
    t.fail = None
    run(sup.plan("obj", CTX))
    settled = [x for x in store.reservations("p1") if x["status"] == "settled"][0]["id"]
    with pytest.raises(ValueError):
        bm.reconcile(settled, 0.0, evidence="x", approver="me")


def test_cli_reconcile(repo, cfg, scenario, capsys):
    from orchestrator import cli
    from orchestrator.engine import Orchestrator
    from orchestrator.demo import scripted_worker
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = o.store.create_project("x")
    bm = BudgetManager(cfg.budget, o.store, pid)
    rid = bm.reserve(bm.max_cost("claude-fable-5-2", {"max_tokens": 16000, "messages": []}))
    bm.mark_dispatched(rid)
    bm.mark_uncertain(rid, "timeout")
    o.store.close()
    cli.main(["reservations", "--repo", str(repo)])
    assert "1 uncertain reservation" in capsys.readouterr().out
    cli.main(["reconcile", rid[:10], "--repo", str(repo), "--actual-usd", "0.02", "--evidence",
              "Anthropic console usage export row 17", "--approver", "tester", "--yes"])
    assert StateStore(repo / ".orch" / "state.db").reservation(rid)["status"] == "reconciled"


# ------------------------------------------------ exhaustion end to end


def test_uncertain_spend_exhausts_budget_and_suspends_project(repo, cfg, scenario):
    from orchestrator.engine import Orchestrator
    from orchestrator.demo import scripted_worker
    cfg.supervisor.kind = "anthropic"
    cfg.supervisor.anthropic.transport = "simulated"
    o = Orchestrator(repo, cfg, {"codex": scripted_worker("codex"), "claude": scripted_worker("claude")},
                     scenario=scenario, echo=None)
    pid = o.store.create_project("x")
    # simulate a $25 budget already mostly consumed by an uncertain (possibly billed) request
    cfg.budget.max_usd = 25.0
    cfg.budget.max_supervisor_calls = 10_000  # this test exercises the dollar limit, not call or token limits
    cfg.budget.max_tokens = 10**9
    bm = BudgetManager(cfg.budget, o.store, pid)
    big = bm.max_cost("claude-fable-5-2", {"max_tokens": 16000, "messages": [], "pad": "x" * 400_000})
    rid = bm.reserve(big)
    bm.mark_dispatched(rid)
    bm.mark_uncertain(rid, "timeout")
    filler = bm.max_cost("claude-fable-5-2", {"max_tokens": 100, "messages": []})  # ~$0.04 steps
    while bm.committed_usd() + filler.usd * 2 < 25.0 * 0.95:  # leaves < $0.08: no supervisor call fits
        r = bm.reserve(filler)
        bm.mark_dispatched(r)
        bm.mark_uncertain(r, "timeout")
    run(o.run(pid))
    row = o.store.get_project(pid)
    assert row["status"] == "suspended_budget", row["status_reason"]
    assert bm.committed_usd() <= 25.0
    # a human reconciles the uncertain charges with real (smaller) amounts -> the project can continue
    for r in o.store.reservations(pid, ("uncertain",)):
        bm.reconcile(r["id"], 0.01, evidence="billing export", approver="tester")
    run(o.resume(pid))
    assert o.store.get_project(pid)["status"] == "completed"
    assert bm.committed_usd() < 25.0


# ------------------------------------------------ live transport never retries silently


def test_live_transport_disables_sdk_retries(monkeypatch):
    seen = {}
    fake = types.ModuleType("anthropic")

    class AsyncAnthropic:
        def __init__(self, **kw):
            seen.update(kw)
    fake.AsyncAnthropic = AsyncAnthropic
    monkeypatch.setitem(sys.modules, "anthropic", fake)  # no network: a stand-in module
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    from orchestrator.supervisor.anthropic_adapter import LiveAnthropicTransport
    LiveAnthropicTransport(AnthropicSupervisorConfig(enabled=True, transport="live"))
    assert seen["max_retries"] == 0 and seen["timeout"] > 0
