"""Model-agnostic supervisor interface."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Plan, ProjectDecision, ProjectEvidence, SupervisorContext, TaskDecision, TaskEvidence


class SupervisorError(Exception):
    pass


class SupervisorDisabled(SupervisorError):
    pass


class Supervisor(ABC):
    name: str = "supervisor"

    @abstractmethod
    async def plan(self, objective: str, ctx: SupervisorContext) -> Plan: ...

    @abstractmethod
    async def assess_task(self, evidence: TaskEvidence) -> TaskDecision: ...

    @abstractmethod
    async def assess_project(self, evidence: ProjectEvidence) -> ProjectDecision: ...
