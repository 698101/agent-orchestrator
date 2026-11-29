"""Anthropic (Claude Fable 5.2) supervisor adapter -- PREPARED, NOT ACTIVE.

The adapter builds real Messages API requests (prompt caching, structured JSON
output, effort, refusal fallbacks), estimates cost *before* each request,
enforces the budget, records usage afterwards, and validates every response
with Pydantic. It sends requests through a Transport:

* SimulatedTransport (default): answers with the MockSupervisor's decisions
  and synthetic token usage. No network, no key, no cost.
* LiveAnthropicTransport: uses the official `anthropic` SDK. Refuses to start
  unless `supervisor.anthropic.enabled = true` AND transport = "live" AND the
  API key env var is set. Nothing in this repo enables it.
"""

from __future__ import annotations

import hashlib
import json
import os
from abc import ABC, abstractmethod
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from ..budget import BudgetExceeded, BudgetManager, estimate_tokens
from ..config import AnthropicSupervisorConfig
from ..context import compress_evidence
from ..models import (
    Plan,
    ProjectDecision,
    ProjectEvidence,
    SupervisorContext,
    TaskDecision,
    TaskEvidence,
    TokenUsage,
)
from ..prompts import SUPERVISOR_SYSTEM, supervisor_user
from .base import Supervisor, SupervisorDisabled, SupervisorError, SupervisorUnavailable
from .mock import MockSupervisor

