"""Deterministic scripted worker for tests and the offline demo. Costs nothing."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ..models import TokenUsage, WorkerRequest, WorkerResult
from ..security import ensure_within
from .base import Worker


@dataclass
class FakeAction:
    files: dict[str, str | None] = field(default_factory=dict)  # None deletes
    message: str = "done"
    structured: dict | None = None
    ok: bool = True
    delay_s: float = 0.0
    rate_limited: bool = False


Behavior = Callable[[WorkerRequest], FakeAction | Awaitable[FakeAction]]


class FakeWorker(Worker):
    def __init__(self, name: str, behavior: Behavior | None = None):
        self.name = name
        self.behavior = behavior or (lambda req: FakeAction(
            structured={"approved": True, "summary": "looks fine", "issues": []} if req.output_schema else None
        ))
        self.calls: list[WorkerRequest] = []

    async def run(self, req: WorkerRequest) -> WorkerResult:
        self.calls.append(req)
        start = time.monotonic()
        action = self.behavior(req)
        if asyncio.iscoroutine(action):
            action = await action
        if action.delay_s:
            await asyncio.sleep(action.delay_s)
        for rel, content in action.files.items():
            target = ensure_within(req.workdir, rel)  # a fake worker obeys the same sandbox rule
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        if req.log_path:
            Path(req.log_path).parent.mkdir(parents=True, exist_ok=True)
            Path(req.log_path).write_text(f"[fake:{self.name}] {req.role.value}\n{req.prompt}\n---\n{action.message}\n", encoding="utf-8")
        return WorkerResult(
            worker=self.name,
            ok=action.ok,
            exit_code=0 if action.ok else 1,
            final_message=action.message,
            structured=action.structured,
            duration_s=time.monotonic() - start,
            usage=TokenUsage(input_tokens=len(req.prompt) // 4, output_tokens=len(action.message) // 4),
            notional_cost_usd=0.0,
            error=None if action.ok else action.message,
            rate_limited=action.rate_limited,
        )
