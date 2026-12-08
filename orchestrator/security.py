"""Security controls: env scrubbing, path protection, integrity checks,
command allowlisting, untrusted-output sanitisation and human approvals.

Workers are treated as untrusted: nothing they print is executed or obeyed,
their file changes are checked against protected paths after every run, and
the orchestrator's own code/config/state are hashed and re-verified.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .config import ApprovalConfig, SecurityConfig
from .models import SecurityFinding
from .state import StateStore

# Never forwarded to workers even if someone adds them to the passthrough list.
_SECRET_PATTERNS = re.compile(
    r"(API_KEY|APIKEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|ACCESS_KEY|SESSION|AUTH)",
    re.IGNORECASE,
)
# Explicit hard-deny list (belt and braces). ANTHROPIC_API_KEY in particular would switch
# Claude Code from subscription auth to pay-per-token API billing.
_HARD_DENY = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
    "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "OPENAI_API_BASE",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "GH_TOKEN",
}
# Nested-session markers from a parent Claude Code process.
_STRIP_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_")

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def build_worker_env(cfg: SecurityConfig, extra: dict[str, str] | None = None, source: dict[str, str] | None = None) -> dict[str, str]:
    """Allowlist-based environment for child processes."""
    src = dict(os.environ if source is None else source)
    upper = {k.upper(): k for k in src}
    env: dict[str, str] = {}
    for name in cfg.env_passthrough:
        real = upper.get(name.upper())
        if real is None:
            continue
        if real.upper() in _HARD_DENY or _SECRET_PATTERNS.search(real):
            continue
        if real.upper().startswith(_STRIP_PREFIXES):
            continue
        env[real] = src[real]
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["NO_COLOR"] = "1"
    for k, v in (extra or {}).items():
        if k.upper() in _HARD_DENY or _SECRET_PATTERNS.search(k):
            raise ValueError(f"refusing to pass credential variable {k} to a worker")
        env[k] = v
    return env


def sanitize_output(text: str | None, max_chars: int = 200_000) -> str:
    """Strip terminal escapes/control chars and cap length of untrusted text."""
    if not text:
        return ""
    text = _CTRL.sub("", _ANSI.sub("", text))
    if len(text) > max_chars:
        half = max_chars // 2
        text = text[:half] + f"\n...[{len(text) - max_chars} chars truncated]...\n" + text[-half:]
    return text


def matches_any(path: str, globs: Iterable[str]) -> bool:
    p = path.replace("\\", "/").removeprefix("./")
    return any(fnmatch.fnmatch(p, g) or p == g.rstrip("/*") for g in globs)


def protected_changes(changed: Iterable[str], globs: Iterable[str]) -> list[str]:
    globs = list(globs)
    return [c for c in changed if matches_any(c, globs)]


def resolve_command(cmd: list[str]) -> list[str]:
    return [sys.executable if part == "{python}" else part for part in cmd]


def command_allowed(cmd: list[str], allowlist: list[list[str]]) -> bool:
    resolved = resolve_command(cmd)
    for prefix in allowlist:
        pre = resolve_command(prefix)
        if resolved[: len(pre)] == pre:
            # No shell metacharacters in remaining args (we never use a shell, but be strict).
            rest = resolved[len(pre):]
            if all(not re.search(r"[;&|`$<>]", a) for a in rest):
                return True
    return False


def ensure_within(root: str | Path, target: str | Path) -> Path:
    root_p = Path(root).resolve()
    tgt = (root_p / target).resolve()
    if root_p != tgt and root_p not in tgt.parents:
        raise PermissionError(f"path {target!r} escapes {root_p}")
    return tgt


# Patterns that indicate code capable of placing live orders. Research/backtest code is fine.
_LIVE_TRADING = [
    r"\bsubmit_order\s*\(", r"\bplace_order\s*\(", r"\bcreate_order\s*\(", r"\bplaceOrder\s*\(",
    r"\bimport\s+alpaca", r"\bfrom\s+alpaca", r"\bib_insync\b", r"\bimport\s+ccxt\b",
    r"api\.alpaca\.markets", r"\bTradingClient\s*\(", r"\bLIVE_TRADING\s*=\s*True",
]
_LIVE_RE = re.compile("|".join(_LIVE_TRADING))


def scan_for_live_trading(diff_text: str) -> list[SecurityFinding]:
    findings = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++") and _LIVE_RE.search(line):
            findings.append(SecurityFinding(kind="live_trading_code", detail=line[:200]))
    return findings


# ------------------------------------------------------------------ integrity


class IntegrityMonitor:
    """Hashes orchestrator code, config and budget/state controls; detects tampering."""

    def __init__(self, paths: Iterable[str | Path], exclude_suffixes: tuple[str, ...] = (".db", "-wal", "-shm", ".log", ".pyc"),
                 baseline: dict[str, str] | None = None):
        self.paths = [Path(p) for p in paths]
        self.exclude = exclude_suffixes
        self.current = self._snapshot()
        # A persisted, human-trusted baseline wins over whatever is on disk now.
        self.baseline = dict(baseline) if baseline else dict(self.current)

    def drift(self) -> list[str]:
        """Paths whose current content differs from the trusted baseline (at construction time)."""
        return sorted(p for p in set(self.baseline) | set(self.current) if self.baseline.get(p) != self.current.get(p))

    def _files(self) -> list[Path]:
        out: list[Path] = []
        for p in self.paths:
            if p.is_file():
                out.append(p)
            elif p.is_dir():
                out.extend(
                    f for f in p.rglob("*")
                    if f.is_file() and not f.name.endswith(self.exclude) and "__pycache__" not in f.parts
                    and "worktrees" not in f.parts and "logs" not in f.parts
                )
        return sorted(out)

    def _snapshot(self) -> dict[str, str]:
        return {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in self._files()}

    def verify(self) -> list[SecurityFinding]:
        now = self._snapshot()
        findings = []
        for path in set(self.baseline) | set(now):
            if self.baseline.get(path) != now.get(path):
                findings.append(SecurityFinding(kind="control_tampering", detail=f"protected control changed: {path}"))
        return findings


# ------------------------------------------------------------------ approvals


class ApprovalRequired(Exception):
    def __init__(self, approval_id: int, category: str, detail: str):
        super().__init__(f"approval #{approval_id} required ({category}): {detail}")
        self.approval_id = approval_id
        self.category = category
        self.detail = detail


class ApprovalDenied(Exception):
    pass


@dataclass
class ApprovalGate:
    """Human-in-the-loop gate for destructive/sensitive operations.

    policy "auto" -> allowed; "deny" -> refused; "ask" -> uses the interactive
    callback when present, otherwise records a pending approval and raises
    ApprovalRequired so the project pauses until `orch approve <id>`.
    """

    cfg: ApprovalConfig
    store: StateStore
    project_id: str | None = None
    prompt: Callable[[str, str], bool] | None = None

    def check(self, category: str, key: str, detail: str) -> bool:
        policy = self.cfg.policy.get(category, "ask")
        if policy == "auto":
            return True
        if policy == "deny":
            self.store.log_event(self.project_id, "approval_denied_by_policy", f"{category}: {detail}")
            return False
        existing = self.store.find_approval(self.project_id, category, key)
        if existing is not None and existing["status"] == "approved":
            return True
        if existing is not None and existing["status"] == "denied":
            return False
        if self.prompt is not None:
            ok = self.prompt(category, detail)
            aid = self.store.add_approval(self.project_id, category, key, detail)
            self.store.decide_approval(aid, ok)
            return ok
        if existing is None:
            aid = self.store.add_approval(self.project_id, category, key, detail)
        else:
            aid = existing["id"]
        raise ApprovalRequired(aid, category, detail)

    def require(self, category: str, key: str, detail: str) -> None:
        if not self.check(category, key, detail):
            raise ApprovalDenied(f"{category} denied: {detail}")
