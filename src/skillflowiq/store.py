"""SQLite persistence: runs, steps, effect ledger, evidence, approvals, tasks and an audit chain.

Every state transition and its audit event commit in the same transaction, so after a crash the
two can never disagree.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .canonical import canonical, digest, mac
from .errors import LeaseHeld, SkillFlowError

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, skill TEXT, skill_version TEXT, contract_json TEXT, inputs_json TEXT,
  mode TEXT, status TEXT, error_json TEXT, corrective_used INTEGER DEFAULT 0,
  cancel_requested INTEGER DEFAULT 0, lease_owner TEXT, lease_until REAL,
  created REAL, updated REAL, receipt_json TEXT);
CREATE TABLE IF NOT EXISTS steps(
  run_id TEXT, step_id TEXT, status TEXT, generation INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0,
  tool TEXT, args_json TEXT, args_hash TEXT, output_ref TEXT, error_json TEXT,
  started_n INTEGER, finished_n INTEGER, PRIMARY KEY(run_id, step_id));
CREATE TABLE IF NOT EXISTS events(
  run_id TEXT, n INTEGER, ts REAL, type TEXT, step_id TEXT, payload_json TEXT, prev TEXT, mac TEXT,
  PRIMARY KEY(run_id, n));
CREATE TABLE IF NOT EXISTS evidence(digest TEXT PRIMARY KEY, body TEXT, created REAL);
CREATE TABLE IF NOT EXISTS effects(
  idem_key TEXT PRIMARY KEY, run_id TEXT, step_id TEXT, tool TEXT, args_hash TEXT, state TEXT,
  output_ref TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS approvals(
  run_id TEXT, step_id TEXT, args_hash TEXT, status TEXT, decided_by TEXT, summary TEXT,
  created REAL, decided REAL, PRIMARY KEY(run_id, step_id, args_hash));
CREATE TABLE IF NOT EXISTS tasks(task_id TEXT PRIMARY KEY, run_id TEXT, created REAL, ttl_ms INTEGER);
"""

TERMINAL = {"completed", "failed", "failed_verification", "cancelled", "indeterminate"}
GLOBAL = "-"


def load_key(state_dir: Path) -> bytes:
    """The audit key is created once with owner-only permissions."""
    path = state_dir / "audit.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(fd, "wb") as fh:
        key = secrets.token_bytes(32)
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    return key


