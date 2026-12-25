"""Garcar Mission Control: durable, single-node, non-executing agent workflow ledger.

All business state transitions are atomic SQLite transactions. Only allowlisted
INTERNAL advisory tasks are supported; no adapter here can contact customers,
transfer funds, call a third party, or mutate production. No tenant-facing auth
is provided by this module; the HTTP adapter enforces operator/worker gates.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from uuid import uuid4

TENANT = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
KEY = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")
SHA = re.compile(r"^[a-f0-9]{64}$")
CAPABILITIES = frozenset({"ANALYZE_EVIDENCE", "PREPARE_UNSENT_DRAFT", "REVIEW_SCOPE", "CHECK_POLICY"})
TERMINAL = frozenset({"SUCCEEDED", "FAILED", "REJECTED", "REVIEW_REQUIRED"})
EMPTY_HASH = "0" * 64

DDL = """
CREATE TABLE IF NOT EXISTS missions (
 id TEXT PRIMARY KEY,
 tenant TEXT NOT NULL,
 idempotency_key TEXT NOT NULL,
 input_sha256 TEXT NOT NULL,
 objective TEXT NOT NULL,
 evidence_sha256 TEXT NOT NULL,
 created_at TEXT NOT NULL,
 UNIQUE(tenant, idempotency_key)
);
CREATE TABLE IF NOT EXISTS steps (
 id TEXT PRIMARY KEY,
 tenant TEXT NOT NULL,
 mission_id TEXT NOT NULL REFERENCES missions(id),
 action_key TEXT NOT NULL,
 capability TEXT NOT NULL,
 input_sha256 TEXT NOT NULL,
 status TEXT NOT NULL CHECK (status IN (
  'WAITING_APPROVAL','READY','RUNNING','SUCCEEDED','FAILED','REJECTED','REVIEW_REQUIRED')),
 created_at TEXT NOT NULL,
 decided_at TEXT,
 attempts INTEGER NOT NULL DEFAULT 0,
 lease_token_hash TEXT,
 lease_expires_at TEXT,
 result_sha256 TEXT,
 UNIQUE(tenant, mission_id, action_key)
);
CREATE INDEX IF NOT EXISTS idx_steps_tenant_status ON steps(tenant, status);
CREATE TABLE IF NOT EXISTS mission_events (
 event_id TEXT PRIMARY KEY,
 tenant TEXT NOT NULL,
 mission_id TEXT NOT NULL REFERENCES missions(id),
 seq INTEGER NOT NULL,
 kind TEXT NOT NULL,
 recorded_at TEXT NOT NULL,
 payload TEXT NOT NULL,
 prev_hash TEXT NOT NULL,
 event_hash TEXT NOT NULL,
 UNIQUE(tenant, mission_id, seq)
);
"""


TENANT_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenant_runtime (
 tenant TEXT PRIMARY KEY,
 suspended INTEGER NOT NULL DEFAULT 0 CHECK(suspended IN (0,1)),
 revision INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL,
 reason_sha256 TEXT NOT NULL,
 event_count INTEGER NOT NULL DEFAULT 0,
 last_hash TEXT NOT NULL DEFAULT '0000000000000000000000000000000000000000000000000000000000000000'
);
CREATE TABLE IF NOT EXISTS tenant_events (
 tenant TEXT NOT NULL,
 seq INTEGER NOT NULL,
 kind TEXT NOT NULL,
 recorded_at TEXT NOT NULL,
 payload TEXT NOT NULL,
 prev_hash TEXT NOT NULL,
 event_hash TEXT NOT NULL,
 PRIMARY KEY(tenant, seq),
 FOREIGN KEY (tenant) REFERENCES tenant_runtime(tenant)
);
"""
MAX_PENDING_STEPS = 500



class MissionError(ValueError):
    pass


class MissionConflict(MissionError):
    pass


class MissionDenied(MissionError):
    pass


