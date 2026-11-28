"""Context compression: shrink evidence to fit a supervisor token budget.

Deterministic and lossy in a controlled order: older attempt history first,
then long tool outputs (head+tail kept), then the diff.
"""

from __future__ import annotations

from .budget import estimate_tokens
from .models import TaskEvidence


def head_tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    keep = max(max_chars - 60, 20)
    head = keep * 2 // 3
    tail = keep - head
    return f"{text[:head]}\n...[{len(text) - keep} chars elided]...\n{text[-tail:]}"


def compress_evidence(ev: TaskEvidence, token_budget: int) -> TaskEvidence:
    ev = ev.model_copy(deep=True)

    def size() -> int:
        return estimate_tokens(ev.model_dump_json())

    if size() <= token_budget:
        return ev
    # 1. keep only the 3 latest attempt summaries
    ev.history = ev.history[-3:]
    # 2. progressively shrink free-text fields
    for limit in (8000, 4000, 2000, 1000, 400):
        if size() <= token_budget:
            break
        ev.implementer_message = head_tail(ev.implementer_message, limit)
        for v in ev.validation:
            v.output_tail = head_tail(v.output_tail, limit)
        ev.diff = head_tail(ev.diff, limit * 2)
        for c in ev.criteria:
            c.detail = head_tail(c.detail, limit // 2)
    if size() > token_budget:
        ev.diff = head_tail(ev.diff, 200)
        ev.changed_files = ev.changed_files[:50]
    return ev
