"""Lightweight terminal interface: `py -m orchestrator <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import load_config
from .engine import Orchestrator
from .factory import build_workers, load_scenario
from .state import StateStore

CONFIG_TEMPLATE = """# Orchestrator configuration. This file lives outside every worker worktree and is
# integrity-checked; workers cannot modify it.

max_concurrency = 2

[supervisor]
kind = "mock"            # "mock" | "hybrid" | "anthropic" (simulated only)

[supervisor.prefer]
implement = "codex"
review = "claude"

[supervisor.anthropic]
enabled = false          # live API usage is prohibited by this deployment
transport = "simulated"  # "simulated" | "live"
model = "claude-fable-5-2"
effort = "high"

[budget]
max_usd = 5.0
max_worker_runs = 60

[approvals.policy]
merge_to_integration = "auto"
promote_to_base = "ask"
reset_worktree = "auto"
delete_worktree = "ask"
run_unlisted_command = "ask"
protected_path_change = "deny"
live_trading_code = "deny"
"""


def _config_path(repo: Path, explicit: str | None) -> Path:
    return Path(explicit) if explicit else repo / ".orch" / "config.toml"


def _interactive_prompt(category: str, detail: str) -> bool:
    ans = input(f"\nAPPROVAL NEEDED [{category}]: {detail}\nApprove? [y/N] ").strip().lower()
    return ans in ("y", "yes")


def _orch(args, scenario=None) -> Orchestrator:
    repo = Path(args.repo).resolve()
    cpath = _config_path(repo, getattr(args, "config", None))
    cfg = load_config(cpath)
    prompt = _interactive_prompt if (sys.stdin.isatty() and not getattr(args, "no_interactive", False)) else None
    return Orchestrator(repo, cfg, build_workers(cfg), config_path=cpath if cpath.exists() else None,
                        scenario=scenario, approval_prompt=prompt)


def _store(args) -> StateStore:
    """State store for the repo, resolved through the same config (and state_dir) as run/resume."""
    repo = Path(args.repo).resolve()
    cfg = load_config(_config_path(repo, getattr(args, "config", None)))
    db = repo / cfg.state_dir / "state.db"
    if not db.exists():
        sys.exit(f"no orchestrator state at {db}")
    return StateStore(db)


def _pid(store: StateStore, explicit: str | None) -> str:
    if explicit:
        return explicit
    row = store.latest_project()
    if row is None:
        sys.exit("no projects found")
    return row["id"]


def cmd_init(args) -> None:
    repo = Path(args.repo).resolve()
    cpath = _config_path(repo, args.config)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    if cpath.exists():
        print(f"config already exists: {cpath}")
    else:
        cpath.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        print(f"wrote {cpath}")


def cmd_check(args) -> None:
    from .subscription import require_attestation
    from .workers.base import WorkerUnavailable
    cfg = load_config(args.config)
    print("Zero-spend: disable paid credits/overage AND auto-reload for both accounts.")
    print("Login status and notional token cost do not prove billing mode. No inference probes are made.")
    for name in ("claude", "codex"):
        try:
            require_attestation(cfg.zero_spend, name)
            print(f"{name}: owner attestation current (not independently verified)")
        except WorkerUnavailable as exc:
            print(str(exc))
    workers = build_workers(cfg)

    async def go():
        for name, w in workers.items():
            ok, info = await w.check_available()
            print(f"{name:8} {'OK  ' if ok else 'FAIL'} {info}")
    asyncio.run(go())


def cmd_run(args) -> None:
    scenario = load_scenario(args.scenario) if args.scenario else None
    orch = _orch(args, scenario)
    objective = args.objective or (scenario.objective if scenario else None)
    if not objective:
        sys.exit("--objective or --scenario required")
    try:
        asyncio.run(orch.start(objective))
    except KeyboardInterrupt:
        print("\ninterrupted; state saved. Resume with `orch resume`.")
    _print_status(orch.store, _pid(orch.store, None))


def cmd_resume(args) -> None:
    orch = _orch(args)
    pid = _pid(orch.store, args.project)
    plan = orch.store.get_plan(pid)
    orch.scenario = plan  # mock supervisor keeps the stored plan
    try:
        asyncio.run(orch.resume(pid))
    except KeyboardInterrupt:
        print("\ninterrupted; state saved.")
    _print_status(orch.store, pid)


def cmd_pause(args) -> None:
    store = _store(args)
    pid = _pid(store, args.project)
    store.request_pause(pid)
    print(f"pause requested for {pid}; the engine stops at the next phase boundary")


def _print_status(store: StateStore, pid: str, events: int = 15) -> None:
    p = store.get_project(pid)
    print(f"\nproject {pid}  status={p['status']}  round={p['round']}")
    if p["status_reason"]:
        print(f"  reason: {p['status_reason']}")
    print(f"  objective: {p['objective']}")
    for t in store.tasks(pid):
        d = json.loads(t["last_decision_json"]) if t["last_decision_json"] else {}
        print(f"  - {t['id']:<22} {t['status']:<9} attempts={t['attempts']} impl={t['implementer']} "
              f"review={t['reviewer']} last={d.get('action', '-')}")
    led = store.ledger_totals(pid, billable=True)
    nb = store.ledger_totals(pid, billable=False)
    sim = sum(r["cost_usd"] for r in store.ledger_rows(pid) if r["billable"] and r["simulated"])
    tag = " (SIMULATED - nothing billed)" if led["calls"] and abs(sim - led["cost_usd"]) < 1e-9 else ""
    print(f"  budget: billable ${led['cost_usd']:.4f}{tag} over {led['calls']} supervisor call(s); "
          f"{nb['calls']} worker run(s), {int(nb['tokens'])} worker tokens (subscription)")
    pend = store.approvals(pid, "pending")
    for a in pend:
        print(f"  ! approval #{a['id']} pending [{a['category']}] {a['detail']}")
    if events:
        print("  recent events:")
        for e in store.events(pid)[-events:]:
            print(f"    {e['ts']} {e['kind']:<18} {e['message'][:150]}")


def cmd_limits(args) -> None:
    store = _store(args)
    print(json.dumps([dict(r) for r in store.provider_limits(_pid(store, args.project))], indent=2))


def cmd_supervisor_calls(args) -> None:
    store = _store(args)
    pid = _pid(store, args.project)
    calls = [dict(r) for r in store._exec("SELECT * FROM supervisor_calls WHERE project_id=? ORDER BY updated,call_key", (pid,))]
    disagreements = [dict(e) for e in store.events(pid, ["plan_disagreement"])]
    print(json.dumps({"calls": calls, "disagreements": disagreements}, indent=2))


def cmd_status(args) -> None:
    store = _store(args)
    if args.all:
        for p in store.list_projects():
            print(f"{p['id']}  {p['status']:<18} {p['objective'][:70]}")
        return
    _print_status(store, _pid(store, args.project), args.events)


def cmd_approvals(args) -> None:
    store = _store(args)
    for a in store.approvals():
        print(f"#{a['id']} {a['status']:<8} [{a['category']}] {a['detail']} (project {a['project_id']})")


def cmd_decide(args, approved: bool) -> None:
    store = _store(args)
    store.decide_approval(args.id, approved)
    print(f"approval #{args.id} {'approved' if approved else 'denied'}; run `orch resume` to continue")


def cmd_budget(args) -> None:
    store = _store(args)
    pid = _pid(store, args.project)
    for r in store.ledger_rows(pid):
        print(f"{r['ts']} {r['source']:<28} {r['model']:<18} in={r['input_tokens']:>7} out={r['output_tokens']:>6} "
              f"cache_r={r['cache_read_tokens']:>6} cache_w={r['cache_write_tokens']:>6} "
              f"${r['cost_usd']:.4f} {'SIM' if r['simulated'] else ''} {r['note']}")


def _fmt_usd(v) -> str:
    return "-" if v is None else f"${v:.4f}"


def cmd_reservations(args) -> None:
    store = _store(args)
    pid = _pid(store, args.project)
    rows = store.reservations(pid)
    for r in rows:
        print(f"{r['id']}  {r['status']:<10} {r['source']:<26} reserved=${r['reserved_usd']:.4f} "
              f"actual={_fmt_usd(r['actual_usd'])} "
              f"{r['note'] or ''}")
    unc = [r for r in rows if r["status"] == "uncertain"]
    print(f"\n{len(unc)} uncertain reservation(s), ${sum(r['reserved_usd'] for r in unc):.4f} counted as spent "
          "until reconciled (`orch reconcile <id> --actual-usd X --evidence ...`)")


def cmd_reconcile(args) -> None:
    """Close an UNCERTAIN supervisor charge with verified billing data or explicit human approval."""
    import getpass
    from .budget import BudgetManager
    store = _store(args)
    matches = [r for r in store.reservations(None, ("uncertain",)) if r["id"].startswith(args.id)]
    if len(matches) != 1:
        sys.exit(f"{len(matches)} uncertain reservations match {args.id!r}; give a unique id")
    r = matches[0]
    if not args.evidence.strip():
        sys.exit("--evidence is required (billing record / invoice line / console usage entry)")
    print(f"Reservation {r['id']} ({r['source']}): reserved ${r['reserved_usd']:.4f}, note: {r['note']}")
    print(f"Record actual charge ${args.actual_usd:.4f} based on: {args.evidence}")
    if not args.yes:
        if not sys.stdin.isatty() or input("Confirm reconciliation? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("not reconciled")
    cfg = load_config(_config_path(Path(args.repo).resolve(), getattr(args, "config", None)))
    BudgetManager(cfg.budget, store, r["project_id"]).reconcile(
        r["id"], args.actual_usd, evidence=args.evidence, approver=args.approver or getpass.getuser())
    print("reconciled")


def cmd_promote(args) -> None:
    orch = _orch(args)
    pid = _pid(orch.store, args.project)
    print(asyncio.run(orch.promote(pid)))


def cmd_trust_controls(args) -> None:
    """Human reconciliation after orchestrator code/config/profile changed (or a tampering halt)."""
    orch = _orch(args)
    drift = orch.control_drift
    if not drift:
        print("controls match the trusted baseline; nothing to do")
        return
    print("These orchestrator controls differ from the trusted baseline:")
    for path in drift:
        print(f"  {path}")
    print("Review the changes (e.g. `git diff`, and the config/profile files) before trusting them.")
    if not args.yes:
        if not sys.stdin.isatty() or input("Trust the current versions? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("not trusted; projects stay halted")
    orch.trust_controls()
    print("baseline updated; `orch resume` may continue")


def _executor(args):
    from .sandbox.backend import WslSandboxExecutor
    cfg = load_config(getattr(args, "config", None))
    import tempfile
    return cfg, WslSandboxExecutor(cfg.sandbox, cfg.security, Path(tempfile.gettempdir()) / "orch-sandbox-cli")


def cmd_sandbox_setup(args) -> None:
    """Install the offline pytest toolchain into WSL (copied from this machine's Python; no network)."""
    import tempfile
    from .sandbox.backend import toolchain_tar
    from .workers.wsl import to_linux_path
    cfg, ex = _executor(args)
    tmp = Path(tempfile.mkdtemp())
    tar, digest = toolchain_tar(tmp / "toolchain.tar")
    res = asyncio.run(ex.call({"op": "install_toolchain", "name": cfg.sandbox.toolchain,
                               "tar": to_linux_path(tar, cfg.sandbox.mount_root)}, timeout=300))
    print(json.dumps({**res, "source_digest": digest}, indent=1))
    sys.exit(0 if res.get("ok") else 1)


def cmd_sandbox_doctor(args) -> None:
    """Probe the isolated backend and report exactly what is (not) enforceable."""
    cfg, ex = _executor(args)
    info = asyncio.run(ex.probe())
    info["toolchain_installed"] = cfg.sandbox.toolchain in (info.get("toolchains") or [])
    print(json.dumps(info, indent=1))
    sys.exit(0 if info.get("ok") and info["toolchain_installed"] else 1)


def cmd_reap(args) -> None:
    """Clean up processes left by crashed orchestrators (global registry; never touches live runs)."""
    from .registry import ProcessRegistry
    from .sandbox.backend import wsl_registry_kill
    from .workers import base
    reg = ProcessRegistry()
    base.set_registry(reg)
    log = asyncio.run(reg.reap(wsl_registry_kill))
    print("\n".join(log) or "nothing to reap")
    sys.exit(1 if any(l.startswith("KILL FAILED") for l in log) else 0)


def cmd_demo(args) -> None:
    from .demo import run_demo
    workdir = args.workdir or str(Path(__file__).resolve().parent.parent / "demo-runs" / ("live" if args.live else "offline"))
    report = asyncio.run(run_demo(live=args.live, workdir=workdir))
    sys.exit(0 if report["status"] == "completed" else 1)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="orch", description="Multi-agent orchestration framework")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def repo_args(p, project=True):
        p.add_argument("--repo", default=".", help="target git repository")
        p.add_argument("--config", default=None, help="config TOML (default <repo>/.orch/config.toml)")
        if project:
            p.add_argument("--project", default=None, help="project id (default: latest)")

    p = sub.add_parser("init", help="write a default config"); repo_args(p, False); p.set_defaults(fn=cmd_init)
    p = sub.add_parser("check-workers", help="verify CLIs are installed and subscription-authenticated")
    p.add_argument("--config", default=None); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("run", help="start a new project"); repo_args(p, False)
    p.add_argument("--objective"); p.add_argument("--scenario", help="mock-supervisor plan JSON")
    p.add_argument("--no-interactive", action="store_true"); p.set_defaults(fn=cmd_run)
    p = sub.add_parser("resume", help="resume a paused/interrupted project"); repo_args(p)
    p.add_argument("--no-interactive", action="store_true"); p.set_defaults(fn=cmd_resume)
    p = sub.add_parser("pause", help="request a running project to pause"); repo_args(p); p.set_defaults(fn=cmd_pause)
    p = sub.add_parser("status", help="show project status"); repo_args(p)
    p.add_argument("--events", type=int, default=15); p.add_argument("--all", action="store_true"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("approvals", help="list approvals"); repo_args(p); p.set_defaults(fn=cmd_approvals)
    p = sub.add_parser("approve", help="approve a pending operation"); repo_args(p); p.add_argument("id", type=int)
    p.set_defaults(fn=lambda a: cmd_decide(a, True))
    p = sub.add_parser("deny", help="deny a pending operation"); repo_args(p); p.add_argument("id", type=int)
    p.set_defaults(fn=lambda a: cmd_decide(a, False))
    p = sub.add_parser("limits", help="show provider limit suspensions; never starts inference"); repo_args(p); p.set_defaults(fn=cmd_limits)
    p = sub.add_parser("supervisor-calls", help="inspect checkpoints and exact disagreement candidates (contains hidden tests)"); repo_args(p); p.set_defaults(fn=cmd_supervisor_calls)
    p = sub.add_parser("budget", help="show the cost/token ledger"); repo_args(p); p.set_defaults(fn=cmd_budget)
    p = sub.add_parser("reservations", help="list supervisor API spend reservations (incl. uncertain)")
    repo_args(p); p.set_defaults(fn=cmd_reservations)
    p = sub.add_parser("reconcile", help="close an uncertain supervisor charge (verified billing / human approval)")
    repo_args(p, False); p.add_argument("id"); p.add_argument("--actual-usd", type=float, required=True)
    p.add_argument("--evidence", required=True); p.add_argument("--approver", default=None)
    p.add_argument("--yes", action="store_true"); p.set_defaults(fn=cmd_reconcile)
    p = sub.add_parser("promote", help="merge the integration branch into the base branch (approval required)")
    repo_args(p); p.add_argument("--no-interactive", action="store_true"); p.set_defaults(fn=cmd_promote)
    p = sub.add_parser("trust-controls", help="re-trust orchestrator code/config after reviewing changes")
    repo_args(p, False); p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(fn=cmd_trust_controls)
    p = sub.add_parser("sandbox", help="isolated validation backend: setup | doctor")
    p.add_argument("action", choices=["setup", "doctor"]); p.add_argument("--config", default=None)
    p.set_defaults(fn=lambda a: cmd_sandbox_setup(a) if a.action == "setup" else cmd_sandbox_doctor(a))
    p = sub.add_parser("reap", help="clean up orphaned processes from crashed orchestrators")
    p.set_defaults(fn=cmd_reap)
    p = sub.add_parser("demo", help="run the end-to-end demo on the sample project")
    p.add_argument("--live", action="store_true", help="use the real Codex and Claude Code CLIs")
    p.add_argument("--workdir", default=None); p.set_defaults(fn=cmd_demo)

    args = ap.parse_args(argv)
    args.fn(args)
