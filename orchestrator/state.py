"""Persistent project/task state in SQLite.

Every state transition is committed immediately so that a crash, Ctrl-C or
power loss leaves a consistent checkpoint the engine can resume from.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .models import (
    AttemptPhase,
    Plan,
    ProjectStatus,
    TaskDecision,
    TaskEvidence,
    TaskSpec,
    TaskStatus,
    utcnow,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    status_reason TEXT DEFAULT '',
    plan_json TEXT,
    round INTEGER DEFAULT 0,
    pause_requested INTEGER DEFAULT 0,
    final_json TEXT,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    project_id TEXT NOT NULL,
    id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER DEFAULT 0,
    implementer TEXT,
    reviewer TEXT,
    branch TEXT,
    worktree TEXT,
    pending_instructions TEXT DEFAULT '',
    last_decision_json TEXT,
    updated TEXT NOT NULL,
    PRIMARY KEY (project_id, id)
);
CREATE TABLE IF NOT EXISTS attempts (
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    implementer TEXT NOT NULL,
    reviewer TEXT,
    phase TEXT NOT NULL,
    base_sha TEXT,
    head_sha TEXT,
    evidence_json TEXT,
    decision_json TEXT,
    started TEXT NOT NULL,
    updated TEXT NOT NULL,
    PRIMARY KEY (project_id, task_id, attempt)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    data_json TEXT
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    ts TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,
    billable INTEGER DEFAULT 0,
    simulated INTEGER DEFAULT 0,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS api_reservations (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,          -- reserved | dispatched | settled | uncertain | released | reconciled
    reserved_usd REAL NOT NULL,
    reserved_tokens INTEGER NOT NULL,
    actual_usd REAL,
    owner_pid INTEGER,
    owner_created INTEGER,
    response_id TEXT,
    note TEXT DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS supervisor_calls (
    project_id TEXT NOT NULL,
    call_key TEXT NOT NULL,
    worker TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    ledger_id INTEGER,
    updated TEXT NOT NULL,
    PRIMARY KEY (project_id, call_key)
);
CREATE TABLE IF NOT EXISTS provider_limits (
    project_id TEXT NOT NULL,
    worker TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (project_id, worker)
);
CREATE TABLE IF NOT EXISTS control_hashes (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    trusted TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    category TEXT NOT NULL,
    key TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT NOT NULL,
    created TEXT NOT NULL,
    decided TEXT
);
"""


