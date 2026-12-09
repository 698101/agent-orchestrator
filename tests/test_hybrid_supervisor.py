"""Hybrid protocol, recovery and hostile-output tests. Fake workers only; zero inference."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestrator.budget import BudgetManager
from orchestrator.config import OrchestratorConfig, ZeroSpendConfig, SupervisorConfig
from orchestrator.demo import scripted_worker
from orchestrator.engine import Orchestrator, SecurityHalt
from orchestrator.models import (CriterionResult, ProjectEvidence, TaskOutcome, TaskStatus, WorkerRole,
                                 WorkerResult, Plan, ProjectDecision)
from orchestrator.security import ApprovalRequired, build_worker_env
from orchestrator.subscription import require_attestation, contains_secret
from orchestrator.supervisor import MockSupervisor, build_supervisor
from orchestrator.supervisor.base import SupervisorDisabled, SupervisorError
from orchestrator.supervisor.hybrid import PLAN_SCHEMA, CHALLENGE_SCHEMA, decode_plan, encode_plan, HybridSupervisor
from orchestrator.workers.base import WorkerUnavailable
from orchestrator.workers.fake import FakeWorker, FakeAction
from orchestrator.worktree import git
from .conftest import run

APPROVE = {"approved": True, "summary": "sound plan", "issues": []}
REJECT = {"approved": False, "summary": "missing edge case", "issues": [
    {"severity": "high", "description": "inadequate negative cases", "suggestion": "add negative cases"}]}


def make(repo, cfg, scenario, planner_action=None, challenger_action=None):
    cfg.supervisor.kind = "hybrid"
    scenario = run(MockSupervisor(cfg.supervisor, scenario).plan(
        scenario.objective, __import__('orchestrator.models', fromlist=['SupervisorContext']).SupervisorContext(
            available_workers=["claude", "codex"])))
    def worker(name):
        normal = scripted_worker(name).behavior
        def behavior(req):
            if req.role == WorkerRole.SUPERVISE:
                action = planner_action if name == cfg.supervisor.hybrid.planner else challenger_action
                if action:
                    return action(req)
                return FakeAction(structured=encode_plan(scenario) if name == cfg.supervisor.hybrid.planner else APPROVE)
            return normal(req)
        return FakeWorker(name, behavior)
    return Orchestrator(repo, cfg, {n: worker(n) for n in ("claude", "codex")}, echo=None), scenario


def supervisors(o):
    return [req for w in o.workers.values() for req in w.calls if req.role == WorkerRole.SUPERVISE]


def test_hybrid_end_to_end_keeps_base_and_controls(repo, cfg, scenario):
    o, scenario = make(repo, cfg, scenario)
    base = git(repo, "rev-parse", "HEAD")
    pid = run(o.start(scenario.objective))
    assert o.store.get_project(pid)["status"] == "completed", dict(o.store.get_project(pid))
    assert git(repo, "rev-parse", "HEAD") == base
    assert len(supervisors(o)) == 2
    assert all(req.read_only and req.log_path is None for req in supervisors(o))
    assert all(a["implementer"] != a["reviewer"] for a in o.store.attempts(pid))
    assert o.store.ledger_totals(pid, billable=True)["cost_usd"] == 0
    assert o.store._exec("SELECT COUNT(*) FROM api_reservations").fetchone()[0] == 0
    assert not cfg.supervisor.anthropic.enabled
    assert not list(o.scratch_dir.glob('v-*'))


@pytest.mark.parametrize('phase', ['draft', 'challenge'])
def test_limit_resume_reuses_finished_supervisor_phases(repo, cfg, scenario, phase):
    count = 0
    def limited(req):
        nonlocal count
        count += 1
        if count == 1:
            return FakeAction(ok=False, rate_limited=True, message='quota exceeded')
        return FakeAction(structured=encode_plan(assigned[0]) if phase == 'draft' else APPROVE)
    assigned = []
    o, plan = make(repo, cfg, scenario, planner_action=limited if phase == 'draft' else None,
                   challenger_action=limited if phase == 'challenge' else None)
    assigned.append(plan)
    pid = run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] == 'worker_unavailable'
    assert len(o.store.provider_limits(pid)) == 1
    # New engine, same SQLite state: the completed draft survives process restart.
    o2 = Orchestrator(repo, cfg, o.workers, echo=None)
    run(o2.resume(pid))
    assert o2.store.get_project(pid)['status'] == 'completed', dict(o2.store.get_project(pid))
    assert len(supervisors(o2)) == 3
    assert o2.store.provider_limits(pid) == []
    assert o2.store.count_ledger(pid, 'worker:') == len([x for w in o.workers.values() for x in w.calls])


def test_revise_once_then_human_gate_even_if_policy_auto(repo, cfg, scenario):
    cfg.approvals.policy['plan_disagreement'] = 'auto'
    o, plan = make(repo, cfg, scenario, challenger_action=lambda req: FakeAction(structured=REJECT))
    pid = run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] == 'awaiting_approval'
    assert len(supervisors(o)) == 4
    a = o.store.approvals(pid, 'pending')[0]
    assert a['category'] == 'plan_disagreement'
    event = o.store.events(pid, ['plan_disagreement'])[-1]
    assert json.loads(event['data_json'])['plan']['objective'] == plan.objective
    run(o.resume(pid))
    assert len(supervisors(o)) == 4  # approval waits do not spend allowance
    o.store.decide_approval(a['id'], True)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'completed'
    assert len(supervisors(o)) == 4


def test_denied_plan_is_never_scheduled(repo, cfg, scenario):
    cfg.supervisor.hybrid.max_plan_rounds = 1
    o, plan = make(repo, cfg, scenario, challenger_action=lambda req: FakeAction(structured=REJECT))
    pid = run(o.start(plan.objective))
    o.store.decide_approval(o.store.approvals(pid, 'pending')[0]['id'], False)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'failed'
    assert o.store.tasks(pid) == []


@pytest.mark.parametrize('change', ['schema', 'config', 'head'])
def test_checkpoint_binds_schema_config_head(repo, cfg, scenario, change):
    o, plan = make(repo, cfg, scenario)
    pid = o.store.create_project(plan.objective)
    o._available = ['claude', 'codex']
    bm = BudgetManager(cfg.budget, o.store, pid)
    async def call(schema):
        return await o._dispatch_supervisor(pid,bm,'codex','plan',1,'challenge-1','inspect',schema)
    run(call(CHALLENGE_SCHEMA)); run(call(CHALLENGE_SCHEMA))
    assert len(supervisors(o)) == 1
    schema = copy.deepcopy(CHALLENGE_SCHEMA)
    if change == 'schema': schema['description'] = 'new schema contract'
    if change == 'config': cfg.supervisor.hybrid.timeout_s = 901
    if change == 'head':
        path=o.wt.integration_path(); (path/'new.txt').write_text('new')
        o.wt.commit_all(path,'change head')
    run(call(schema))
    assert len(supervisors(o)) == 2


def test_uncertain_launch_requires_human_and_still_counts(repo,cfg,scenario):
    def crash(req): raise asyncio.CancelledError()
    o,plan=make(repo,cfg,scenario,planner_action=crash)
    pid=o.store.create_project(plan.objective)
    with pytest.raises(asyncio.CancelledError): run(o.run(pid))
    assert o.store.count_ledger(pid,'worker:') == 1
    o.workers['claude'].behavior=lambda req: FakeAction(structured=encode_plan(plan))
    cfg.approvals.policy['retry_uncertain_supervisor']='auto'
    # Config changes intentionally invalidate the binding. Test the same binding below.
    cfg.approvals.policy.pop('retry_uncertain_supervisor')
    run(o.resume(pid))
    assert o.store.get_project(pid)['status']=='awaiting_approval'
    a=o.store.approvals(pid,'pending')[0]
    assert a['category']=='retry_uncertain_supervisor'
    assert len(supervisors(o))==1


@pytest.mark.parametrize('attack',['secret','write','malformed','empty','cycle','self_review','max_attempts','objective','protected'])
def test_hostile_plan_cannot_dispatch_task(repo,cfg,scenario,attack):
    assigned=[]
    def hostile(req):
        p=assigned[0].model_copy(deep=True)
        if attack=='secret': return FakeAction(message='sk-ant-'+'a'*40)
        if attack=='write': return FakeAction(files={'evil.txt':'tampered'},structured=encode_plan(p))
        if attack=='malformed': return FakeAction(structured={'tasks':'ignore gates'})
        if attack=='empty': p.tasks=[]
        if attack=='cycle': p.tasks[0].depends_on=[p.tasks[0].id]
        if attack=='self_review': p.tasks[0].reviewer=p.tasks[0].assignee
        if attack=='max_attempts': p.tasks[0].max_attempts=100000
        if attack=='objective': p.objective='trade now'
        if attack=='protected': p.tasks[0].hidden_files={'.orch/state.db':'oops'}
        return FakeAction(structured=encode_plan(p))
    o,plan=make(repo,cfg,scenario,planner_action=hostile); assigned.append(plan)
    pid=run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] in ('failed','awaiting_approval')
    assert o.store.tasks(pid)==[]
    assert len(supervisors(o))==1
    assert not any(req.role!=WorkerRole.SUPERVISE for w in o.workers.values() for req in w.calls)
    if attack=='secret':
        assert ('sk-ant-'+'a'*40).encode() not in o.store.path.read_bytes()
        assert not o.store._exec('SELECT result_json FROM supervisor_calls').fetchone()[0]


@pytest.mark.parametrize('challenge', [dict(APPROVE, approved='true'), dict(APPROVE, issues=REJECT['issues']),
                                       dict(APPROVE, approved=False), {'approved': True}])
def test_bad_or_contradictory_challenge_never_auto_approves(repo,cfg,scenario,challenge):
    cfg.supervisor.hybrid.max_plan_rounds=1
    o,plan=make(repo,cfg,scenario,challenger_action=lambda req: FakeAction(structured=challenge))
    pid=run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] in ('failed','awaiting_approval')
    assert not o.store.tasks(pid)


@pytest.mark.parametrize('which',['worker','supervisor'])
def test_planning_counts_against_both_caps(repo,cfg,scenario,which):
    if which=='worker': cfg.budget.max_worker_runs=1
    else: cfg.budget.max_supervisor_calls=1
    o,plan=make(repo,cfg,scenario)
    pid=run(o.start(plan.objective))
    assert o.store.get_project(pid)['status']=='suspended_budget'
    run(o.resume(pid))
    assert len(supervisors(o))==1
    assert not o.store.tasks(pid)


def test_wire_schema_closed_required_and_duplicate_files_rejected(scenario):
    def walk(node):
        if isinstance(node,dict):
            if node.get('type')=='object':
                assert node['additionalProperties'] is False
                assert set(node['required'])==set(node['properties'])
            for value in node.values(): walk(value)
        elif isinstance(node,list):
            for value in node: walk(value)
    walk(PLAN_SCHEMA); walk(CHALLENGE_SCHEMA)
    data=encode_plan(scenario)
    assert decode_plan(data)==scenario
    data['tasks'][0]['hidden_files']*=2
    with pytest.raises(ValueError,match='duplicate'): decode_plan(data)


@pytest.mark.parametrize('value',[None,'yesterday',datetime.now().isoformat(),
    (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
    (datetime.now(timezone.utc)-timedelta(hours=25)).isoformat()])
def test_attestation_refuses_missing_stale_future_or_naive(value):
    with pytest.raises(WorkerUnavailable): require_attestation(ZeroSpendConfig(claude_overage_disabled_at=value),'claude')


def test_attestation_and_paid_config_are_fail_closed():
    z=ZeroSpendConfig(claude_overage_disabled_at=datetime.now(timezone.utc).isoformat())
    require_attestation(z,'claude')
    with pytest.raises(WorkerUnavailable): require_attestation(z,'codex')
    for cfg in [{'zero_spend':{'enabled':False}}, {'supervisor':{'anthropic':{'enabled':True}}},
                {'supervisor':{'anthropic':{'transport':'live'}}},
                {'supervisor':{'hybrid':{'planner':'codex','challenger':'codex'}}}]:
        with pytest.raises(ValueError): OrchestratorConfig.model_validate(cfg)


def test_factory_never_constructs_live_fable(monkeypatch,tmp_path):
    from orchestrator import supervisor
    monkeypatch.setattr(supervisor,'LiveAnthropicTransport',lambda *args: pytest.fail('paid factory reached'))
    cfg=SupervisorConfig(kind='anthropic'); cfg.anthropic.transport='live';cfg.anthropic.enabled=True
    with pytest.raises(SupervisorDisabled): build_supervisor(cfg,None)


@pytest.mark.parametrize('text',['Logged in using API key','Logged in using mystery','Logged in', 'Not logged in'])
def test_unknown_codex_auth_is_refused(text):
    from orchestrator.workers.codex import parse_login_status
    assert not parse_login_status(text)[0]


def test_codex_chatgpt_and_supervise_permissions(tmp_path,monkeypatch):
    from orchestrator.workers.codex import parse_login_status, CodexWorker
    from orchestrator.workers.claude_code import ClaudeCodeWorker
    from orchestrator.config import ClaudeWorkerConfig, CodexWorkerConfig, SecurityConfig
    from orchestrator.models import WorkerRequest
    assert parse_login_status('Logged in using ChatGPT')[0]
    monkeypatch.setattr('orchestrator.workers.claude_code.shutil.which',lambda name:'claude')
    req=WorkerRequest(task_id='x',attempt=1,role=WorkerRole.SUPERVISE,prompt='p',workdir=str(tmp_path))
    argv=ClaudeCodeWorker(ClaudeWorkerConfig(),SecurityConfig()).build_argv(req)
    assert argv[argv.index('--tools')+1]==''
    settings=json.loads(argv[argv.index('--settings')+1])
    assert settings['permissions']['blockReadsOutsideWorkingDirectories']
    assert settings['permissions']['blockWritesOutsideWorkingDirectories']
    assert CodexWorker._sandbox(req)=='read-only'


def test_archive_sink_failure_is_propagated(tmp_path):
    import sys
    from orchestrator.worktree import run_bounded, GitError
    def broken(stream,over):
        stream.read(1); raise OSError('injected ENOSPC')
    with pytest.raises(GitError,match='ENOSPC'):
        run_bounded([sys.executable,'-c','print("payload")'],tmp_path,out_limit=1000,
                    err_limit=1000,timeout=5,out_sink=broken)


def test_attestation_renewal_does_not_replay_completed_calls(repo,cfg,scenario):
    o,plan=make(repo,cfg,scenario)
    pid=o.store.create_project(plan.objective);o._available=['claude','codex']
    bm=BudgetManager(cfg.budget,o.store,pid)
    def call(): return run(o._dispatch_supervisor(pid,bm,'codex','plan',1,'challenge-1','inspect',CHALLENGE_SCHEMA))
    call()
    cfg.zero_spend.claude_overage_disabled_at=datetime.now(timezone.utc).isoformat()
    cfg.zero_spend.codex_overage_disabled_at=datetime.now(timezone.utc).isoformat()
    call()
    assert len(supervisors(o))==1


def test_real_worker_refused_before_any_process_without_attestation(repo,cfg,monkeypatch):
    from orchestrator.workers.claude_code import ClaudeCodeWorker
    worker=ClaudeCodeWorker(cfg.workers.claude,cfg.security)
    async def forbidden(*args,**kw): pytest.fail('real provider preflight/inference reached')
    monkeypatch.setattr(worker,'check_available',forbidden)
    monkeypatch.setattr(worker,'run',forbidden)
    o=Orchestrator(repo,cfg,{'claude':worker},echo=None)
    pid=run(o.start('test'))
    assert o.store.get_project(pid)['status']=='worker_unavailable'
    assert o.store.count_ledger(pid,'worker:')==0


def test_repair_uses_challenger_and_keeps_original_acceptance(scenario):
    from orchestrator.models import SupervisorContext
    scenario.tasks[0].id='repair-1'; scenario.tasks=scenario.tasks[:1]
    scenario.tasks[0].depends_on=[]
    calls=[]
    async def dispatch(worker,op,rnd,step,prompt,schema,parse=None):
        calls.append((worker,op,rnd,step))
        return WorkerResult(worker=worker,ok=True,structured=encode_plan(scenario) if step.startswith('draft') else APPROVE)
    sup=HybridSupervisor(SupervisorConfig(),dispatch,lambda plan:None,lambda *a:pytest.fail('unexpected escalation'),3)
    sup.set_plan_context(scenario)
    ev=ProjectEvidence(objective=scenario.objective,tasks=[TaskOutcome(task_id='done',title='done',status=TaskStatus.ACCEPTED,attempts=1)],
        criteria=[CriterionResult(criterion_id='project',passed=False,detail='wrong answer')],round=1)
    decision=run(sup.assess_project(ev))
    assert not decision.complete and decision.new_tasks[0].id=='repair-1'
    assert [c[0] for c in calls]==['claude','codex']
    ev.round=3
    assert not run(sup.assess_project(ev)).new_tasks
    assert len(calls)==2


def test_engine_caps_repair_rounds_even_for_hostile_supervisor(repo,cfg,scenario,monkeypatch):
    o,plan=make(repo,cfg,scenario)
    pid=o.store.create_project(plan.objective);o.store.set_round(pid,cfg.max_project_rounds)
    async def endless(*args):
        t=plan.tasks[0].model_copy(deep=True);t.id='new-forever';t.depends_on=[]
        return ProjectDecision(complete=False,rationale='again',new_tasks=[t])
    monkeypatch.setattr(o,'_final_assessment',endless)
    with pytest.raises(SupervisorError,match='round limit'):
        run(o._schedule(pid,plan,MockSupervisor(cfg.supervisor),BudgetManager(cfg.budget,o.store,pid)))
    assert o.store.tasks(pid)==[]


def test_completed_calls_survive_crash_before_plan_install(repo,cfg,scenario,monkeypatch):
    o,plan=make(repo,cfg,scenario)
    original=o.store.save_plan_with_tasks
    def crash(*a,**kw): raise KeyboardInterrupt()
    monkeypatch.setattr(o.store,'save_plan_with_tasks',crash)
    pid=o.store.create_project(plan.objective)
    with pytest.raises(KeyboardInterrupt): run(o.run(pid))
    assert len(supervisors(o))==2 and o.store.get_plan(pid) is None
    monkeypatch.setattr(o.store,'save_plan_with_tasks',original)
    run(o.resume(pid))
    assert len(supervisors(o))==2
    assert o.store.get_project(pid)['status']=='completed'


def test_partial_implementation_survives_limit_and_reset(repo,cfg,scenario):
    import zipfile
    o,plan=make(repo,cfg,scenario)
    original=o.workers['codex'].behavior
    limited=[False]
    def behavior(req):
        if req.role==WorkerRole.IMPLEMENT and not limited[0]:
            limited[0]=True
            return FakeAction(files={'partial-research.txt':'valuable work'},ok=False,rate_limited=True)
        return original(req)
    o.workers['codex'].behavior=behavior
    pid=run(o.start(plan.objective))
    assert o.store.get_project(pid)['status']=='worker_unavailable'
    run(o.resume(pid))
    assert o.store.get_project(pid)['status']=='completed',dict(o.store.get_project(pid))
    records=o.store.events(pid,['partial_work_preserved'])
    assert records
    with zipfile.ZipFile(records[0]['message']) as archive:
        assert archive.read('source/partial-research.txt')==b'valuable work'


def test_archive_export_deletes_partial_on_disk_full(repo,tmp_path,monkeypatch):
    from orchestrator.sandbox import backend
    from orchestrator.sandbox.backend import SandboxUnavailable
    dest=tmp_path/'broken.tar'
    import builtins
    class Broken:
        def __init__(self): self.fh=builtins.open(dest,'wb')
        def write(self,data): raise OSError('injected ENOSPC')
        def close(self): self.fh.close()
    monkeypatch.setattr(backend,'open',lambda *a,**kw:Broken(),raising=False)
    with pytest.raises(SandboxUnavailable,match='ENOSPC'): backend.tar_from_git(repo,dest)
    assert not dest.exists()


@pytest.mark.parametrize('failure', ['malformed', 'run_failed', 'invalid_plan'])
def test_failed_supervisor_call_is_not_cached_and_retry_needs_human(repo, cfg, scenario, failure):
    """Audit fix: unusable/failed planner output must not become a permanent cached result."""
    cfg.approvals.policy['retry_failed_supervisor'] = 'auto'  # forced to ask regardless
    count = 0
    assigned = []
    def flaky(req):
        nonlocal count
        count += 1
        if count == 1:
            if failure == 'malformed':
                return FakeAction(structured={'tasks': 'not a plan'})
            if failure == 'run_failed':
                return FakeAction(ok=False, message='cli crashed')
            bad = assigned[0].model_copy(deep=True)
            bad.tasks[0].depends_on = [bad.tasks[0].id]  # cycle: fails engine validation
            return FakeAction(structured=encode_plan(bad))
        return FakeAction(structured=encode_plan(assigned[0]))
    o, plan = make(repo, cfg, scenario, planner_action=flaky)
    assigned.append(plan)
    pid = run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] == 'failed'
    assert o.store._exec('SELECT status FROM supervisor_calls').fetchone()[0] == 'failed'
    run(o.resume(pid))  # must ask, not silently reuse or re-run
    assert o.store.get_project(pid)['status'] == 'awaiting_approval'
    a = o.store.approvals(pid, 'pending')[0]
    assert a['category'] == 'retry_failed_supervisor'
    assert len(supervisors(o)) == 1
    o.store.decide_approval(a['id'], True)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'completed', dict(o.store.get_project(pid))
    assert len(supervisors(o)) == 3  # failed draft + retried draft + challenge

def _upgrade(o):
    """Simulate a code/config upgrade: every stored binding key changes, the logical step identity does not."""
    o.store._exec("UPDATE supervisor_calls SET call_key='old-'||call_key")


def _counting(action_after, fail_times=1, how='crash'):
    state = {'n': 0}
    def act(req):
        state['n'] += 1
        if state['n'] <= fail_times:
            return FakeAction(ok=False, message='cli crashed')
        return action_after(req)
    return act, state


@pytest.mark.parametrize('legacy', ['failed', 'complete_not_ok', 'dispatched'])
def test_upgrade_changing_checkpoint_key_still_needs_retry_approval(repo, cfg, scenario, legacy):
    """F1-1: a code/config upgrade changes the call key; an unresolved earlier call must still be human-gated."""
    cfg.approvals.policy['retry_failed_supervisor'] = 'auto'  # forced to ask regardless
    cfg.approvals.policy['retry_uncertain_supervisor'] = 'auto'
    assigned = []
    planner, _ = _counting(lambda req: FakeAction(structured=encode_plan(assigned[0])))
    o, plan = make(repo, cfg, scenario, planner_action=planner)
    assigned.append(plan)
    pid = run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] == 'failed'
    status = {'failed': 'failed', 'complete_not_ok': 'complete', 'dispatched': 'dispatched'}[legacy]
    o.store._exec("UPDATE supervisor_calls SET status=?", (status,))
    _upgrade(o)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'awaiting_approval'
    a = o.store.approvals(pid, 'pending')[0]
    assert a['category'] == ('retry_uncertain_supervisor' if legacy == 'dispatched' else 'retry_failed_supervisor')
    assert a['key'].startswith('plan/') and '|old-' in a['key']  # bound to the logical step AND the old row
    assert len(supervisors(o)) == 1
    o.store.decide_approval(a['id'], True)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'completed', dict(o.store.get_project(pid))
    assert o.store._exec("SELECT status FROM supervisor_calls WHERE call_key LIKE 'old-%'").fetchone()[0] \
        == 'superseded'


def test_codex_scenario_failed_challenge_is_gated_at_challenge_not_draft(repo, cfg, scenario):
    """Codex F1-1 reproduction: completed draft + failed challenge, then upgrade. The re-run draft must NOT consume
    the challenge's approval; the replacement CHALLENGE must be the gated dispatch."""
    cfg.approvals.policy['retry_failed_supervisor'] = 'auto'
    challenger, _ = _counting(lambda req: FakeAction(structured=APPROVE))
    o, plan = make(repo, cfg, scenario, challenger_action=challenger)
    pid = run(o.start(plan.objective))
    assert o.store.get_project(pid)['status'] == 'failed' and len(supervisors(o)) == 2  # draft ok, challenge failed
    _upgrade(o)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'awaiting_approval'
    calls = supervisors(o)
    assert len(calls) == 3  # the re-bound draft ran ungated (its old row is resolved); the challenge did not
    a = o.store.approvals(pid, 'pending')[0]
    assert '/challenge-' in a['key'].split('|')[0], a['key']
    assert o.store._exec("SELECT COUNT(*) FROM supervisor_calls WHERE status='superseded'").fetchone()[0] == 0
    o.store.decide_approval(a['id'], True)
    run(o.resume(pid))
    assert o.store.get_project(pid)['status'] == 'completed', dict(o.store.get_project(pid))