def _canonical(data: dict) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(data: dict) -> str:
    return hashlib.sha256(_canonical(data).encode()).hexdigest()


def _valid_sha(digest: str) -> bool:
    return isinstance(digest, str) and bool(SHA.fullmatch(digest))


def _utc(now: datetime | None = None) -> datetime:
    result = now or datetime.now(timezone.utc)
    if result.tzinfo is None or result.utcoffset() is None:
        raise MissionError("timezone_aware_clock_required")
    return result.astimezone(timezone.utc)


def _iso(now: datetime | None = None) -> str:
    return _utc(now).isoformat(timespec="microseconds")


def _validate_tenant(tenant: str) -> None:
    if not isinstance(tenant, str) or not TENANT.fullmatch(tenant):
        raise MissionError("invalid_tenant")


def _validate_key(key: str) -> None:
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise MissionError("invalid_idempotency_key")


class MissionControl:
    def __init__(self, db_path: Path | str):
        self.path = Path(db_path).expanduser()
        if not self.path.is_absolute():
            raise MissionError("absolute_database_path_required")
        if self.path.is_symlink():
            raise MissionError("database_symlink_forbidden")
        self.path = self.path.resolve(strict=False)

    def bootstrap(self) -> None:
        """Explicit one-time initialization; never silently resets a ledger."""
        if self.path.exists():
            raise MissionConflict("database_already_exists")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and self.path.parent.stat().st_mode & 0o077:
            raise MissionDenied("private_database_directory_required")
        if any((parent / ".git").exists() for parent in self.path.parents):
            raise MissionDenied("database_inside_git_checkout")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(self.path, flags, 0o600)
        os.close(fd)
        try:
            with self._tx() as db:
                db.executescript(DDL + TENANT_SCHEMA)
        except BaseException:
            self.path.unlink(missing_ok=True)
            raise

    def _connect(self) -> sqlite3.Connection:
        if not self.path.is_file() or self.path.is_symlink():
            raise MissionDenied("database_not_provisioned")
        if os.name == "posix" and (self.path.stat().st_mode & 0o077 or self.path.parent.stat().st_mode & 0o077):
            raise MissionDenied("database_permissions_unsafe")
        # mode=rw prevents an accidental empty DB if the operator moved state.
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=7,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=7000")
        return db

    @contextmanager
    def _tx(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def migrate_runtime_schema(self) -> dict:
        """Explicit, idempotent v2 migration. Existing tenants start SUSPENDED.

        Run only on the owner-operated private DB after taking a verified
        backup. Never silently upgrade or resume a previously active tenant.
        """
        with self._tx() as db:
            for statement in TENANT_SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            existing = [r[0] for r in db.execute("SELECT DISTINCT tenant FROM missions")]
            created = 0
            for tenant in existing:
                cursor = db.execute("""INSERT OR IGNORE INTO tenant_runtime
                    (tenant,suspended,updated_at,reason_sha256)
                    VALUES (?,1,?,?)""", (tenant, _iso(),hashlib.sha256(b"migration_hard_stop").hexdigest()))
                if cursor.rowcount:
                    created += 1
                    running=[dict(r) for r in db.execute("""SELECT id,mission_id FROM steps
                        WHERE tenant=? AND status='RUNNING'""",(tenant,))]
                    db.execute("""UPDATE steps SET status='REJECTED',
                        lease_token_hash=NULL,lease_expires_at=NULL
                        WHERE tenant=? AND status='RUNNING'""",(tenant,))
                    for item in running:
                        self._event(db,tenant,item["mission_id"],"STEP_REVOKED_BY_V2_MIGRATION",
                                    {"step_id":item["id"]})
                    self._tenant_event(db, tenant, "TENANT_MIGRATED_SUSPENDED",
                                       {"existing_missions": True,"revoked_leases":len(running)})
            return {"schema": "v2", "tenants_newly_suspended": created,
                    "existing_tenants_seen": len(existing)}

    @staticmethod
    def _tenant_event(db: sqlite3.Connection, tenant: str, kind: str,
                      payload: dict, now: datetime | None = None) -> None:
        current = db.execute("SELECT event_count,last_hash FROM tenant_runtime WHERE tenant=?", (tenant,)).fetchone()
        if current is None:
            raise MissionDenied("tenant_not_provisioned")
        count = current["event_count"]
        prev = current["last_hash"]
        actual = db.execute("SELECT event_hash FROM tenant_events WHERE tenant=? ORDER BY seq DESC LIMIT 1",(tenant,)).fetchone()
        if (count == 0 and actual is not None) or (count > 0 and (actual is None or actual[0] != prev)):
            raise MissionDenied("tenant_event_history_integrity_failure")
        entry = {"tenant": tenant,"seq":count+1,"kind":kind,"recorded_at":_iso(now),
                 "payload":payload,"prev_hash":prev}
        digest = _digest(entry)
        db.execute("""INSERT INTO tenant_events(tenant,seq,kind,recorded_at,payload,prev_hash,event_hash)
                      VALUES (?,?,?,?,?,?,?)""",(tenant,count+1,kind,entry["recorded_at"],_canonical(payload),prev,digest))
        db.execute("UPDATE tenant_runtime SET event_count=?,last_hash=? WHERE tenant=?",(count+1,digest,tenant))

    @staticmethod
    def _tenant_active_locked(db: sqlite3.Connection, tenant: str) -> None:
        row = db.execute("SELECT suspended,event_count,last_hash FROM tenant_runtime WHERE tenant=?",(tenant,)).fetchone()
        if row is None:
            raise MissionDenied("tenant_runtime_not_provisioned")
        tip = db.execute("""SELECT seq,event_hash FROM tenant_events WHERE tenant=?
                             ORDER BY seq DESC LIMIT 1""",(tenant,)).fetchone()
        if ((row["event_count"]==0 and (tip is not None or row["last_hash"]!=EMPTY_HASH)) or
            (row["event_count"]>0 and (tip is None or tip["seq"]!=row["event_count"] or
                                         not hmac.compare_digest(tip["event_hash"],row["last_hash"])))):
            raise MissionDenied("tenant_control_audit_unverified")
        if row["suspended"]:
            raise MissionDenied("tenant_execution_suspended")

    def tenant_status(self, *, tenant: str) -> dict:
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            row = db.execute("""SELECT suspended,revision,event_count,last_hash,updated_at
                                FROM tenant_runtime WHERE tenant=?""",(tenant,)).fetchone()
            if row is None:
                raise MissionDenied("tenant_runtime_not_provisioned")
            return {"tenant":tenant,"execution_suspended":bool(row["suspended"]),
                    "revision":row["revision"],"event_count":row["event_count"],
                    "last_hash":row["last_hash"],"updated_at":row["updated_at"],
                    "external_execution_enabled":False}

    def tenant_timeline(self, *, tenant: str) -> dict:
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            row = db.execute("SELECT event_count,last_hash FROM tenant_runtime WHERE tenant=?",(tenant,)).fetchone()
            if row is None:
                raise MissionDenied("tenant_runtime_not_provisioned")
            entries=[dict(v) for v in db.execute("""SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                    FROM tenant_events WHERE tenant=? ORDER BY seq""",(tenant,))]
        prev=EMPTY_HASH
        verified=True
        for idx,e in enumerate(entries,1):
            try:
                payload=json.loads(e["payload"])
                check=_digest({"tenant":tenant,"seq":e["seq"],"kind":e["kind"],
                    "recorded_at":e["recorded_at"],"payload":payload,"prev_hash":e["prev_hash"]})
            except (ValueError,TypeError):
                verified=False
                break
            if idx!=e["seq"] or e["prev_hash"]!=prev or e["event_hash"]!=check:
                verified=False
                break
            prev=check
        if len(entries)!=row["event_count"] or prev!=row["last_hash"]:
            verified=False
        return {"tenant":tenant,"verified":verified,"event_count":len(entries),
                "last_hash":prev if verified else None}

    def set_tenant_suspension(self, *, tenant: str, suspended: bool, reason: str,
                              now: datetime | None = None) -> dict:
        """Operator-only atomic stop/resume. Stop revokes ALL running leases."""
        _validate_tenant(tenant)
        if type(suspended) is not bool or not isinstance(reason,str) or not 8<=len(reason.strip())<=240:
            raise MissionError("invalid_tenant_control_decision")
        t=_utc(now)
        with self._tx() as db:
            row=db.execute("SELECT suspended,revision FROM tenant_runtime WHERE tenant=?",(tenant,)).fetchone()
            if row is None:
                raise MissionDenied("tenant_runtime_not_provisioned")
            if bool(row["suspended"])==suspended:
                return {"tenant":tenant,"execution_suspended":suspended,"revoked_leases":0,
                        "revision":row["revision"],"duplicate":True}
            # Every suspended transition and revocation is in one serialized DB TX.
            db.execute("""UPDATE tenant_runtime SET suspended=?,revision=revision+1,
                updated_at=?,reason_sha256=? WHERE tenant=?""",(int(suspended),_iso(t),
                hashlib.sha256(reason.strip().encode()).hexdigest(),tenant))
            affected=[]
            if suspended:
                affected=[dict(r) for r in db.execute("SELECT id,mission_id FROM steps WHERE tenant=? AND status='RUNNING'",(tenant,))]
                db.execute("""UPDATE steps SET status='REJECTED',lease_token_hash=NULL,lease_expires_at=NULL
                    WHERE tenant=? AND status='RUNNING'""",(tenant,))
                for item in affected:
                    self._event(db,tenant,item["mission_id"],"STEP_REVOKED_BY_TENANT_STOP",
                                {"step_id":item["id"]},now=t)
            self._tenant_event(db,tenant,"TENANT_SUSPENDED" if suspended else "TENANT_RESUMED",
                               {"revoked_leases":len(affected),"reason_sha256":hashlib.sha256(reason.strip().encode()).hexdigest()},now=t)
            return {"tenant":tenant,"execution_suspended":suspended,
                    "revoked_leases":len(affected),"revision":row["revision"]+1,"duplicate":False}

    @staticmethod
    def _event(db: sqlite3.Connection, tenant: str, mission_id: str, kind: str,
               payload: dict, *, now: datetime | None = None) -> None:
        current = db.execute("""SELECT seq,event_hash FROM mission_events
            WHERE tenant=? AND mission_id=? ORDER BY seq DESC LIMIT 1""",
                             (tenant, mission_id)).fetchone()
        seq = current["seq"] + 1 if current else 1
        prev = current["event_hash"] if current else EMPTY_HASH
        recorded_at = _iso(now)
        event = {"tenant": tenant, "mission_id": mission_id, "seq": seq,
                 "kind": kind, "recorded_at": recorded_at,
                 "payload": payload, "prev_hash": prev}
        digest = _digest(event)
        db.execute("""INSERT INTO mission_events
           (event_id,tenant,mission_id,seq,kind,recorded_at,payload,prev_hash,event_hash)
           VALUES(?,?,?,?,?,?,?,?,?)""",
           ("evt_" + uuid4().hex, tenant, mission_id, seq, kind, recorded_at,
            _canonical(payload), prev, digest))

    @staticmethod
    def _mission(db: sqlite3.Connection, tenant: str, mission_id: str):
        row = db.execute("SELECT * FROM missions WHERE tenant=? AND id=?",
                         (tenant, mission_id)).fetchone()
        if row is None:
            raise MissionDenied("mission_not_found_in_tenant")
        return row

    @staticmethod
    def _step(db: sqlite3.Connection, tenant: str, step_id: str):
        row = db.execute("SELECT * FROM steps WHERE tenant=? AND id=?",
                         (tenant, step_id)).fetchone()
        if row is None:
            raise MissionDenied("step_not_found_in_tenant")
        return row

    def create_mission(self, *, tenant: str, idempotency_key: str, objective: str,
                       evidence_sha256: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(idempotency_key)
        if not isinstance(objective, str) or not 8 <= len(objective.strip()) <= 500:
            raise MissionError("invalid_objective")
        if not _valid_sha(evidence_sha256):
            raise MissionError("invalid_source_evidence_digest")
        objective = objective.strip()
        incoming = _digest({"objective": objective, "evidence_sha256": evidence_sha256})
        with self._tx() as db:
            db.execute("""INSERT OR IGNORE INTO tenant_runtime(tenant,suspended,updated_at,reason_sha256)
                          VALUES (?,0,?,?)""",(tenant,_iso(now),EMPTY_HASH))
            row = db.execute("SELECT * FROM missions WHERE tenant=? AND idempotency_key=?",
                             (tenant, idempotency_key)).fetchone()
            if row:
                if not hmac.compare_digest(row["input_sha256"], incoming):
                    raise MissionConflict("mission_idempotency_conflict")
                return {"mission_id": row["id"], "duplicate": True, "status": "OPEN"}
            mission_id = "mis_" + uuid4().hex
            db.execute("""INSERT INTO missions
              (id,tenant,idempotency_key,input_sha256,objective,evidence_sha256,created_at)
              VALUES (?,?,?,?,?,?,?)""",
              (mission_id,tenant,idempotency_key,incoming,objective,evidence_sha256,_iso(now)))
            self._event(db, tenant, mission_id, "MISSION_CREATED",
                        {"evidence_sha256": evidence_sha256, "objective_sha256": hashlib.sha256(objective.encode()).hexdigest()},now=now)
            return {"mission_id": mission_id, "duplicate": False, "status": "OPEN"}

    def propose(self, *, tenant: str, mission_id: str, action_key: str,
                capability: str, input_sha256: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(action_key)
        if capability not in CAPABILITIES:
            raise MissionDenied("capability_not_registered_or_external_effect")
        if not _valid_sha(input_sha256):
            raise MissionError("invalid_action_evidence_digest")
        with self._tx() as db:
            self._mission(db,tenant,mission_id)
            row = db.execute("""SELECT * FROM steps WHERE tenant=? AND mission_id=? AND action_key=?""",
                             (tenant,mission_id,action_key)).fetchone()
            if row:
                if row["capability"] != capability or not hmac.compare_digest(row["input_sha256"],input_sha256):
                    raise MissionConflict("action_idempotency_conflict")
                return {"step_id":row["id"], "status":row["status"], "duplicate":True}
            count=db.execute("""SELECT COUNT(*) FROM steps WHERE tenant=? AND status IN
                    ('WAITING_APPROVAL','READY','RUNNING')""",(tenant,)).fetchone()[0]
            if count >= MAX_PENDING_STEPS:
                raise MissionDenied("tenant_pending_step_quota_exhausted")
            sid = "stp_" + uuid4().hex
            db.execute("""INSERT INTO steps(id,tenant,mission_id,action_key,capability,input_sha256,status,created_at)
                   VALUES(?,?,?,?,?,?,'WAITING_APPROVAL',?)""",
                   (sid,tenant,mission_id,action_key,capability,input_sha256,_iso(now)))
            self._event(db,tenant,mission_id,"STEP_PROPOSED",
                        {"step_id":sid,"capability":capability,"input_sha256":input_sha256},now=now)
            return {"step_id":sid,"status":"WAITING_APPROVAL","duplicate":False}

    def decide(self, *, tenant: str, step_id: str, approve: bool,
               decision_note: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if type(approve) is not bool or not isinstance(decision_note,str) or not 8 <= len(decision_note.strip()) <= 240:
            raise MissionError("invalid_operator_decision")
        with self._tx() as db:
            step = self._step(db,tenant,step_id)
            if step["status"] != "WAITING_APPROVAL":
                raise MissionConflict("decision_requires_waiting_step")
            status = "READY" if approve else "REJECTED"
            db.execute("UPDATE steps SET status=?, decided_at=? WHERE id=? AND tenant=?",
                       (status,_iso(now),step_id,tenant))
            self._event(db,tenant,step["mission_id"],"STEP_APPROVED" if approve else "STEP_REJECTED",
                        {"step_id":step_id,"decision_note_sha256":hashlib.sha256(decision_note.strip().encode()).hexdigest()},now=now)
            return {"step_id":step_id,"status":status}

    def lease(self, *, tenant: str, step_id: str, worker_id: str,
              seconds: int = 60, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(worker_id)
        if type(seconds) is not int or not 10 <= seconds <= 300:
            raise MissionError("invalid_lease_duration")
        t = _utc(now)
        self._require_execution_enabled()
        with self._tx() as db:
            step = self._step(db,tenant,step_id)
            return self._lease_locked(db, tenant=tenant, step=step,
                                      worker_id=worker_id, seconds=seconds, now=t)

    @staticmethod
    def _lease_locked(db: sqlite3.Connection, *, tenant: str, step: sqlite3.Row,
                      worker_id: str, seconds: int, now: datetime) -> dict:
        t = now
        step_id = step["id"]
        MissionControl._tenant_active_locked(db,tenant)
        if step["status"] == "RUNNING":
            if not step["lease_expires_at"] or datetime.fromisoformat(step["lease_expires_at"]) > t:
                raise MissionConflict("step_lease_active")
        elif step["status"] != "READY":
            raise MissionConflict("step_not_ready")
        if step["attempts"] >= 3:
            db.execute("UPDATE steps SET status='REVIEW_REQUIRED',lease_token_hash=NULL,lease_expires_at=NULL WHERE id=?",(step_id,))
            MissionControl._event(db,tenant,step["mission_id"],"STEP_REVIEW_REQUIRED",{"step_id":step_id},now=t)
            return {"step_id":step_id,"status":"REVIEW_REQUIRED","lease_token":None}
        token = secrets.token_urlsafe(32)
        expires = t+timedelta(seconds=seconds)
        db.execute("""UPDATE steps SET status='RUNNING',attempts=attempts+1,
             lease_token_hash=?,lease_expires_at=? WHERE id=? AND tenant=?""",
             (hashlib.sha256(token.encode()).hexdigest(),_iso(expires),step_id,tenant))
        MissionControl._event(db,tenant,step["mission_id"],"STEP_LEASED",
                    {"step_id":step_id,"worker_id_sha256":hashlib.sha256(worker_id.encode()).hexdigest(),"attempt":step["attempts"]+1},now=t)
        return {"step_id":step_id,"status":"RUNNING","lease_token":token,"expires_at":_iso(expires)}

    @staticmethod
    def _require_execution_enabled() -> None:
        """Persistent, independent operator kill marker blocks ALL new leases."""
        configured = os.environ.get("GARCAR_MISSION_KILL_FILE", "")
        if not configured:
            return
        path = Path(configured)
        if not path.is_absolute() or path.is_symlink():
            raise MissionDenied("execution_kill_configuration_invalid")
        if path.exists():
            raise MissionDenied("execution_suspended_by_operator")

    def claim_next(self, *, tenant: str, worker_id: str, seconds: int = 60,
                   capability: str | None = None, now: datetime | None = None) -> dict:
        """Atomically claim one approved READY advisory action, or return empty.

        This method deliberately does not auto-retry an expired RUNNING job:
        those require deliberate review or a specific explicit lease attempt.
        """
        _validate_tenant(tenant)
        _validate_key(worker_id)
        if type(seconds) is not int or not 10 <= seconds <= 300:
            raise MissionError("invalid_lease_duration")
        if capability is not None and capability not in CAPABILITIES:
            raise MissionDenied("capability_not_registered_or_external_effect")
        self._require_execution_enabled()
        t = _utc(now)
        with self._tx() as db:
            sql = "SELECT * FROM steps WHERE tenant=? AND status='READY' AND attempts<3"
            params: list = [tenant]
            if capability is not None:
                sql += " AND capability=?"
                params.append(capability)
            sql += " ORDER BY created_at,id LIMIT 1"
            step = db.execute(sql, params).fetchone()
            if step is None:
                return {"status": "EMPTY", "step_id": None, "lease_token": None}
            return self._lease_locked(db, tenant=tenant, step=step,
                                      worker_id=worker_id, seconds=seconds, now=t)

    def cancel(self, *, tenant: str, step_id: str, reason: str,
               now: datetime | None = None) -> dict:
        """Operator emergency invalidation of pending/running internal work.

        Reuses REJECTED in the existing on-disk status enum for compatibility
        with databases created by the original Mission Control release.
        """
        _validate_tenant(tenant)
        if not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240:
            raise MissionError("invalid_cancellation_reason")
        with self._tx() as db:
            step = self._step(db, tenant, step_id)
            if step["status"] not in {"WAITING_APPROVAL", "READY", "RUNNING"}:
                raise MissionConflict("cannot_cancel_terminal_step")
            db.execute("""UPDATE steps SET status='REJECTED',
                lease_token_hash=NULL,lease_expires_at=NULL
                WHERE id=? AND tenant=?""", (step_id, tenant))
            self._event(db, tenant, step["mission_id"], "STEP_CANCELLED",
                        {"step_id": step_id, "reason_sha256":
                         hashlib.sha256(reason.strip().encode()).hexdigest()},now=now)
            return {"step_id": step_id, "status": "REJECTED", "cancelled": True}

    def list_steps(self, *, tenant: str, status: str | None = None,
                   limit: int = 25, offset: int = 0) -> dict:
        """Tenant-scoped operational queue; avoids buyer data and lease tokens."""
        _validate_tenant(tenant)
        allowed = {"WAITING_APPROVAL", "READY", "RUNNING", "SUCCEEDED", "FAILED", "REJECTED", "REVIEW_REQUIRED"}
        if status is not None and status not in allowed:
            raise MissionError("invalid_status_filter")
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 10000:
            raise MissionError("invalid_pagination")
        with closing(self._connect()) as db:
            statement = "SELECT id,mission_id,capability,status,attempts,created_at FROM steps WHERE tenant=?"
            params: list = [tenant]
            if status is not None:
                statement += " AND status=?"
                params.append(status)
            statement += " ORDER BY created_at,id LIMIT ? OFFSET ?"
            rows = db.execute(statement, (*params, limit+1, offset)).fetchall()
            return {"tenant": tenant, "steps": [dict(v) for v in rows[:limit]],
                    "next_offset": offset+limit if len(rows)>limit else None}

    def metrics(self, *, tenant: str) -> dict:
        """Private, non-PII operational aggregate. Not business revenue."""
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            missions = db.execute("SELECT COUNT(*) FROM missions WHERE tenant=?",(tenant,)).fetchone()[0]
            statuses = {r["status"]:r["n"] for r in db.execute(
                "SELECT status,COUNT(*) n FROM steps WHERE tenant=? GROUP BY status",(tenant,))}
            return {"tenant":tenant,"mission_count":missions,"step_counts":statuses,
                    "revenue_verified_usd":None,"external_execution_enabled":False}

    def complete(self, *, tenant: str, step_id: str, lease_token: str,
                 result_sha256: str, success: bool, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if type(success) is not bool or not _valid_sha(result_sha256):
            raise MissionError("invalid_worker_result")
        if not isinstance(lease_token,str) or len(lease_token) < 24:
            raise MissionDenied("lease_token_required")
        t = _utc(now)
        with self._tx() as db:
            step = self._step(db,tenant,step_id)
            check = hashlib.sha256(lease_token.encode()).hexdigest()
            if not step["lease_token_hash"] or not hmac.compare_digest(check,step["lease_token_hash"]):
                raise MissionDenied("lease_token_mismatch")
            target = "SUCCEEDED" if success else "FAILED"
            if step["status"] in ("SUCCEEDED","FAILED"):
                if step["status"] == target and hmac.compare_digest(step["result_sha256"] or "",result_sha256):
                    return {"step_id":step_id,"status":target,"duplicate":True}
                raise MissionConflict("completion_payload_conflict")
            if step["status"] != "RUNNING":
                raise MissionConflict("step_not_running")
            self._tenant_active_locked(db, tenant)
            if not step["lease_expires_at"] or datetime.fromisoformat(step["lease_expires_at"]) <= t:
                raise MissionDenied("lease_expired")
            db.execute("UPDATE steps SET status=?,result_sha256=?,lease_expires_at=NULL WHERE id=? AND tenant=?",
                       (target,result_sha256,step_id,tenant))
            self._event(db,tenant,step["mission_id"],"STEP_COMPLETED",
                        {"step_id":step_id,"status":target,"result_sha256":result_sha256},now=t)
            return {"step_id":step_id,"status":target,"duplicate":False}

    def worker_step(self, *, tenant: str, step_id: str) -> dict:
        """Read only the input digest/capability needed by an internal worker."""
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            step = self._step(db,tenant,step_id)
            return {"step_id":step_id,"mission_id":step["mission_id"],
                    "capability":step["capability"],"input_sha256":step["input_sha256"],
                    "status":step["status"]}

    def snapshot(self, *, tenant: str, mission_id: str) -> dict:
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            mission = self._mission(db,tenant,mission_id)
            steps = db.execute("""SELECT id,action_key,capability,status,attempts,created_at,result_sha256
              FROM steps WHERE tenant=? AND mission_id=? ORDER BY created_at,id""",(tenant,mission_id)).fetchall()
            return {"mission_id":mission["id"],"tenant":tenant,"objective":mission["objective"],
                    "evidence_sha256":mission["evidence_sha256"],"steps":[dict(x) for x in steps]}

    def timeline(self, *, tenant: str, mission_id: str) -> dict:
        _validate_tenant(tenant)
        with closing(self._connect()) as db:
            self._mission(db,tenant,mission_id)
            events=[dict(x) for x in db.execute("""SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
              FROM mission_events WHERE tenant=? AND mission_id=? ORDER BY seq""",(tenant,mission_id))]
        prev=EMPTY_HASH
        verified=True
        for expected_seq, row in enumerate(events,1):
            try:
                payload=json.loads(row["payload"])
                fingerprint=_digest({"tenant":tenant,"mission_id":mission_id,"seq":row["seq"],
                    "kind":row["kind"],"recorded_at":row["recorded_at"],
                    "payload":payload,"prev_hash":row["prev_hash"]})
            except (ValueError,TypeError):
                verified=False
                break
            if row["seq"] != expected_seq or row["prev_hash"] != prev or fingerprint != row["event_hash"]:
                verified=False
                break
            prev=row["event_hash"]
        return {"mission_id":mission_id,"verified":verified,"event_count":len(events),
                "last_hash":prev if verified else None,
                "events":[{"sequence":e["seq"],"kind":e["kind"],"at":e["recorded_at"],
                           "payload":json.loads(e["payload"]) if verified else None} for e in events]}

    def ready(self) -> bool:
        try:
            with closing(self._connect()) as db:
                return all(db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                           for table in ("missions","steps","mission_events","tenant_runtime","tenant_events"))
        except (MissionDenied,sqlite3.Error,OSError):
            return False
