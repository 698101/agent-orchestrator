import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager, IterationLimitReached, estimate_tokens
from orchestrator.config import BudgetConfig
from orchestrator.models import TokenUsage
from orchestrator.state import StateStore


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "s.db")
    s.create_project("x", "p1")
    return s


def test_cost_uses_price_table(store):
    b = BudgetManager(BudgetConfig(), store, "p1")
    u = TokenUsage(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=1_000_000, cache_write_tokens=0)
    # fable 5.2: $8 in, $40 out, $0.20 cache read
    assert b.cost("claude-fable-5-2", u) == pytest.approx(8 + 4 + 0.2)
    # unknown model falls back to the most expensive price
    assert b.cost("mystery", u) == pytest.approx(b.cost("claude-fable-5-2", u))


def test_estimate_is_conservative(store):
    b = BudgetManager(BudgetConfig(expected_output_tokens=1000), store, "p1")
    est = b.estimate("claude-fable-5-2", "x" * 4000, cached_prefix_chars=2000)
    assert est.input_tokens >= 1000 and est.cached_tokens > 0
    assert est.usd > 0


def test_suspends_before_crossing_limit_and_warns(store):
    cfg = BudgetConfig(max_usd=1.0, warn_fraction=0.5, suspend_fraction=0.9, expected_output_tokens=1000)
    b = BudgetManager(cfg, store, "p1")
    est = b.estimate("claude-fable-5-2", "hello")
    b.check_before(est)
    b.record("supervisor:plan", "claude-fable-5-2", TokenUsage(output_tokens=15_000), billable=True, simulated=True)  # $0.60
    b.check_before(est)  # 0.60 + 0.04 -> warning only
    assert store.events("p1", ["budget_warning"])
    b.record("supervisor:x", "claude-fable-5-2", TokenUsage(output_tokens=7_000), billable=True, simulated=True)  # $0.88
    with pytest.raises(BudgetExceeded):
        b.check_before(est)  # 0.88 + 0.04 (1000 output tokens) > 0.90
    assert b.summary()["billable_usd"] == pytest.approx(0.88)


def test_non_billable_worker_usage_does_not_consume_budget(store):
    b = BudgetManager(BudgetConfig(max_usd=0.01, max_worker_runs=2), store, "p1")
    b.record("worker:claude:implement", "claude", TokenUsage(input_tokens=10**7), billable=False, simulated=False, cost_usd=40.0)
    assert b.spent()["cost_usd"] == 0
    b.check_worker_run()
    b.record("worker:codex:review", "codex", TokenUsage(), billable=False, simulated=False)
    with pytest.raises(IterationLimitReached):
        b.check_worker_run()


def test_supervisor_call_limit(store):
    b = BudgetManager(BudgetConfig(max_supervisor_calls=1), store, "p1")
    b.record("supervisor:plan", "claude-fable-5-2", TokenUsage(), billable=True, simulated=True)
    with pytest.raises(BudgetExceeded):
        b.check_before(b.estimate("claude-fable-5-2", "x"))


def test_estimate_tokens():
    assert estimate_tokens("") == 1
    assert 250 <= estimate_tokens("a" * 1000) <= 270
