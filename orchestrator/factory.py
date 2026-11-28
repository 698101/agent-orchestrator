"""Builders for workers and scenarios from configuration/files."""

from __future__ import annotations

import json
from pathlib import Path

from .config import OrchestratorConfig
from .models import Plan
from .workers import ClaudeCodeWorker, CodexWorker, FakeWorker, Worker


def build_workers(cfg: OrchestratorConfig) -> dict[str, Worker]:
    workers: dict[str, Worker] = {}
    if cfg.workers.codex.enabled:
        workers["codex"] = CodexWorker(cfg.workers.codex, cfg.security)
    if cfg.workers.claude.enabled:
        workers["claude"] = ClaudeCodeWorker(cfg.workers.claude, cfg.security)
    for name in cfg.fake_workers.names:
        workers[name] = FakeWorker(name)
    return workers


def load_scenario(path: str | Path) -> Plan:
    """Load a Plan from JSON. String values of the form "@file:relative/path" inside
    hidden_files / project_hidden_files are replaced by that file's contents."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))

    def resolve(files: dict[str, str]) -> dict[str, str]:
        out = {}
        for k, v in files.items():
            if isinstance(v, str) and v.startswith("@file:"):
                out[k] = (path.parent / v[len("@file:"):]).read_text(encoding="utf-8")
            else:
                out[k] = v
        return out

    for t in data.get("tasks", []):
        t["hidden_files"] = resolve(t.get("hidden_files", {}))
    data["project_hidden_files"] = resolve(data.get("project_hidden_files", {}))
    return Plan.model_validate(data)