class StateStore:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(attempts)")}
        if "review_checkpoint" not in cols:  # migration for existing state databases
            self.conn.execute("ALTER TABLE attempts ADD COLUMN review_checkpoint TEXT")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(supervisor_calls)")}
        if "logical_key" not in cols:  # stable supervisor step identity (op/round/step); NULL for legacy rows
            self.conn.execute("ALTER TABLE supervisor_calls ADD COLUMN logical_key TEXT")

    def close(self) -> None:
        self.conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def supervisor_call(self, pid: str, key: str):
        return self._exec("SELECT * FROM supervisor_calls WHERE project_id=? AND call_key=?", (pid, key)).fetchone()

    def save_supervisor_call(self, pid: str, key: str, worker: str, status: str,
                             result: dict | None = None, ledger_id: int | None = None, *, logical_key: str):
        self._exec("INSERT OR REPLACE INTO supervisor_calls (project_id, call_key, worker, status, result_json, "
                   "ledger_id, updated, logical_key) VALUES (?,?,?,?,?,?,?,?)",
                   (pid, key, worker, status, json.dumps(result) if result is not None else None, ledger_id, utcnow(),
                    logical_key))

    def provider_limit(self, pid: str, worker: str, reason: str):
        self._exec("INSERT OR REPLACE INTO provider_limits VALUES (?,?,?,?)", (pid, worker, utcnow(), reason))

    def clear_provider_limit(self, pid: str, worker: str):
        self._exec("DELETE FROM provider_limits WHERE project_id=? AND worker=?", (pid, worker))

    def provider_limits(self, pid: str):
        return list(self._exec("SELECT * FROM provider_limits WHERE project_id=? ORDER BY worker", (pid,)))

    # ------------------------------------------------------------ projects

    def create_project(self, objective: str, project_id: str | None = None) -> str:
        pid = project_id or f"p-{uuid.uuid4().hex[:8]}"
        now = utcnow()
        self._exec(
            "INSERT INTO projects (id, objective, status, created, updated) VALUES (?,?,?,?,?)",
            (pid, objective, ProjectStatus.CREATED.value, now, now),
        )
        return pid

    def get_project(self, pid: str) -> sqlite3.Row | None:
        return self._exec("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()

    def latest_project(self) -> sqlite3.Row | None:
        return self._exec("SELECT * FROM projects ORDER BY created DESC, rowid DESC LIMIT 1").fetchone()

    def list_projects(self) -> list[sqlite3.Row]:
        return list(self._exec("SELECT * FROM projects ORDER BY created, rowid"))

    def set_project_status(self, pid: str, status: ProjectStatus, reason: str = "") -> None:
        self._exec(
            "UPDATE projects SET status=?, status_reason=?, updated=? WHERE id=?",
            (status.value, reason, utcnow(), pid),
        )

    def save_plan(self, pid: str, plan: Plan) -> None:
        self._exec("UPDATE projects SET plan_json=?, updated=? WHERE id=?", (plan.model_dump_json(), utcnow(), pid))

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group several writes into one atomic SQLite transaction."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def save_plan_with_tasks(self, pid: str, plan: Plan, round_no: int = 1) -> None:
        """Persist plan, initial task rows and round atomically (a crash cannot leave a plan without tasks)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.save_plan(pid, plan)
            for t in plan.tasks:
                self.add_task(pid, t)
            self.set_round(pid, round_no)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def add_round_tasks(self, pid: str, round_no: int, tasks: list[TaskSpec]) -> None:
        """Advance the project round and insert its corrective tasks atomically."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for t in tasks:
                self.add_task(pid, t)
            self.set_round(pid, round_no)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def get_plan(self, pid: str) -> Plan | None:
        row = self.get_project(pid)
        return Plan.model_validate_json(row["plan_json"]) if row and row["plan_json"] else None

    def set_round(self, pid: str, rnd: int) -> None:
        self._exec("UPDATE projects SET round=?, updated=? WHERE id=?", (rnd, utcnow(), pid))

    def save_final(self, pid: str, data: dict) -> None:
        self._exec("UPDATE projects SET final_json=?, updated=? WHERE id=?", (json.dumps(data), utcnow(), pid))

    def request_pause(self, pid: str, value: bool = True) -> None:
        self._exec("UPDATE projects SET pause_requested=? WHERE id=?", (1 if value else 0, pid))

    def pause_requested(self, pid: str) -> bool:
        row = self._exec("SELECT pause_requested FROM projects WHERE id=?", (pid,)).fetchone()
        return bool(row and row[0])

    # ------------------------------------------------------------ tasks

    def add_task(self, pid: str, spec: TaskSpec) -> None:
        seq = self._exec("SELECT COUNT(*) FROM tasks WHERE project_id=?", (pid,)).fetchone()[0]
        self._exec(
            "INSERT OR IGNORE INTO tasks (project_id, id, seq, spec_json, status, implementer, reviewer, updated)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, spec.id, seq, spec.model_dump_json(), TaskStatus.PENDING.value, spec.assignee, spec.reviewer, utcnow()),
        )

    def tasks(self, pid: str) -> list[sqlite3.Row]:
        return list(self._exec("SELECT * FROM tasks WHERE project_id=? ORDER BY seq", (pid,)))

    def task(self, pid: str, tid: str) -> sqlite3.Row:
        row = self._exec("SELECT * FROM tasks WHERE project_id=? AND id=?", (pid, tid)).fetchone()
        if row is None:
            raise KeyError(tid)
        return row

    def update_task(self, pid: str, tid: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated"] = utcnow()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [v.value if hasattr(v, "value") else v for v in fields.values()]
        self._exec(f"UPDATE tasks SET {cols} WHERE project_id=? AND id=?", (*vals, pid, tid))

    # ------------------------------------------------------------ attempts

    def start_attempt(self, pid: str, tid: str, attempt: int, implementer: str, reviewer: str | None, base_sha: str) -> None:
        now = utcnow()
        self._exec(
            "INSERT OR REPLACE INTO attempts (project_id, task_id, attempt, implementer, reviewer, phase, base_sha,"
            " started, updated) VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, tid, attempt, implementer, reviewer, AttemptPhase.STARTED.value, base_sha, now, now),
        )

    def update_attempt(
        self,
        pid: str,
        tid: str,
        attempt: int,
        phase: AttemptPhase | None = None,
        head_sha: str | None = None,
        evidence: TaskEvidence | None = None,
        decision: TaskDecision | None = None,
    ) -> None:
        fields: dict[str, Any] = {"updated": utcnow()}
        if phase is not None:
            fields["phase"] = phase.value
        if head_sha is not None:
            fields["head_sha"] = head_sha
        if evidence is not None:
            fields["evidence_json"] = evidence.model_dump_json()
        if decision is not None:
            fields["decision_json"] = decision.model_dump_json()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(
            f"UPDATE attempts SET {cols} WHERE project_id=? AND task_id=? AND attempt=?",
            (*fields.values(), pid, tid, attempt),
        )

    def save_review_checkpoint(self, pid: str, tid: str, attempt: int, data: dict | None) -> None:
        self._exec("UPDATE attempts SET review_checkpoint=?, updated=? WHERE project_id=? AND task_id=? AND attempt=?",
                   (json.dumps(data) if data is not None else None, utcnow(), pid, tid, attempt))

    def review_checkpoint(self, pid: str, tid: str, attempt: int) -> dict | None:
        row = self._exec("SELECT review_checkpoint FROM attempts WHERE project_id=? AND task_id=? AND attempt=?",
                         (pid, tid, attempt)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def attempt(self, pid: str, tid: str, attempt: int) -> sqlite3.Row | None:
        return self._exec(
            "SELECT * FROM attempts WHERE project_id=? AND task_id=? AND attempt=?", (pid, tid, attempt)
        ).fetchone()

    def attempts(self, pid: str, tid: str | None = None) -> list[sqlite3.Row]:
        if tid is None:
            return list(self._exec("SELECT * FROM attempts WHERE project_id=? ORDER BY started", (pid,)))
        return list(
            self._exec("SELECT * FROM attempts WHERE project_id=? AND task_id=? ORDER BY attempt", (pid, tid))
        )

    # ------------------------------------------------------------ events

    def log_event(self, pid: str | None, kind: str, message: str, data: dict | None = None) -> None:
        self._exec(
            "INSERT INTO events (project_id, ts, kind, message, data_json) VALUES (?,?,?,?,?)",
            (pid, utcnow(), kind, message, json.dumps(data) if data else None),
        )

    def events(self, pid: str, kinds: list[str] | None = None) -> list[sqlite3.Row]:
        rows = list(self._exec("SELECT * FROM events WHERE project_id=? ORDER BY id", (pid,)))
        return [r for r in rows if kinds is None or r["kind"] in kinds]

    # ------------------------------------------------------------ ledger

    def add_ledger(self, pid: str | None, **row: Any) -> None:
        row.setdefault("ts", utcnow())
        cols = ", ".join(["project_id", *row.keys()])
        qs = ", ".join("?" for _ in range(len(row) + 1))
        self._exec(f"INSERT INTO ledger ({cols}) VALUES ({qs})", (pid, *row.values()))

    def ledger_totals(self, pid: str | None = None, billable: bool | None = None) -> dict[str, float]:
        sql = (
            "SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) cost, COALESCE(SUM(input_tokens+output_tokens+"
            "cache_read_tokens+cache_write_tokens),0) tokens FROM ledger WHERE 1=1"
        )
        params: list[Any] = []
        if pid is not None:
            sql += " AND project_id=?"
            params.append(pid)
        if billable is not None:
            sql += " AND billable=?"
            params.append(1 if billable else 0)
        row = self._exec(sql, params).fetchone()
        return {"calls": row["n"], "cost_usd": row["cost"], "tokens": row["tokens"]}

    def ledger_rows(self, pid: str) -> list[sqlite3.Row]:
        return list(self._exec("SELECT * FROM ledger WHERE project_id=? ORDER BY id", (pid,)))

    def count_ledger(self, pid: str, source_prefix: str) -> int:
        return self._exec(
            "SELECT COUNT(*) FROM ledger WHERE project_id=? AND source LIKE ?", (pid, source_prefix + "%")
        ).fetchone()[0]

    # ------------------------------------------------------------ API spend reservations (V8)

    OUTSTANDING = ("reserved", "dispatched", "uncertain")

    def reserve_api(self, pid: str | None, *, rid: str, source: str, model: str, usd: float, tokens: int,
                    owner_pid: int, owner_created: int | None, limit_usd: float, limit_tokens: int,
                    max_calls: int, call_prefix: str = "supervisor") -> dict:
        """Atomically admit a reservation: settled spend + every outstanding reservation + this one must stay
        within the limits. BEGIN IMMEDIATE serialises concurrent reservers (coroutines and processes)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            led = self.conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(input_tokens+output_tokens+cache_read_tokens+"
                "cache_write_tokens),0) FROM ledger WHERE project_id IS ? AND billable=1", (pid,)).fetchone()
            out = self.conn.execute(
                "SELECT COALESCE(SUM(reserved_usd),0), COALESCE(SUM(reserved_tokens),0), COUNT(*) FROM api_reservations "
                "WHERE project_id IS ? AND status IN (?,?,?)", (pid, *self.OUTSTANDING)).fetchone()
            calls = self.conn.execute("SELECT COUNT(*) FROM ledger WHERE project_id IS ? AND source LIKE ?",
                                      (pid, call_prefix + "%")).fetchone()[0] + out[2]
            committed_usd = led[0] + out[0]
            committed_tok = led[1] + out[1]
            snapshot = {"settled_usd": led[0], "outstanding_usd": out[0], "committed_usd": committed_usd,
                        "calls": calls}
            if calls >= max_calls:
                self.conn.execute("ROLLBACK")
                return {"ok": False, "reason": f"supervisor call limit reached ({calls}/{max_calls})", **snapshot}
            if committed_usd + usd > limit_usd:
                self.conn.execute("ROLLBACK")
                return {"ok": False, "reason": (f"reservation ${usd:.4f} would exceed the limit: settled "
                                                f"${led[0]:.4f} + outstanding/uncertain ${out[0]:.4f} "
                                                f"+ ${usd:.4f} > ${limit_usd:.4f}"), **snapshot}
            if committed_tok + tokens > limit_tokens:
                self.conn.execute("ROLLBACK")
                return {"ok": False, "reason": f"token limit: {committed_tok + tokens} > {limit_tokens}", **snapshot}
            now = utcnow()
            self.conn.execute(
                "INSERT INTO api_reservations (id, project_id, source, model, status, reserved_usd, reserved_tokens,"
                " owner_pid, owner_created, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rid, pid, source, model, "reserved", usd, tokens, owner_pid, owner_created, now, now))
            self.conn.execute("COMMIT")
            return {"ok": True, **snapshot, "committed_usd": committed_usd + usd}
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def set_reservation(self, rid: str, status: str, *, expect: tuple[str, ...] | None = None, **fields) -> bool:
        """Transition a reservation; with `expect`, only from those states (returns False otherwise)."""
        cols = {"status": status, "updated": utcnow(), **fields}
        sql = f"UPDATE api_reservations SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?"
        params = [*cols.values(), rid]
        if expect:
            sql += f" AND status IN ({','.join('?' for _ in expect)})"
            params += list(expect)
        return self._exec(sql, params).rowcount == 1

    def settle_reservation(self, rid: str, ledger_row: dict, actual_usd: float, response_id: str | None) -> bool:
        """Record actual usage and close the reservation in ONE transaction (never double counted)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.conn.execute(
                "UPDATE api_reservations SET status='settled', actual_usd=?, response_id=?, updated=? "
                "WHERE id=? AND status IN ('dispatched','uncertain')", (actual_usd, response_id, utcnow(), rid))
            if cur.rowcount != 1:
                self.conn.execute("ROLLBACK")
                return False
            pid = self.conn.execute("SELECT project_id FROM api_reservations WHERE id=?", (rid,)).fetchone()[0]
            row = {"ts": utcnow(), **ledger_row}
            cols = ", ".join(["project_id", *row.keys()])
            self.conn.execute(f"INSERT INTO ledger ({cols}) VALUES ({', '.join('?' for _ in range(len(row) + 1))})",
                              (pid, *row.values()))
            self.conn.execute("COMMIT")
            return True
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def reservation(self, rid: str) -> sqlite3.Row | None:
        return self._exec("SELECT * FROM api_reservations WHERE id=?", (rid,)).fetchone()

    def reservations(self, pid: str | None = None, statuses: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        rows = list(self._exec("SELECT * FROM api_reservations ORDER BY created, rowid"))
        return [r for r in rows if (pid is None or r["project_id"] == pid) and (statuses is None or r["status"] in statuses)]

    def outstanding_usd(self, pid: str | None) -> float:
        return self._exec("SELECT COALESCE(SUM(reserved_usd),0) FROM api_reservations WHERE project_id IS ? AND "
                          "status IN (?,?,?)", (pid, *self.OUTSTANDING)).fetchone()[0]

    # ------------------------------------------------------------ trusted controls

    def control_baseline(self) -> dict[str, str]:
        return {r["path"]: r["sha256"] for r in self._exec("SELECT path, sha256 FROM control_hashes")}

    def set_control_baseline(self, hashes: dict[str, str]) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM control_hashes")
            now = utcnow()
            self.conn.executemany("INSERT INTO control_hashes (path, sha256, trusted) VALUES (?,?,?)",
                                  [(p, h, now) for p, h in hashes.items()])
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------ approvals

    def find_approval(self, pid: str | None, category: str, key: str) -> sqlite3.Row | None:
        return self._exec(
            "SELECT * FROM approvals WHERE project_id IS ? AND category=? AND key=? ORDER BY id DESC LIMIT 1",
            (pid, category, key),
        ).fetchone()

    def add_approval(self, pid: str | None, category: str, key: str, detail: str) -> int:
        cur = self._exec(
            "INSERT INTO approvals (project_id, category, key, detail, status, created) VALUES (?,?,?,?,?,?)",
            (pid, category, key, detail, "pending", utcnow()),
        )
        return int(cur.lastrowid)

    def decide_approval(self, approval_id: int, approved: bool) -> None:
        self._exec(
            "UPDATE approvals SET status=?, decided=? WHERE id=?",
            ("approved" if approved else "denied", utcnow(), approval_id),
        )

    def approvals(self, pid: str | None = None, status: str | None = None) -> list[sqlite3.Row]:
        rows = list(self._exec("SELECT * FROM approvals ORDER BY id"))
        return [r for r in rows if (pid is None or r["project_id"] == pid) and (status is None or r["status"] == status)]
