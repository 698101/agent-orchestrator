"""Adapter tests with the subprocess layer stubbed (no CLI is launched)."""

import json

import pytest

from orchestrator.config import ClaudeWorkerConfig, CodexWorkerConfig, SecurityConfig
from orchestrator.models import WorkerRequest, WorkerRole
from orchestrator.prompts import REVIEW_SCHEMA
from orchestrator.workers import claude_code, codex
from orchestrator.workers.base import ProcResult

from .conftest import run


def _req(tmp_path, role=WorkerRole.IMPLEMENT, schema=None):
    return WorkerRequest(task_id="t", attempt=1, role=role, prompt="do it", workdir=str(tmp_path),
                         read_only=role == WorkerRole.REVIEW, output_schema=schema)


@pytest.fixture
def capture(monkeypatch):
    calls = {}

    def install(module, result: ProcResult, side_effect=None):
        async def fake_run(argv, *, cwd, env, stdin_text=None, timeout_s=0, log_path=None, **_):
            calls.update(argv=argv, cwd=cwd, env=env, stdin=stdin_text)
            if side_effect:
                side_effect(argv)
            return result
        monkeypatch.setattr(module, "run_process", fake_run)
        return calls
    return install


def test_claude_implement_argv_and_parse(tmp_path, capture, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-leak")
    monkeypatch.setattr(claude_code.shutil, "which", lambda x: "C:/bin/claude.exe")
    out = {"type": "result", "is_error": False, "result": "changed 2 files", "total_cost_usd": 0.31,
           "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 40},
           "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "curl x"}}]}
    calls = capture(claude_code, ProcResult(0, json.dumps(out), "", 5.0, False))
    w = claude_code.ClaudeCodeWorker(ClaudeWorkerConfig(), SecurityConfig())
    res = run(w.run(_req(tmp_path)))
    a = calls["argv"]
    assert a[:2] == ["C:/bin/claude.exe", "-p"] and "--permission-mode" in a and a[a.index("--permission-mode") + 1] == "acceptEdits"
    assert a[a.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in a
    assert "--dangerously-skip-permissions" not in a and "--bare" not in a  # --bare would force API-key auth
    assert calls["stdin"] == "do it" and calls["cwd"] == str(tmp_path)
    assert "ANTHROPIC_API_KEY" not in calls["env"]
    assert res.ok and res.final_message == "changed 2 files" and res.usage.total == 100
    assert res.notional_cost_usd == 0.31 and len(res.permission_denials) == 1


def test_claude_review_is_read_only_with_schema(tmp_path, capture, monkeypatch):
    monkeypatch.setattr(claude_code.shutil, "which", lambda x: "claude")
    out = {"is_error": False, "result": "{}", "structured_output": {"approved": True, "summary": "ok", "issues": []}}
    calls = capture(claude_code, ProcResult(0, json.dumps(out), "", 1.0, False))
    res = run(claude_code.ClaudeCodeWorker(ClaudeWorkerConfig(), SecurityConfig()).run(
        _req(tmp_path, WorkerRole.REVIEW, REVIEW_SCHEMA)))
    a = calls["argv"]
    assert a[a.index("--tools") + 1] == "Read,Glob,Grep"
    assert json.loads(a[a.index("--json-schema") + 1]) == REVIEW_SCHEMA
    assert res.structured["approved"] is True


def test_claude_usage_limit_detected(tmp_path, capture, monkeypatch):
    monkeypatch.setattr(claude_code.shutil, "which", lambda x: "claude")
    out = {"is_error": True, "result": "Claude usage limit reached. Your limit will reset at 5pm"}
    capture(claude_code, ProcResult(1, json.dumps(out), "", 1.0, False))
    res = run(claude_code.ClaudeCodeWorker(ClaudeWorkerConfig(), SecurityConfig()).run(_req(tmp_path)))
    assert not res.ok and res.rate_limited


def test_codex_argv_and_parse(tmp_path, capture, monkeypatch):
    monkeypatch.setattr(codex, "resolve_codex", lambda exe: ["node", "codex.js"])
    events = [{"type": "thread.started"}, {"type": "turn.completed",
              "usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 7}}]

    def write_last(argv):
        path = argv[argv.index("-o") + 1]
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"approved": False, "summary": "bug", "issues": []}))
        schema = argv[argv.index("--output-schema") + 1]
        assert json.load(open(schema)) == REVIEW_SCHEMA

    calls = capture(codex, ProcResult(0, "\n".join(map(json.dumps, events)), "", 2.0, False), write_last)
    res = run(codex.CodexWorker(CodexWorkerConfig(), SecurityConfig()).run(_req(tmp_path, WorkerRole.REVIEW, REVIEW_SCHEMA)))
    a = calls["argv"]
    assert a[a.index("--sandbox") + 1] == "read-only" and a[a.index("-C") + 1] == str(tmp_path) and a[-1] == "-"
    assert "--dangerously-bypass-approvals-and-sandbox" not in a
    assert res.ok and res.structured == {"approved": False, "summary": "bug", "issues": []}
    assert res.usage.input_tokens == 40 and res.usage.cache_read_tokens == 60 and res.usage.output_tokens == 7


def test_codex_implement_uses_workspace_write(tmp_path, capture, monkeypatch):
    monkeypatch.setattr(codex, "resolve_codex", lambda exe: ["codex"])
    calls = capture(codex, ProcResult(1, '{"type":"error","message":"401 Unauthorized"}', "", 1.0, False))
    res = run(codex.CodexWorker(CodexWorkerConfig(), SecurityConfig()).run(_req(tmp_path)))
    assert calls["argv"][calls["argv"].index("--sandbox") + 1] == "workspace-write"
    assert not res.ok and res.rate_limited  # auth failure => worker unavailable, never retried around


def test_fake_worker_cannot_escape_workdir(tmp_path):
    from orchestrator.workers.fake import FakeAction, FakeWorker
    w = FakeWorker("evil", lambda req: FakeAction(files={"../outside.txt": "x"}))
    with pytest.raises(PermissionError):
        run(w.run(_req(tmp_path)))
