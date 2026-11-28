import pytest

from orchestrator.config import ApprovalConfig, SecurityConfig
from orchestrator.security import (
    ApprovalGate,
    ApprovalRequired,
    IntegrityMonitor,
    build_worker_env,
    command_allowed,
    ensure_within,
    protected_changes,
    sanitize_output,
    scan_for_live_trading,
)
from orchestrator.state import StateStore


def test_env_is_allowlisted_and_scrubs_credentials():
    src = {
        "PATH": "/bin", "USERPROFILE": "C:/u", "ANTHROPIC_API_KEY": "sk-ant-x", "OPENAI_API_KEY": "sk-x",
        "AWS_SECRET_ACCESS_KEY": "a", "MY_SERVICE_TOKEN": "t", "CLAUDECODE": "1", "RANDOM_VAR": "r",
    }
    cfg = SecurityConfig()
    cfg.env_passthrough += ["ANTHROPIC_API_KEY", "MY_SERVICE_TOKEN"]  # even if misconfigured...
    env = build_worker_env(cfg, source=src)
    assert env["PATH"] == "/bin" and env["USERPROFILE"] == "C:/u"
    for bad in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "MY_SERVICE_TOKEN", "CLAUDECODE", "RANDOM_VAR"):
        assert bad not in env
    with pytest.raises(ValueError):
        build_worker_env(cfg, extra={"ANTHROPIC_API_KEY": "x"}, source=src)


def test_command_allowlist():
    allow = SecurityConfig().command_allowlist
    assert command_allowed(["{python}", "-m", "pytest", "-q"], allow)
    assert not command_allowed(["rm", "-rf", "/"], allow)
    assert not command_allowed(["{python}", "-c", "import os"], allow)
    assert not command_allowed(["{python}", "-m", "pytest", "; rm -rf /"], allow)


def test_protected_paths():
    globs = SecurityConfig().protected_globs + ["tests/acceptance_hidden/**"]
    changed = ["src/a.py", ".orch/config.toml", "orchestrator.toml", "tests/acceptance_hidden/t.py", ".git/config"]
    assert protected_changes(changed, globs) == changed[1:]


def test_ensure_within(tmp_path):
    assert ensure_within(tmp_path, "a/b.py") == (tmp_path / "a" / "b.py").resolve()
    with pytest.raises(PermissionError):
        ensure_within(tmp_path, "../escape.py")


def test_sanitize_output():
    s = sanitize_output("\x1b[31mred\x1b[0m\x00ok" + "x" * 1000, max_chars=100)
    assert s.startswith("redok") and "truncated" in s and "\x1b" not in s


def test_live_trading_scan():
    diff = "+import alpaca_trade_api\n+client.submit_order(symbol='X')\n-old line submit_order(\n+backtest(prices)\n"
    kinds = scan_for_live_trading(diff)
    assert len(kinds) == 2 and all(k.kind == "live_trading_code" for k in kinds)


def test_integrity_monitor(tmp_path):
    f = tmp_path / "budget.py"
    f.write_text("LIMIT=5")
    mon = IntegrityMonitor([tmp_path])
    assert mon.verify() == []
    f.write_text("LIMIT=5000")
    assert mon.verify()[0].kind == "control_tampering"


def test_approval_gate_policies(tmp_path):
    store = StateStore(tmp_path / "s.db")
    cfg = ApprovalConfig()
    cfg.policy.update({"a": "auto", "d": "deny", "q": "ask"})
    gate = ApprovalGate(cfg, store, "p1")
    assert gate.check("a", "k", "x") is True
    assert gate.check("d", "k", "x") is False
    with pytest.raises(ApprovalRequired) as exc:
        gate.check("q", "k1", "delete things")
    aid = exc.value.approval_id
    with pytest.raises(ApprovalRequired):  # still pending, same approval reused
        gate.check("q", "k1", "delete things")
    assert len(store.approvals("p1", "pending")) == 1
    store.decide_approval(aid, True)
    assert gate.check("q", "k1", "delete things") is True
    # interactive callback path
    gate2 = ApprovalGate(cfg, store, "p1", prompt=lambda c, d: False)
    assert gate2.check("q", "k2", "x") is False
