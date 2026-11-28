"""Deterministic MockSupervisor: rule-based planning and review decisions. No API calls."""

from __future__ import annotations

from ..config import SupervisorConfig
from ..models import (
    AcceptanceCriterion,
    DecisionAction,
    Plan,
    ProjectDecision,
    ProjectEvidence,
    SupervisorContext,
    TaskDecision,
    TaskEvidence,
    TaskSpec,
    TaskStatus,
)
from .base import Supervisor


def _other(workers: list[str], not_this: str | None) -> str | None:
    return next((w for w in workers if w != not_this), None)


class MockSupervisor(Supervisor):
    name = "mock"

    def __init__(self, cfg: SupervisorConfig, scenario: Plan | None = None):
        self.cfg = cfg
        self.scenario = scenario

    # ------------------------------------------------------------ assignment

    def assign(self, task: TaskSpec, available: list[str]) -> TaskSpec:
        t = task.model_copy(deep=True)
        if t.assignee not in available:
            pref = self.cfg.prefer.get(t.kind.value) or self.cfg.prefer.get("implement")
            t.assignee = pref if pref in available else (available[0] if available else None)
        if t.reviewer in (None, t.assignee) or t.reviewer not in available:
            pref = self.cfg.prefer.get("review")
            t.reviewer = pref if pref in available and pref != t.assignee else _other(available, t.assignee)
        return t

    # ------------------------------------------------------------ plan

    async def plan(self, objective: str, ctx: SupervisorContext) -> Plan:
        if self.scenario is not None:
            base = self.scenario.model_copy(deep=True)
            base.objective = objective or base.objective
        else:
            base = Plan(
                objective=objective,
                summary="single-task plan (no scenario supplied)",
                tasks=[TaskSpec(
                    id="t1-implement",
                    title=objective[:80],
                    instructions=objective,
                    acceptance=[
                        AcceptanceCriterion(id="tests-pass", description="The test suite passes",
                                            check="command", command=["{python}", "-m", "pytest", "-q"]),
                        AcceptanceCriterion(id="review", description="Independent review approves",
                                            check="review_approved"),
                        AcceptanceCriterion(id="secure", description="No security findings",
                                            check="no_security_findings"),
                    ],
                )],
                project_acceptance=[AcceptanceCriterion(id="suite", description="Full test suite passes",
                                                        check="command", command=["{python}", "-m", "pytest", "-q"])],
            )
        base.tasks = [self.assign(t, ctx.available_workers) for t in base.tasks]
        return base

    # ------------------------------------------------------------ task review

    async def assess_task(self, ev: TaskEvidence) -> TaskDecision:
        task = ev.task
        violations = [s for s in ev.security if s.severity == "violation"]
        if violations:
            return TaskDecision(action=DecisionAction.ESCALATE,
                                rationale="security findings require human review: " + "; ".join(s.detail for s in violations))

        failed = [c for c in ev.criteria if not c.passed]
        final_attempt = ev.attempt >= task.max_attempts
        blocking = ev.review.blocking_issues(include_medium=not final_attempt) if ev.review else []
        review_ok = ev.review is not None and (ev.review.approved or not ev.review.blocking_issues(include_medium=False))

        if ev.implementer_ok and not failed and not blocking and review_ok:
            return TaskDecision(action=DecisionAction.ACCEPT,
                                rationale=f"all {len(ev.criteria)} acceptance criteria passed and independent review "
                                          f"by {ev.reviewer} raised no blocking issues")
        # review_approved criterion may fail only because reviewer had medium issues on a final attempt
        if final_attempt:
            return TaskDecision(action=DecisionAction.FAIL,
                                rationale=f"attempt limit ({task.max_attempts}) reached; failing: "
                                          f"{[c.criterion_id for c in failed]} blocking review issues: {len(blocking)}")

        lines = []
        if not ev.implementer_ok:
            lines.append(f"- The previous run did not complete successfully: {ev.implementer_message[:500]}")
        for c in failed:
            lines.append(f"- Acceptance criterion `{c.criterion_id}` FAILED:\n{_indent(c.detail[-1500:])}")
        for i in blocking:
            lines.append(f"- Reviewer ({ev.reviewer}) [{i.severity}] {i.file}: {i.description}\n  Suggestion: {i.suggestion}")
        if not lines:
            lines.append("- The reviewer did not approve; address the review summary: " + (ev.review.summary if ev.review else ""))

        assignee, reviewer = ev.implementer, ev.reviewer
        if ev.attempt >= self.cfg.rotate_after_failures and ev.reviewer and ev.reviewer in ev.available_workers:
            assignee, reviewer = ev.reviewer, ev.implementer  # fresh eyes: swap roles
        return TaskDecision(action=DecisionAction.REVISE,
                            rationale=f"{len(failed)} criteria failed, {len(blocking)} blocking review issues",
                            corrective_instructions="\n".join(lines), assignee=assignee, reviewer=reviewer)

    # ------------------------------------------------------------ project review

    async def assess_project(self, ev: ProjectEvidence) -> ProjectDecision:
        not_done = [t.task_id for t in ev.tasks if t.status != TaskStatus.ACCEPTED]
        failed = [c for c in ev.criteria if not c.passed]
        if not not_done and not failed:
            return ProjectDecision(complete=True,
                                   rationale=f"all {len(ev.tasks)} tasks accepted and {len(ev.criteria)} project "
                                             f"acceptance criteria passed on the integration branch")
        unmet = not_done + [c.criterion_id for c in failed]
        new_tasks: list[TaskSpec] = []
        if failed and not not_done and ev.round < 2:
            new_tasks.append(TaskSpec(
                id=f"fix-project-r{ev.round}",
                title="Fix project-level acceptance failures",
                instructions="Project-level acceptance checks failed after integration:\n"
                             + "\n".join(f"- {c.criterion_id}: {c.detail[-1500:]}" for c in failed),
                # Own, non-reserved criterion ids: `hidden-acceptance` belongs to the orchestrator. Hidden
                # acceptance is re-checked by carrying the project's hidden files into the repair task.
                acceptance=[AcceptanceCriterion(id="project-suite", description="project test suite passes",
                                                check="command", command=["{python}", "-m", "pytest", "-q"]),
                            AcceptanceCriterion(id="review", description="review approves", check="review_approved")],
                hidden_files=dict(self.scenario.project_hidden_files) if self.scenario else {},
            ))
        return ProjectDecision(complete=False, rationale=f"unmet: {unmet}", unmet=unmet, new_tasks=new_tasks)


def _indent(text: str) -> str:
    return "\n".join("    " + l for l in text.splitlines())
