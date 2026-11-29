"""Model-agnostic supervisor interface."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Plan, ProjectDecision, ProjectEvidence, SupervisorContext, TaskDecision, TaskEvidence


class SupervisorError(Exception):
    pass


class SupervisorDisabled(SupervisorError):
    pass


from ..workers.base import WorkerUnavailable  # noqa: E402


class SupervisorUnavailable(WorkerUnavailable):
    """The supervisor could not be reached or its outcome is uncertain. Resumable (project pauses as
    worker_unavailable); the request's budget reservation is kept as spent until reconciled."""


class Supervisor(ABC):
    name: str = "supervisor"

    @abstractmethod
    async def plan(self, objective: str, ctx: SupervisorContext) -> Plan: ...

    @abstractmethod
    async def assess_task(self, evidence: TaskEvidence) -> TaskDecision: ...

    @abstractmethod
    async def assess_project(self, evidence: ProjectEvidence) -> ProjectDecision: ...
