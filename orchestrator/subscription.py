"""Fail-closed subscription preconditions. No credentials, quotas or billing APIs."""
from datetime import datetime, timezone
import re

from .config import ZeroSpendConfig
from .workers.base import WorkerUnavailable


def require_attestation(cfg: ZeroSpendConfig, provider: str) -> None:
    value = getattr(cfg, f"{provider}_overage_disabled_at", None)
    try:
        checked = datetime.fromisoformat(value or "")
        if checked.tzinfo is None:
            raise ValueError("timezone required")
        age = (datetime.now(timezone.utc) - checked).total_seconds()
        if not 0 <= age <= cfg.attestation_max_age_hours * 3600:
            raise ValueError("expired or future date")
    except (ValueError, TypeError):
        raise WorkerUnavailable(
            f"zero-spend gate: {provider} needs a fresh timezone-aware overage-disabled attestation "
            "from the account owner; disable paid credits/overage AND auto-reload. "
            "If credit consumption cannot be disabled, do not attest or run.") from None


def dedicated_codex_home(path: str | None) -> bool:
    """F3: orchestrated Codex runs get their own CODEX_HOME (own `codex login`), never the interactive one."""
    if not path or not path.startswith("/") or "\\" in path:
        return False
    parts = [p for p in path.split("/") if p]
    return len(parts) >= 3 and parts[-1] != ".codex" and ".." not in parts  # /home/<user>/<dir> or deeper


# DLP tripwire, not a proof of absence of secrets. Do not persist or forward a matched value.
_SECRET_VALUE = re.compile(
    r"(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"AKIA[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|password|access[_-]?token|client[_-]?secret)\s*[=:]\s*[^\s,;]{8,})",
    re.IGNORECASE)


def contains_secret(text: str) -> bool:
    return bool(_SECRET_VALUE.search(text))
