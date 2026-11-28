"""Supervisor factory: the only place that maps configuration to an implementation."""

from __future__ import annotations

from ..budget import BudgetManager
from ..config import SupervisorConfig
from ..models import Plan
from .anthropic_adapter import AnthropicSupervisor, LiveAnthropicTransport, SimulatedTransport
from .base import Supervisor, SupervisorDisabled, SupervisorError
from .mock import MockSupervisor


def build_supervisor(cfg: SupervisorConfig, budget: BudgetManager, scenario: Plan | None = None) -> Supervisor:
    if cfg.kind == "mock":
        return MockSupervisor(cfg, scenario)
    if cfg.kind == "anthropic":
        a = cfg.anthropic
        if a.transport == "simulated":
            transport = SimulatedTransport(MockSupervisor(cfg, scenario))
        else:
            transport = LiveAnthropicTransport(a)  # raises SupervisorDisabled unless explicitly enabled
        return AnthropicSupervisor(a, budget, transport)
    raise SupervisorError(f"unknown supervisor kind {cfg.kind!r}")


__all__ = ["Supervisor", "SupervisorError", "SupervisorDisabled", "MockSupervisor", "AnthropicSupervisor",
           "SimulatedTransport", "build_supervisor"]