M = TypeVar("M", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def strict_schema(model: type[BaseModel]) -> dict:
    """Pydantic JSON schema with additionalProperties=false on every object."""
    schema = model.model_json_schema()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" or "properties" in node:
                node.setdefault("additionalProperties", False)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return schema


# ------------------------------------------------------------------ transports


class Transport(ABC):
    simulated: bool = True

    @abstractmethod
    async def send(self, op: str, request: dict, context: BaseModel) -> dict:
        """Return a Messages-API-shaped dict: {content:[{type,text}], stop_reason, usage:{...}, model}."""


class SimulatedTransport(Transport):
    """Offline stand-in for the API. Decisions come from MockSupervisor; usage is synthesised
    from request size, including prompt-cache writes/reads for the stable system prefix."""

    simulated = True

    def __init__(self, mock: MockSupervisor, output_tokens: int = 600, refuse_ops: set[str] | None = None):
        self.mock = mock
        self.output_tokens = output_tokens
        self.refuse_ops = refuse_ops or set()
        self._cached_prefixes: set[str] = set()
        self.requests: list[dict] = []

    async def send(self, op: str, request: dict, context: BaseModel) -> dict:
        self.requests.append(request)
        if op in self.refuse_ops:
            return {"content": [], "stop_reason": "refusal", "usage": {"input_tokens": 0, "output_tokens": 0},
                    "model": request["model"]}
        if op == "plan":
            result: BaseModel = await self.mock.plan(context.objective, context.ctx)  # type: ignore[attr-defined]
        elif op == "assess_task":
            result = await self.mock.assess_task(context)  # type: ignore[arg-type]
        elif op == "assess_project":
            result = await self.mock.assess_project(context)  # type: ignore[arg-type]
        else:
            raise SupervisorError(f"unknown op {op}")
        cached_blocks = [b["text"] for b in request.get("system", []) if b.get("cache_control")]
        prefix = "".join(cached_blocks)
        key = hashlib.sha256(prefix.encode()).hexdigest()
        prefix_tok = estimate_tokens(prefix) if prefix else 0
        user_tok = estimate_tokens(json.dumps(request["messages"]))
        cache_read = cache_write = 0
        if prefix:
            if key in self._cached_prefixes:
                cache_read = prefix_tok
            else:
                cache_write = prefix_tok
                self._cached_prefixes.add(key)
        return {
            "model": request["model"],
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": result.model_dump_json()}],
            "usage": {"input_tokens": user_tok, "output_tokens": self.output_tokens,
                      "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": cache_write},
        }


class LiveAnthropicTransport(Transport):  # pragma: no cover - never exercised without funding
    simulated = False

    def __init__(self, cfg: AnthropicSupervisorConfig):
        if not cfg.enabled or cfg.transport != "live":
            raise SupervisorDisabled("live Anthropic transport is disabled (supervisor.anthropic.enabled=false)")
        key = os.environ.get(cfg.api_key_env)
        if not key:
            raise SupervisorDisabled(f"{cfg.api_key_env} is not set")
        try:
            import anthropic  # type: ignore
        except ImportError as exc:
            raise SupervisorDisabled("`pip install anthropic` to use the live supervisor") from exc
        # max_retries=0: the SDK must never silently resend a request that may already have been billed.
        # A retry is always a NEW request with its own durable budget reservation (audit V8).
        self._client = anthropic.AsyncAnthropic(api_key=key, max_retries=0, timeout=cfg.request_timeout_s)

    async def send(self, op: str, request: dict, context: BaseModel) -> dict:
        resp = await self._client.beta.messages.create(**request)
        return resp.model_dump()


# ------------------------------------------------------------------ adapter


class _PlanRequest(BaseModel):
    objective: str
    ctx: SupervisorContext


class AnthropicSupervisor(Supervisor):
    name = "anthropic"

    def __init__(self, cfg: AnthropicSupervisorConfig, budget: BudgetManager, transport: Transport):
        self.cfg = cfg
        self.budget = budget
        self.transport = transport
        self.project_brief = ""  # stable per-project context, cached after the first call

    def build_request(self, op: str, payload: dict, schema: dict) -> dict:
        system: list[dict] = [{"type": "text", "text": SUPERVISOR_SYSTEM}]
        if self.project_brief:
            system.append({"type": "text", "text": self.project_brief})
        if self.cfg.prompt_caching:
            system[-1]["cache_control"] = {"type": "ephemeral"}  # caches the whole stable prefix
        req: dict = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": supervisor_user(op, payload)}],
            "output_config": {"effort": self.cfg.effort, "format": {"type": "json_schema", "schema": schema}},
        }
        if self.cfg.use_refusal_fallbacks:
            req["betas"] = [FALLBACK_BETA]
            req["fallbacks"] = [{"model": m} for m in self.cfg.fallback_models]  # explicit, bounded chain
        return req

    async def _call(self, op: str, payload: dict, out_model: type[M], context: BaseModel) -> M:
        request = self.build_request(op, payload, strict_schema(out_model))
        # Conservative MAXIMUM cost (every request byte as a token at the cache-write rate, full max_tokens,
        # plus a worst-case fallback run), durably reserved before anything is sent.
        est = self.budget.max_cost(self.cfg.model, request)
        rid = self.budget.reserve(est, source=f"supervisor:{op}")  # BudgetExceeded -> project suspends
        try:
            self.budget.mark_dispatched(rid)  # committed BEFORE transmission
        except BaseException:
            self.budget.release_unsent(rid)
            raise
        try:
            resp = await self.transport.send(op, request, context)
        except BaseException as exc:  # timeout, connection error, cancellation, Ctrl-C: may have been billed
            self.budget.mark_uncertain(rid, f"{type(exc).__name__}: {exc}")
            if isinstance(exc, Exception):
                raise SupervisorUnavailable(f"supervisor request outcome uncertain ({type(exc).__name__}); "
                                            f"${est.usd:.4f} kept as spent until reconciled") from exc
            raise
        u = resp.get("usage") if isinstance(resp, dict) else None
        if not isinstance(u, dict) or "input_tokens" not in u or "output_tokens" not in u:
            self.budget.mark_uncertain(rid, "response carried no usage")
            raise SupervisorUnavailable("supervisor response had no usage data; reservation kept as spent")
        usage = TokenUsage(input_tokens=int(u.get("input_tokens") or 0), output_tokens=int(u.get("output_tokens") or 0),
                           cache_read_tokens=int(u.get("cache_read_input_tokens") or 0),
                           cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0))
        model = resp.get("model") or self.cfg.model
        self.budget.settle(rid, f"supervisor:{op}", model, usage, simulated=self.transport.simulated,
                           response_id=resp.get("id"), note=f"max ${est.usd:.4f}")
        stop = resp.get("stop_reason")
        if stop == "refusal":
            raise SupervisorError(f"supervisor refused {op}: {resp.get('stop_details')}")
        if stop == "max_tokens":
            raise SupervisorError(f"supervisor output truncated for {op}")
        text = next((b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text"), "")
        try:
            return out_model.model_validate_json(text)
        except ValidationError as exc:
            raise SupervisorError(f"supervisor returned invalid {out_model.__name__}: {exc}") from exc

    async def plan(self, objective: str, ctx: SupervisorContext) -> Plan:
        plan = await self._call("plan", {"objective": objective, "available_workers": ctx.available_workers,
                                         "repo_files": ctx.repo_files[:200]},
                                Plan, _PlanRequest(objective=objective, ctx=ctx))
        self.project_brief = "Project plan (stable context):\n" + plan.model_dump_json(
            exclude={"project_hidden_files": True, "tasks": {"__all__": {"hidden_files"}}})
        return plan

    def set_plan_context(self, plan: Plan) -> None:
        self.project_brief = "Project plan (stable context):\n" + plan.model_dump_json(
            exclude={"project_hidden_files": True, "tasks": {"__all__": {"hidden_files"}}})

    async def assess_task(self, evidence: TaskEvidence) -> TaskDecision:
        digest = compress_evidence(evidence, self.cfg.context_token_budget)
        payload = json.loads(digest.model_dump_json(exclude={"task": {"hidden_files"}}))
        return await self._call("assess_task", payload, TaskDecision, evidence)

    async def assess_project(self, evidence: ProjectEvidence) -> ProjectDecision:
        return await self._call("assess_project", json.loads(evidence.model_dump_json()), ProjectDecision, evidence)


__all__ = ["AnthropicSupervisor", "SimulatedTransport", "LiveAnthropicTransport", "Transport", "BudgetExceeded",
           "strict_schema"]
