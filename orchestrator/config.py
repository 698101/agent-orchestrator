"""Orchestrator configuration (TOML file -> validated Pydantic model).

Switching from the MockSupervisor to a live Fable supervisor is a config-only
change: set ``supervisor.kind = "anthropic"``, ``supervisor.anthropic.transport
= "live"`` and ``supervisor.anthropic.enabled = true`` (plus install the
``anthropic`` package and provide an API key). Nothing live happens by default.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelPrice(_Cfg):
    """USD per million tokens."""

    input: float
    output: float
    cache_write: float
    cache_read: float


DEFAULT_PRICES: dict[str, ModelPrice] = {
    # Anthropic first-party list prices (cached 2026-11); override in config if they change.
    "claude-fable-5-2": ModelPrice(input=8.0, output=40.0, cache_write=10.0, cache_read=0.20),
    "claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_write=5.0, cache_read=0.20),
    "claude-sonnet-5-5": ModelPrice(input=2.0, output=10.0, cache_write=2.5, cache_read=0.10),
}


class BudgetConfig(_Cfg):
    # API expenditure limits apply to *billable* supervisor calls (real or simulated).
    max_usd: float = 5.0
    max_tokens: int = 2_000_000
    warn_fraction: float = 0.8
    suspend_fraction: float = 0.95  # suspend once spend + next estimate crosses this share
    max_supervisor_calls: int = 200
    max_worker_runs: int = 60  # hard iteration cap per project (implement + review runs)
    expected_output_tokens: int = 4000  # used for pre-request estimates
    prices: dict[str, ModelPrice] = Field(default_factory=lambda: dict(DEFAULT_PRICES))


class AnthropicSupervisorConfig(_Cfg):
    enabled: bool = False  # must be flipped deliberately
    transport: Literal["simulated", "live"] = "simulated"
    model: str = "claude-fable-5-2"
    max_tokens: int = 16000
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # Off by default: a server-side fallback can add a billed run on another model. When enabled, an EXPLICIT
    # model list is sent (never the open-ended "default" routing) and every listed model is priced into the
    # reservation at its own (componentwise worst-case) rates.
    use_refusal_fallbacks: bool = False
    fallback_models: list[str] = Field(default_factory=lambda: ["claude-opus-5-5"])
    prompt_caching: bool = True
    context_token_budget: int = 60_000  # evidence digest is compressed to fit this
    api_key_env: str = "ANTHROPIC_API_KEY"  # read only by the live transport, never passed to workers
    request_timeout_s: float = 900.0  # live transport only; a timed-out request becomes UNCERTAIN spend


class HybridSupervisorConfig(_Cfg):
    planner: Literal["claude", "codex"] = "claude"
    challenger: Literal["claude", "codex"] = "codex"
    max_plan_rounds: int = Field(default=2, ge=1, le=3)
    timeout_s: float = Field(default=900, gt=0, le=3600)

    @model_validator(mode="after")
    def independent(self):
        if self.planner == self.challenger:
            raise ValueError("planner and challenger must differ")
        return self


class ZeroSpendConfig(_Cfg):
    # No opt-out in this deployment. This is an operator declaration, NOT a billing API.
    enabled: Literal[True] = True
    claude_overage_disabled_at: str | None = None
    codex_overage_disabled_at: str | None = None
    attestation_max_age_hours: int = Field(default=24, ge=1, le=24)


class SupervisorConfig(_Cfg):
    kind: Literal["mock", "anthropic", "hybrid"] = "mock"
    hybrid: HybridSupervisorConfig = Field(default_factory=HybridSupervisorConfig)
    # Default role -> worker preference used by the mock supervisor.
    prefer: dict[str, str] = Field(default_factory=lambda: {"implement": "codex", "review": "claude"})
    rotate_after_failures: int = 2  # switch implementer after this many failed attempts
    # Routine REVISE decisions (failed tests / blocking review issues) are made locally without a supervisor
    # call; the supervisor (Fable, $25 budget) is consulted for acceptance, escalation and project assessment.
    routine_local_decisions: bool = True
    anthropic: AnthropicSupervisorConfig = Field(default_factory=AnthropicSupervisorConfig)


class ClaudeWorkerConfig(_Cfg):
    enabled: bool = True
    executable: str = "claude"
    model: str | None = None  # None = subscription default
    effort: str | None = None
    implement_tools: str = "Read,Edit,Write,Glob,Grep,Bash"
    review_tools: str = "Read,Glob,Grep"
    # "sandbox": Claude may run tests ONLY through the sandboxed runner (orchestrator/sandbox/worker_test.py).
    # "host": legacy -- `allowed_bash` patterns run on the Windows host (untrusted code on the host; avoid).
    # "none": no test execution at all.
    test_runner: Literal["sandbox", "host", "none"] = "sandbox"
    allowed_bash: list[str] = Field(
        default_factory=lambda: ["Bash(py -m pytest:*)", "Bash(python -m pytest:*)", "Bash(pytest:*)"]
    )


class WslConfig(_Cfg):
    """How to reach a CLI installed inside WSL."""

    wsl_exe: str = "wsl.exe"
    distro: str | None = None  # None = WSL default distribution
    user: str | None = None  # None = distro default user
    executable: str = "codex"  # absolute Linux path recommended
    home: str | None = None  # default /home/<user>
    codex_home: str | None = None  # default $HOME/.codex (existing subscription login is reused)
    mount_root: str = "/mnt/"  # drvfs automount root (wsl.conf [automount] root)
    linux_path: list[str] = Field(default_factory=lambda: ["/usr/local/bin", "/usr/bin", "/bin"])
    # Run the worker inside an outer bubblewrap mount namespace: Windows drives, the Linux home (except the
    # worker's own login dir) and /run are hidden; only the worktree and its git metadata are bound in.
    isolate_filesystem: bool = True


class CodexWorkerConfig(_Cfg):
    enabled: bool = True
    runtime: Literal["native", "wsl"] = "native"
    executable: str = "codex"  # native runtime only
    model: str | None = None
    # Codex features switched off for orchestrated runs (connectors, browser/computer use, plugins, memories...).
    disabled_features: list[str] = Field(default_factory=lambda: [
        "apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "computer_use",
        "in_app_browser", "in_app_local_automation", "image_generation", "memories", "plugins", "remote_plugin",
        "plugin_sharing", "skill_mcp_dependency_install", "hooks", "goals"])
    wsl: WslConfig = Field(default_factory=WslConfig)
    # Shown to Codex instead of workers.test_command_hint when running in WSL (Windows `py` is not on its PATH).
    wsl_test_command_hint: str = ("python3 -m pytest -q (if pytest is unavailable, skip running tests; "
                                  "the orchestrator runs the full suite itself)")


class FakeWorkerConfig(_Cfg):
    names: list[str] = Field(default_factory=list)  # registered as fake (tests/demo)


class WorkersConfig(_Cfg):
    claude: ClaudeWorkerConfig = Field(default_factory=ClaudeWorkerConfig)
    codex: CodexWorkerConfig = Field(default_factory=CodexWorkerConfig)
    timeout_s: float = 1200
    test_command_hint: str = "py -m pytest -q"


class ApprovalConfig(_Cfg):
    # category -> "auto" | "ask" | "deny"
    policy: dict[str, Literal["auto", "ask", "deny"]] = Field(
        default_factory=lambda: {
            "merge_to_integration": "auto",  # orchestrator-owned branch
            "promote_to_base": "ask",  # touching the user's real branch
            "reset_worktree": "auto",  # orchestrator-owned scratch worktree
            "delete_worktree": "ask",
            "run_unlisted_command": "ask",
            "protected_path_change": "deny",
            "live_trading_code": "deny",
            "unsafe_host_validation": "ask",  # running submission code on the host (no isolation)
        }
    )


class SecurityConfig(_Cfg):
    protected_globs: list[str] = Field(
        default_factory=lambda: [".orch/**", ".orch", "orchestrator.toml", ".git/**", ".github/workflows/**"]
    )
    command_allowlist: list[list[str]] = Field(
        default_factory=lambda: [["{python}", "-m", "pytest"], ["{python}", "-m", "compileall"]]
    )
    env_passthrough: list[str] = Field(
        default_factory=lambda: [
            "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
            "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
            "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "USERNAME", "LANG", "TERM",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "CODEX_HOME", "XDG_CONFIG_HOME",
            "CLAUDE_CONFIG_DIR", "PYTHONIOENCODING",
        ]
    )
    max_output_chars: int = 200_000
    worker_stdout_bytes: int = 4_000_000  # bounded streaming capture per worker run (head + tail kept)
    worker_stderr_bytes: int = 1_000_000


class SandboxConfig(_Cfg):
    """Where untrusted code (validation, hidden acceptance, worker test runs) executes."""

    # "wsl-sandbox": bubblewrap + limit-enforcing systemd scope in WSL (strong isolation, trusted verdicts).
    # "host": NO isolation -- trusted workloads / tests only; requires approval `unsafe_host_validation`.
    backend: Literal["wsl-sandbox", "host"] = "wsl-sandbox"
    # Acceptance requires a trusted (strongly isolated) hidden-test verdict. Only tests/dev may turn this off.
    require_strong_isolation: bool = True
    wsl_exe: str = "wsl.exe"
    distro: str | None = None
    user: str | None = None
    mount_root: str = "/mnt/"
    toolchain: str = "default"  # installed by `orch sandbox setup`
    wall_s: float = 300
    mem_mb: int = 1024
    tasks: int = 128
    stdout_bytes: int = 1_000_000
    stderr_bytes: int = 1_000_000
    rpc_max_calls: int = 20_000
    rpc_call_timeout_s: float = 20.0
    rpc_max_line_bytes: int = 1_000_000


class OrchestratorConfig(_Cfg):
    state_dir: str = ".orch"  # relative to the target repo
    base_branch: str | None = None  # detected when None
    integration_branch: str = "orch/integration"
    max_concurrency: int = Field(default=2, ge=1, le=8)
    max_project_rounds: int = Field(default=3, ge=1, le=10)
    max_task_attempts: int = Field(default=5, ge=1, le=10)
    zero_spend: ZeroSpendConfig = Field(default_factory=ZeroSpendConfig)
    supervisor: SupervisorConfig = Field(default_factory=SupervisorConfig)
    workers: WorkersConfig = Field(default_factory=WorkersConfig)
    fake_workers: FakeWorkerConfig = Field(default_factory=FakeWorkerConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    approvals: ApprovalConfig = Field(default_factory=ApprovalConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @model_validator(mode="after")
    def no_paid_transport(self):
        if self.supervisor.anthropic.enabled or self.supervisor.anthropic.transport == "live":
            raise ValueError("zero-spend deployment: live Fable/Anthropic transport is prohibited")
        return self


# Machine profile: worker runtime details for this computer (e.g. Codex lives in WSL).
# Layered beneath every project config; gitignored; integrity-monitored like the config.
LOCAL_PROFILE = Path(__file__).resolve().parent.parent / "local.toml"


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _read(path: Path) -> dict:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def load_config(path: str | Path | None, profile: str | Path | None = LOCAL_PROFILE) -> OrchestratorConfig:
    data: dict = {}
    if profile is not None and Path(profile).exists():
        data = _read(Path(profile))
    if path is not None and Path(path).exists():
        data = _deep_merge(data, _read(Path(path)))
    return OrchestratorConfig.model_validate(data)
