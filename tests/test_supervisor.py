import pytest

from orchestrator.budget import BudgetExceeded, BudgetManager
from orchestrator.config import AnthropicSupervisorConfig, BudgetConfig, SupervisorConfig
from orchestrator.models import (
    CriterionResult,
    DecisionAction,
    ReviewIssue,
    ReviewReport,
    SecurityFinding,
    SupervisorContext,
    TaskDecision,
    TaskEvidence,
)
from orchestrator.state import StateStore
from orchestrator.supervisor import AnthropicSupervisor, MockSupervisor, SimulatedTransport, build_supervisor
from orchestrator.supervisor.anthropic_adapter import LiveAnthropicTransport, strict_schema
from orchestrator.supervisor.base import SupervisorDisabled, SupervisorError

from .conftest import run

AVAIL = ["codex", "claude"]


def _ev(scenario, attempt=1, criteria_ok=True, review=None, security=()):
    task = scenario.tasks[0]
    return TaskEvidence(
        task=task, attempt=attempt, implementer="codex", reviewer="claude", implementer_ok=True,
        criteria=[CriterionResult(criterion_id="tests-pass", passed=criteria_ok, detail="1 failed" if not criteria_ok else "ok")],
        review=review or ReviewReport(approved=True, summary="fine"),
        security=list(security), available_workers=AVAIL,
    )


def test_mock_plan_assigns_distinct_reviewer(scenario):
    sup = MockSupervisor(SupervisorConfig(), scenario)
    plan = run(sup.plan("obj", SupervisorContext(available_workers=["claude"])))
    assert all(t.assignee == "claude" and t.reviewer is None for t in plan.tasks)
    plan = run(sup.plan("obj", SupervisorContext(available_workers=AVAIL)))
    assert all(t.assignee != t.reviewer for t in plan.tasks)
    generic = run(MockSupervisor(SupervisorConfig()).plan("do x", SupervisorContext(available_workers=AVAIL)))
    assert generic.tasks[0].assignee == "codex" and generic.tasks[0].reviewer == "claude"


def test_mock_decisions(scenario):
    sup = MockSupervisor(SupervisorConfig(rotate_after_failures=2), scenario)
    assert run(sup.assess_task(_ev(scenario))).action == DecisionAction.ACCEPT
    d = run(sup.assess_task(_ev(scenario, criteria_ok=False)))
    assert d.action == DecisionAction.REVISE and "tests-pass" in d.corrective_instructions and d.assignee == "codex"
    # rotation after repeated failures: roles swap
    d2 = run(sup.assess_task(_ev(scenario, attempt=2, criteria_ok=False)))
    assert d2.assignee == "claude" and d2.reviewer == "codex"
    assert run(sup.assess_task(_ev(scenario, attempt=3, criteria_ok=False))).action == DecisionAction.FAIL
    sec = run(sup.assess_task(_ev(scenario, security=[SecurityFinding(kind="x", detail="bad")])))
    assert sec.action == DecisionAction.ESCALATE


def test_mock_medium_issues_block_until_final_attempt(scenario):
    sup = MockSupervisor(SupervisorConfig(), scenario)
    rev = ReviewReport(approved=True, summary="ok", issues=[ReviewIssue(severity="medium", file="a", description="d", suggestion="s")])
    assert run(sup.assess_task(_ev(scenario, review=rev))).action == DecisionAction.REVISE
    assert run(sup.assess_task(_ev(scenario, attempt=3, review=rev))).action == DecisionAction.ACCEPT


def _adapter(tmp_path, scenario, **budget):
    store = StateStore(tmp_path / "s.db")
    store.create_project("x", "p1")
    bm = BudgetManager(BudgetConfig(**budget), store, "p1")
    transport = SimulatedTransport(MockSupervisor(SupervisorConfig(), scenario))
    return AnthropicSupervisor(AnthropicSupervisorConfig(), bm, transport), transport, store


def test_adapter_request_shape_and_caching(tmp_path, scenario):
    sup, transport, store = _adapter(tmp_path, scenario)
    plan = run(sup.plan("obj", SupervisorContext(available_workers=AVAIL)))
    assert len(plan.tasks) == 3
    d1 = run(sup.assess_task(_ev(scenario)))
    d2 = run(sup.assess_task(_ev(scenario, criteria_ok=False)))
    assert isinstance(d1, TaskDecision) and d2.action == DecisionAction.REVISE
    req = transport.requests[1]
    assert req["model"] == "claude-fable-5-2"
    assert req["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert req["output_config"]["effort"] == "high" and req["output_config"]["format"]["type"] == "json_schema"
    # final audit (M4): refusal fallbacks are OFF by default (an extra billed run must be explicitly bounded)
    assert "fallbacks" not in req and "betas" not in req
    assert "thinking" not in req and "temperature" not in req
    # hidden acceptance tests must never be sent to the supervisor model in evidence
    assert "test_known_drawdown" not in req["messages"][0]["content"]
    rows = store.ledger_rows("p1")
    assert [r["source"] for r in rows] == ["supervisor:plan", "supervisor:assess_task", "supervisor:assess_task"]
    assert rows[1]["cache_write_tokens"] > 0 and rows[2]["cache_read_tokens"] > 0  # cached prefix reused
    assert all(r["simulated"] == 1 and r["billable"] == 1 for r in rows)


def test_adapter_budget_suspends_before_request(tmp_path, scenario):
    sup, transport, _ = _adapter(tmp_path, scenario, max_usd=0.05)
    with pytest.raises(BudgetExceeded):
        run(sup.plan("obj", SupervisorContext(available_workers=AVAIL)))
    assert transport.requests == []  # nothing was sent


def test_adapter_refusal_and_invalid_output(tmp_path, scenario):
    sup, transport, _ = _adapter(tmp_path, scenario)
    transport.refuse_ops = {"assess_task"}
    with pytest.raises(SupervisorError):
        run(sup.assess_task(_ev(scenario)))

    class Garbage(SimulatedTransport):
        async def send(self, op, request, context):
            return {"content": [{"type": "text", "text": '{"action": "rm -rf"}'}], "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5}}

    sup.transport = Garbage(MockSupervisor(SupervisorConfig()))
    with pytest.raises(SupervisorError):
        run(sup.assess_task(_ev(scenario)))


def test_live_transport_is_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(SupervisorDisabled):
        LiveAnthropicTransport(AnthropicSupervisorConfig())
    with pytest.raises(SupervisorDisabled):
        LiveAnthropicTransport(AnthropicSupervisorConfig(enabled=True, transport="live"))  # no key
    store = StateStore(tmp_path / "s.db")
    cfg = SupervisorConfig(kind="anthropic")
    cfg.anthropic.transport = "live"
    with pytest.raises(SupervisorDisabled):
        build_supervisor(cfg, BudgetManager(BudgetConfig(), store, None))


def test_strict_schema_forbids_extra_properties():
    s = strict_schema(TaskDecision)
    assert s["additionalProperties"] is False