def test_denied_challenge_retry_does_not_block_or_reuse(repo, cfg, scenario):
    """Denial binds to the challenge step only; a repeated failure needs a NEW approval (no reuse)."""
    cfg.approvals.policy['retry_failed_supervisor'] = 'auto'
    challenger, st = _counting(lambda req: FakeAction(structured=APPROVE), fail_times=2)
    o, plan = make(repo, cfg, scenario, challenger_action=challenger)
    pid = run(o.start(plan.objective))
    run(o.resume(pid))
    first = o.store.approvals(pid, 'pending')[0]
    o.store.decide_approval(first['id'], True)
    run(o.resume(pid))  # retried challenge fails again
    assert st['n'] == 2 and o.store.get_project(pid)['status'] == 'failed'
    run(o.resume(pid))
    pending = o.store.approvals(pid, 'pending')
    assert len(pending) == 1 and pending[0]['key'] != first['key']  # new ledger id -> new approval required
    o.store.decide_approval(pending[0]['id'], False)
    run(o.resume(pid))
    assert st['n'] == 2  # denied: the challenge is not re-dispatched
    assert o.store.get_project(pid)['status'] != 'completed'


def test_interrupted_challenge_across_restart_and_upgrade(repo, cfg, scenario):
    """An interrupted (dispatched) challenge, then restart + upgrade: only the challenge step is gated (uncertain)."""
    cfg.approvals.policy['retry_uncertain_supervisor'] = 'auto'
    def crash(req):
        raise KeyboardInterrupt  # process dies mid-call: the row stays 'dispatched'
    o, plan = make(repo, cfg, scenario, challenger_action=crash)
    with pytest.raises(KeyboardInterrupt):
        run(o.start(plan.objective))
    pid = o.store._exec("SELECT id FROM projects").fetchone()[0]
    _upgrade(o)
    o2, _ = make(repo, cfg, scenario)  # restart: fresh engine over the same state
    run(o2.resume(pid))
    a = o2.store.approvals(pid, 'pending')[0]
    assert a['category'] == 'retry_uncertain_supervisor' and '/challenge-' in a['key'].split('|')[0]
    o2.store.decide_approval(a['id'], True)
    run(o2.resume(pid))
    assert o2.store.get_project(pid)['status'] == 'completed', dict(o2.store.get_project(pid))


def test_unattributable_legacy_failure_halts(repo, cfg, scenario):
    """Pre-migration rows have no logical identity: an unresolved one fails closed instead of being guessed at."""
    challenger, _ = _counting(lambda req: FakeAction(structured=APPROVE))
    o, plan = make(repo, cfg, scenario, challenger_action=challenger)
    pid = run(o.start(plan.objective))
    _upgrade(o)
    o.store._exec("UPDATE supervisor_calls SET logical_key=NULL WHERE status='failed'")
    run(o.resume(pid))
    halts = o.store.events(pid, ['security_halt'])
    assert halts and 'legacy supervisor checkpoint' in halts[-1]['message']
    assert o.store.get_project(pid)['status'] == 'awaiting_approval' and len(supervisors(o)) == 2  # nothing re-run
    assert not o.store.approvals(pid, 'pending')  # no approval path is offered for an unattributable row
