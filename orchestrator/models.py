"""Core data models shared by every orchestrator component.

Everything that crosses a trust boundary (supervisor output, worker output)
is parsed into one of these Pydantic models before the orchestrator acts on it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- enums


class TaskKind(str, Enum):
    IMPLEMENT = "implement"
    RESEARCH = "research"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    ACCEPTED = "accepted"
    FAILED = "failed"
    BLOCKED = "blocked"  # needs a human


class ProjectStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    SUSPENDED_BUDGET = "suspended_budget"
    AWAITING_APPROVAL = "awaiting_approval"
    WORKER_UNAVAILABLE = "worker_unavailable"
    COMPLETED = "completed"
    FAILED = "failed"


class AttemptPhase(str, Enum):
    """Checkpoints inside one implementation attempt (used for recovery)."""

    STARTED = "started"
    WORKED = "worked"  # implementer finished; result persisted, changes not yet checked/committed
    IMPLEMENTED = "implemented"  # worker finished and changes were committed
    VALIDATED = "validated"
    REVIEWED = "reviewed"
    DECIDED = "decided"
    INTERRUPTED = "interrupted"


class DecisionAction(str, Enum):
    ACCEPT = "accept"
    REVISE = "revise"
    FAIL = "fail"
    ESCALATE = "escalate"  # human attention required


# ---------------------------------------------------------------- plan


class AcceptanceCriterion(StrictModel):
    id: str
    description: str
    check: Literal["command", "review_approved", "files_exist", "no_security_findings"]
    command: list[str] | None = None  # for check == "command"; "{python}" is substituted
    paths: list[str] = Field(default_factory=list)  # for check == "files_exist"


class TaskSpec(StrictModel):
    id: str
    title: str
    kind: TaskKind = TaskKind.IMPLEMENT
    instructions: str
    assignee: str | None = None  # worker name; None = supervisor/engine decides
    reviewer: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    # Files the supervisor holds back from the implementer (e.g. acceptance tests).
    # They are written into the worktree only for validation, then removed.
    hidden_files: dict[str, str] = Field(default_factory=dict)
    max_attempts: int = 3


class Plan(StrictModel):
    objective: str
    summary: str = ""
    tasks: list[TaskSpec]
    project_acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    project_hidden_files: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------- workers


class TokenUsage(StrictModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens


class WorkerRole(str, Enum):
    IMPLEMENT = "implement"
    REVIEW = "review"
    SUPERVISE = "supervise"


class WorkerRequest(StrictModel):
    task_id: str
    attempt: int
    role: WorkerRole
    prompt: str
    workdir: str
    read_only: bool = False
    output_schema: dict[str, Any] | None = None
    timeout_s: float = 900
    log_path: str | None = None
    proc_dir: str | None = None  # durable process records (orphan reaping after an orchestrator crash)


class WorkerResult(StrictModel):
    worker: str
    ok: bool
    exit_code: int | None = None
    final_message: str = ""
    structured: dict[str, Any] | None = None
    duration_s: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    notional_cost_usd: float | None = None  # list-price figure reported by CLI; not billed on subscription
    error: str | None = None
    rate_limited: bool = False
    timed_out: bool = False
    permission_denials: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- evidence


class ValidationResult(StrictModel):
    command: list[str]
    exit_code: int | None
    passed: bool
    output_tail: str = ""
    duration_s: float = 0.0
    skipped_reason: str | None = None


class ReviewIssue(StrictModel):
    severity: Literal["low", "medium", "high", "critical"]
    file: str
    description: str
    suggestion: str


class ReviewReport(StrictModel):
    approved: bool
    summary: str
    issues: list[ReviewIssue] = Field(default_factory=list)
    # Set False only by the engine when no schema-valid review could be obtained. (A worker supplying this
    # field can only make its own review count as invalid.)
    valid: bool = True
    # Engine-set binding (worker-supplied values are overwritten): which commit / reviewer / review config.
    reviewed_sha: str = ""
    reviewer: str = ""
    config_hash: str = ""

    def blocking_issues(self, include_medium: bool = True) -> list[ReviewIssue]:
        levels = {"high", "critical"} | ({"medium"} if include_medium else set())
        return [i for i in self.issues if i.severity in levels]


class CriterionResult(StrictModel):
    criterion_id: str
    passed: bool
    detail: str = ""
    # True only for evidence the orchestrator produced itself or obtained from the isolated trusted harness;
    # anything computed by submission code (its own test suite, exit codes) is False.
    trusted: bool = False
    evidence: str = ""


class SecurityFinding(StrictModel):
    kind: str
    detail: str
    severity: Literal["warning", "violation"] = "violation"


class AttemptSummary(StrictModel):
    attempt: int
    implementer: str
    decision: DecisionAction | None
    rationale: str = ""
    failed_criteria: list[str] = Field(default_factory=list)


class TaskEvidence(StrictModel):
    task: TaskSpec
    attempt: int
    implementer: str
    reviewer: str | None
    implementer_ok: bool
    implementer_message: str = ""
    changed_files: list[str] = Field(default_factory=list)
    diff: str = ""
    validation: list[ValidationResult] = Field(default_factory=list)
    review: ReviewReport | None = None
    criteria: list[CriterionResult] = Field(default_factory=list)
    security: list[SecurityFinding] = Field(default_factory=list)
    history: list[AttemptSummary] = Field(default_factory=list)
    available_workers: list[str] = Field(default_factory=list)


class TaskDecision(StrictModel):
    action: DecisionAction
    rationale: str
    corrective_instructions: str = ""
    assignee: str | None = None
    reviewer: str | None = None


class TaskOutcome(StrictModel):
    task_id: str
    title: str
    status: TaskStatus
    attempts: int
    last_decision: str = ""


class ProjectEvidence(StrictModel):
    objective: str
    tasks: list[TaskOutcome]
    criteria: list[CriterionResult]
    validation: list[ValidationResult] = Field(default_factory=list)
    round: int = 1


class ProjectDecision(StrictModel):
    complete: bool
    rationale: str
    unmet: list[str] = Field(default_factory=list)
    new_tasks: list[TaskSpec] = Field(default_factory=list)


class SupervisorContext(StrictModel):
    """Extra, non-secret facts the supervisor may use when planning."""

    available_workers: list[str]
    repo_files: list[str] = Field(default_factory=list)