def _proc_start(pid: int) -> str:
    """Process start time, so a recycled pid is not mistaken for a live owner (Linux only)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return "?"


class Store:
    def __init__(self, state_dir: Path | str, *, synchronous: str = "FULL") -> None:
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / "state.db"
        self.key = load_key(self.dir)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(f"PRAGMA synchronous={'FULL' if synchronous == 'FULL' else 'NORMAL'}")
        self.db.executescript(SCHEMA)
        self.owner = f"{socket.gethostname()}|{os.getpid()}|{_proc_start(os.getpid())}|{uuid.uuid4().hex[:8]}"

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self.db.in_transaction:  # nested call joins the outer transaction
            yield self.db
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # -- audit chain -------------------------------------------------------------------------
    def event(self, run_id: str, type_: str, payload: dict[str, Any] | None = None, step_id: str = "") -> int:
        with self.tx() as db:
            last = db.execute("SELECT n, mac FROM events WHERE run_id=? ORDER BY n DESC LIMIT 1", (run_id,)).fetchone()
            n, prev = (last["n"] + 1, last["mac"]) if last else (1, "")
            body, ts = canonical(payload or {}), time.time()
            code = mac(self.key, run_id, str(n), repr(ts), type_, step_id, body, prev)
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?)", (run_id, n, ts, type_, step_id, body, prev, code))
            return n

    def events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY n", (run_id,))
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    # -- evidence ----------------------------------------------------------------------------
    def put_evidence(self, value: Any) -> str:
        """Content-addressed. REPLACE rather than IGNORE, so recomputing a value repairs a damaged row."""
        ref = digest(value)
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO evidence VALUES(?,?,?)", (ref, canonical(value), time.time()))
        return ref

    def get_evidence(self, ref: str) -> Any:
        row = self.db.execute("SELECT body FROM evidence WHERE digest=?", (ref,)).fetchone()
        if row is None:
            raise SkillFlowError(f"evidence {ref[:12]} is missing")
        return json.loads(row["body"])

    # -- runs --------------------------------------------------------------------------------
    def create_run(self, skill: str, version: str, contract: dict[str, Any], inputs: dict[str, Any],
                   mode: str, meta: dict[str, Any]) -> str:
        run_id = "run_" + uuid.uuid4().hex[:16]
        now = time.time()
        with self.tx() as db:
            db.execute(
                "INSERT INTO runs(run_id,skill,skill_version,contract_json,inputs_json,mode,status,created,updated)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (run_id, skill, version, canonical(contract), canonical(inputs), mode, "pending", now, now))
            for step in contract["steps"]:
                db.execute("INSERT INTO steps(run_id,step_id,status) VALUES(?,?,'pending')", (run_id, step["id"]))
            self.event(run_id, "run.created", {
                "skill": skill, "version": version, "mode": mode,
                "contract_digest": digest(contract), "inputs_digest": digest(inputs), **meta})
        return run_id

    def run(self, run_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise SkillFlowError(f"unknown run {run_id!r}")
        return dict(row)

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        q = "SELECT run_id,skill,status,mode,created,updated FROM runs ORDER BY created DESC LIMIT ?"
        return [dict(r) for r in self.db.execute(q, (limit,))]

    def set_run(self, run_id: str, status: str, *, error: dict[str, Any] | None = None,
                receipt: dict[str, Any] | None = None) -> None:
        with self.tx() as db:
            previous = self.run(run_id)["status"]
            if previous in TERMINAL:
                raise SkillFlowError(f"run is already {previous}")
            db.execute("UPDATE runs SET status=?, error_json=?, receipt_json=COALESCE(?,receipt_json), updated=?"
                       " WHERE run_id=?",
                       (status, canonical(error) if error else None, canonical(receipt) if receipt else None,
                        time.time(), run_id))
            self.event(run_id, "run.status", {"from": previous, "to": status, "error": error})

    def use_corrective(self, run_id: str) -> int:
        with self.tx() as db:
            db.execute("UPDATE runs SET corrective_used=corrective_used+1 WHERE run_id=?", (run_id,))
            return int(self.run(run_id)["corrective_used"])

    def request_cancel(self, run_id: str, by: str) -> None:
        with self.tx() as db:
            if self.run(run_id)["status"] in TERMINAL:
                return
            db.execute("UPDATE runs SET cancel_requested=1 WHERE run_id=?", (run_id,))
            self.event(run_id, "run.cancel_requested", {"by": by})

    # -- lease: one live executor per run ----------------------------------------------------
    def acquire(self, run_id: str, ttl: float = 30.0) -> bool:
        """Take the run lease. Returns True when it was taken over from a dead owner."""
        now = time.time()
        with self.tx() as db:
            row = self.run(run_id)
            owner, stolen = row["lease_owner"], False
            if owner and owner != self.owner:
                if row["lease_until"] > now and not self._owner_dead(owner):
                    raise LeaseHeld(f"run {run_id} is being executed by another process")
                stolen = True
            db.execute("UPDATE runs SET lease_owner=?, lease_until=? WHERE run_id=?", (self.owner, now + ttl, run_id))
            if stolen:
                self.event(run_id, "run.lease_takeover", {"from": owner})
            return stolen

    def renew(self, run_id: str, ttl: float = 30.0) -> bool:
        """Extend the lease. False means another process took it, so this one must stop."""
        cur = self.db.execute("UPDATE runs SET lease_until=? WHERE run_id=? AND lease_owner=?",
                              (time.time() + ttl, run_id, self.owner))
        return cur.rowcount == 1

    def release(self, run_id: str) -> None:
        self.db.execute("UPDATE runs SET lease_owner=NULL, lease_until=NULL WHERE run_id=? AND lease_owner=?",
                        (run_id, self.owner))

    @staticmethod
    def _owner_dead(owner: str) -> bool:
        host, pid, start, _ = owner.split("|")
        if host != socket.gethostname():
            return False
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return start != "?" and _proc_start(int(pid)) != start

    # -- steps -------------------------------------------------------------------------------
    def steps(self, run_id: str) -> dict[str, dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM steps WHERE run_id=?", (run_id,))
        return {r["step_id"]: dict(r) for r in rows}

    def step_start(self, run_id: str, step_id: str, tool: str, args: dict[str, Any]) -> str:
        args_hash = digest(args)
        with self.tx() as db:
            n = self.event(run_id, "step.started", {"tool": tool, "args_hash": args_hash}, step_id)
            db.execute("UPDATE steps SET status='running', tool=?, args_json=?, args_hash=?, started_n=?,"
                       " attempts=attempts+1, error_json=NULL WHERE run_id=? AND step_id=?",
                       (tool, canonical(args), args_hash, n, run_id, step_id))
        return args_hash

    def step_succeed(self, run_id: str, step_id: str, output: Any, *, idem_key: str | None = None,
                     how: str = "executed") -> None:
        with self.tx() as db:
            ref = self.put_evidence(output)
            row = db.execute("SELECT args_hash FROM steps WHERE run_id=? AND step_id=?", (run_id, step_id)).fetchone()
            if idem_key:
                db.execute("UPDATE effects SET state='committed', output_ref=?, updated=? WHERE idem_key=?",
                           (ref, time.time(), idem_key))
            n = self.event(run_id, "step.succeeded",
                           {"output_ref": ref, "args_hash": row["args_hash"], "how": how}, step_id)
            db.execute("UPDATE steps SET status='succeeded', output_ref=?, finished_n=? WHERE run_id=? AND step_id=?",
                       (ref, n, run_id, step_id))

    def step_status(self, run_id: str, step_id: str, status: str, error: dict[str, Any] | None = None) -> None:
        with self.tx() as db:
            self.event(run_id, f"step.{status}", {"error": error}, step_id)
            db.execute("UPDATE steps SET status=?, error_json=? WHERE run_id=? AND step_id=?",
                       (status, canonical(error) if error else None, run_id, step_id))

    def step_invalidate(self, run_id: str, step_id: str, reason: str) -> None:
        with self.tx() as db:
            self.event(run_id, "step.invalidated", {"reason": reason}, step_id)
            db.execute("UPDATE steps SET status='pending', generation=generation+1, output_ref=NULL, args_json=NULL,"
                       " args_hash=NULL, started_n=NULL, finished_n=NULL WHERE run_id=? AND step_id=?",
                       (run_id, step_id))

    def outputs(self, run_id: str) -> dict[str, Any]:
        return {sid: self.get_evidence(s["output_ref"]) for sid, s in self.steps(run_id).items()
                if s["status"] == "succeeded" and s["output_ref"]}

    # -- effect ledger (write-ahead intent) --------------------------------------------------
    def effect_intent(self, idem_key: str, run_id: str, step_id: str, tool: str, args_hash: str) -> dict[str, Any]:
        """Durably record the intent before the call. Returns the ledger row, new or existing."""
        now = time.time()
        with self.tx() as db:
            cur = db.execute("INSERT OR IGNORE INTO effects VALUES(?,?,?,?,?,?,?,?,?)",
                             (idem_key, run_id, step_id, tool, args_hash, "intent", None, now, now))
            if cur.rowcount:
                self.event(run_id, "effect.intent", {"idem_key": idem_key, "tool": tool}, step_id)
            return {**dict(db.execute("SELECT * FROM effects WHERE idem_key=?", (idem_key,)).fetchone()),
                    "is_new": bool(cur.rowcount)}

    def effects(self, run_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM effects WHERE run_id=?", (run_id,))]

    # -- approvals: bound to the exact arguments ---------------------------------------------
    def approval_status(self, run_id: str, step_id: str, args_hash: str) -> str | None:
        row = self.db.execute("SELECT status FROM approvals WHERE run_id=? AND step_id=? AND args_hash=?",
                              (run_id, step_id, args_hash)).fetchone()
        return row["status"] if row else None

    def request_approval(self, run_id: str, step_id: str, args_hash: str, summary: str) -> None:
        with self.tx() as db:
            cur = db.execute("INSERT OR IGNORE INTO approvals VALUES(?,?,?,?,?,?,?,?)",
                             (run_id, step_id, args_hash, "pending", None, summary, time.time(), None))
            if cur.rowcount:
                self.event(run_id, "approval.requested", {"args_hash": args_hash}, step_id)

    def pending_approvals(self, run_id: str | None = None) -> list[dict[str, Any]]:
        q, p = "SELECT * FROM approvals WHERE status='pending'", ()
        if run_id:
            q, p = q + " AND run_id=?", (run_id,)
        return [dict(r) for r in self.db.execute(q, p)]

    def decide_approval(self, run_id: str, step_id: str, args_hash: str, approve: bool, by: str) -> None:
        status = "approved" if approve else "rejected"
        with self.tx() as db:
            cur = db.execute("UPDATE approvals SET status=?, decided_by=?, decided=? WHERE run_id=? AND step_id=?"
                             " AND args_hash=? AND status='pending'",
                             (status, by, time.time(), run_id, step_id, args_hash))
            if cur.rowcount != 1:
                raise SkillFlowError("no pending approval matches that run, step and argument hash")
            self.event(run_id, f"approval.{status}", {"args_hash": args_hash, "by": by}, step_id)

    # -- MCP Tasks ---------------------------------------------------------------------------
    def create_task(self, run_id: str, ttl_ms: int | None) -> str:
        task_id = str(uuid.uuid4())  # 122 random bits: the id is the only handle, so it must be unguessable
        self.db.execute("INSERT INTO tasks VALUES(?,?,?,?)", (task_id, run_id, time.time(), ttl_ms))
        return task_id

    def task(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return dict(row) if row else None
