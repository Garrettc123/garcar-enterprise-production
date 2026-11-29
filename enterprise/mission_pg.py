"""Experimental PostgreSQL Mission Control backend, explicit staging only.

All execution remains *internal advisory*: this module cannot send, charge,
trade, deploy, or infer a real customer payment. No automatic SQLite cutover.

Transactional model:
- Every mutation locks the tenant_runtime row FOR UPDATE first.
- All mutations within that tenant serialize, including suspension vs leases.
- Mission event chains are written atomically with step updates.
- SKIP LOCKED prevents queue contention; the tenant row is the authority.
- tenant + primary identifier are required by all lookups and database FKs.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import secrets
from uuid import uuid4

from .mission_control import (
    MissionConflict, MissionDenied, MissionError, CAPABILITIES, MAX_PENDING_STEPS,
    EMPTY_HASH, _canonical, _digest, _iso, _utc, _valid_sha,
    _validate_tenant, _validate_key, MissionControl,
)

# The import is lazy: existing SQLite deployments do not depend on psycopg_pool.
DDL = (
    """CREATE TABLE mission_pg_schema_versions (
        version INTEGER PRIMARY KEY, installed_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE mission_pg_tenant_runtime (
        tenant VARCHAR(40) PRIMARY KEY, suspended BOOLEAN NOT NULL DEFAULT TRUE,
        revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
        updated_at TEXT NOT NULL, reason_sha256 CHAR(64) NOT NULL,
        event_count BIGINT NOT NULL DEFAULT 0 CHECK (event_count >= 0),
        last_hash CHAR(64) NOT NULL
    )""",
    """CREATE TABLE mission_pg_missions (
        tenant VARCHAR(40) NOT NULL REFERENCES mission_pg_tenant_runtime(tenant),
        id VARCHAR(40) NOT NULL, idempotency_key VARCHAR(128) NOT NULL,
        input_sha256 CHAR(64) NOT NULL, objective TEXT NOT NULL,
        evidence_sha256 CHAR(64) NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (tenant, id), UNIQUE (tenant, idempotency_key)
    )""",
    """CREATE TABLE mission_pg_steps (
        tenant VARCHAR(40) NOT NULL, id VARCHAR(40) NOT NULL,
        mission_id VARCHAR(40) NOT NULL,
        action_key VARCHAR(128) NOT NULL, capability VARCHAR(32) NOT NULL,
        input_sha256 CHAR(64) NOT NULL,
        status VARCHAR(24) NOT NULL CHECK (status IN
          ('WAITING_APPROVAL','READY','RUNNING','SUCCEEDED','FAILED','REJECTED','REVIEW_REQUIRED')),
        created_at TEXT NOT NULL, decided_at TEXT, attempts SMALLINT NOT NULL
          DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
        lease_token_hash CHAR(64), lease_expires_at TEXT, result_sha256 CHAR(64),
        PRIMARY KEY (tenant,id),
        FOREIGN KEY (tenant, mission_id) REFERENCES mission_pg_missions(tenant,id),
        UNIQUE (tenant, mission_id, action_key)
    )""",
    """CREATE INDEX mission_pg_steps_queue ON mission_pg_steps
        (tenant,status,created_at,id)""",
    """CREATE TABLE mission_pg_events (
        tenant VARCHAR(40) NOT NULL, mission_id VARCHAR(40) NOT NULL,
        seq BIGINT NOT NULL, kind VARCHAR(80) NOT NULL, recorded_at TEXT NOT NULL,
        payload TEXT NOT NULL, prev_hash CHAR(64) NOT NULL, event_hash CHAR(64) NOT NULL,
        PRIMARY KEY (tenant,mission_id,seq),
        FOREIGN KEY (tenant,mission_id) REFERENCES mission_pg_missions(tenant,id)
    )""",
    """CREATE TABLE mission_pg_tenant_events (
        tenant VARCHAR(40) NOT NULL REFERENCES mission_pg_tenant_runtime(tenant),
        seq BIGINT NOT NULL, kind VARCHAR(80) NOT NULL, recorded_at TEXT NOT NULL,
        payload TEXT NOT NULL, prev_hash CHAR(64) NOT NULL, event_hash CHAR(64) NOT NULL,
        PRIMARY KEY (tenant,seq)
    )""",
)


class MissionPgControl:
    """PostgreSQL storage API parity for internal Mission Control operations.

    A controlled implementation: caller must explicitly bootstrap the schema
    and provision/resume each tenant. Does not replace SQLite automatically.
    """

    def __init__(self, *, dsn: str, min_connections: int = 1,
                 max_connections: int = 4, allow_insecure_loopback: bool = False):
        if not isinstance(dsn, str) or not dsn:
            raise MissionError('postgres_dsn_required')
        if type(min_connections) is not int or type(max_connections) is not int or not (
                1 <= min_connections <= max_connections <= 8):
            raise MissionError('invalid_bounded_pool_size')
        try:
            from psycopg.conninfo import conninfo_to_dict
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as exc:
            raise MissionDenied('postgres_driver_not_installed') from exc
        try:
            config = conninfo_to_dict(dsn)
        except (ValueError, TypeError) as exc:
            raise MissionError('invalid_postgres_dsn') from exc
        if not config.get('dbname') and not config.get('service'):
            raise MissionError('explicit_postgres_database_required')
        if not allow_insecure_loopback:
            if config.get('sslmode') != 'verify-full':
                raise MissionDenied('postgres_verify_full_tls_required')
            if not config.get('sslrootcert'):
                raise MissionDenied('postgres_trust_root_required')
        else:
            if config.get('host') not in ('127.0.0.1', 'localhost'):
                raise MissionDenied('insecure_postgres_only_on_loopback')
        # The pool never leaks DSN or credentials in raised public messages.
        self._pool = ConnectionPool(
            conninfo=dsn, min_size=min_connections, max_size=max_connections,
            timeout=5, max_waiting=32, open=False,
            kwargs={"row_factory": dict_row, "connect_timeout": 5,
                    "options": "-c statement_timeout=7000 -c lock_timeout=4000"},
        )
        self._pool.open(wait=False)

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def _tx(self):
        # The pool returns the connection on exit; Psycopg commits/rolls back.
        with self._pool.connection(timeout=5) as conn:
            with conn.transaction():
                yield conn

    def bootstrap(self) -> dict:
        """Explicit one-time schema installation on an EMPTY isolated database.

        It deliberately refuses to operate on an existing managed schema.
        Does not import/upgrade any SQLite user data.
        """
        with self._tx() as db:
            # Serialize concurrent initializers; scope is the connected DB.
            db.execute("SELECT pg_advisory_xact_lock(43879, 9001)")
            present = db.execute("SELECT to_regclass('mission_pg_schema_versions') AS present").fetchone()
            if present['present'] is not None:
                raise MissionConflict('postgres_schema_already_installed')
            for statement in DDL:
                db.execute(statement)
            db.execute("INSERT INTO mission_pg_schema_versions(version) VALUES(1)")
        return {'schema_version': 1, 'sqlite_migrated': False,
                'production_cutover_performed': False}

    def ready(self) -> bool:
        try:
            with self._tx() as db:
                row=db.execute("SELECT version FROM mission_pg_schema_versions").fetchone()
                if row is None or row['version'] != 1:
                    return False
                required=('mission_pg_tenant_runtime','mission_pg_missions','mission_pg_steps',
                          'mission_pg_events','mission_pg_tenant_events')
                return all(db.execute('SELECT to_regclass(%s) AS present',(name,)).fetchone()['present'] is not None for name in required)
        except Exception:
            return False

    @staticmethod
    def _lock_tenant(db, tenant: str, *, allow_suspended: bool = True) -> dict:
        row = db.execute("SELECT * FROM mission_pg_tenant_runtime WHERE tenant=%s FOR UPDATE", (tenant,)).fetchone()
        if row is None:
            raise MissionDenied('tenant_not_provisioned')
        tip = db.execute("SELECT seq,event_hash FROM mission_pg_tenant_events WHERE tenant=%s ORDER BY seq DESC LIMIT 1", (tenant,)).fetchone()
        if ((row['event_count'] == 0 and (tip is not None or row['last_hash'] != EMPTY_HASH)) or
            (row['event_count'] > 0 and (tip is None or tip['seq'] != row['event_count'] or
             not hmac.compare_digest(tip['event_hash'], row['last_hash'])))):
            raise MissionDenied('tenant_control_audit_unverified')
        if not allow_suspended and row['suspended']:
            raise MissionDenied('tenant_execution_suspended')
        return row

    @staticmethod
    def _row_mission(db, tenant: str, mission_id: str):
        row = db.execute('SELECT * FROM mission_pg_missions WHERE tenant=%s AND id=%s',
                         (tenant, mission_id)).fetchone()
        if row is None:
            raise MissionDenied('mission_not_found_in_tenant')
        return row

    @staticmethod
    def _row_step(db, tenant: str, step_id: str, *, for_update: bool = False):
        sql = 'SELECT * FROM mission_pg_steps WHERE tenant=%s AND id=%s'
        if for_update:
            sql += ' FOR UPDATE'
        row = db.execute(sql, (tenant, step_id)).fetchone()
        if row is None:
            raise MissionDenied('step_not_found_in_tenant')
        return row

    @staticmethod
    def _event(db, tenant: str, mission_id: str, kind: str, payload: dict, now: datetime | None = None) -> None:
        previous = db.execute('SELECT seq,event_hash FROM mission_pg_events WHERE tenant=%s AND mission_id=%s ORDER BY seq DESC LIMIT 1',
                              (tenant, mission_id)).fetchone()
        seq = previous['seq'] + 1 if previous else 1
        prev = previous['event_hash'] if previous else EMPTY_HASH
        at = _iso(now)
        entry = {'tenant':tenant, 'mission_id':mission_id, 'seq':seq, 'kind':kind,
                 'recorded_at':at, 'payload':payload, 'prev_hash':prev}
        db.execute('''INSERT INTO mission_pg_events
            (tenant,mission_id,seq,kind,recorded_at,payload,prev_hash,event_hash)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',
            (tenant,mission_id,seq,kind,at,_canonical(payload),prev,_digest(entry)))

    @staticmethod
    def _tenant_event(db, tenant: str, kind: str, payload: dict, now: datetime | None = None) -> None:
        runtime = MissionPgControl._lock_tenant(db, tenant)
        seq = runtime['event_count'] + 1
        prev = runtime['last_hash']
        at = _iso(now)
        event = {'tenant':tenant,'seq':seq,'kind':kind,'recorded_at':at,
                 'payload':payload,'prev_hash':prev}
        digest = _digest(event)
        db.execute('''INSERT INTO mission_pg_tenant_events
            (tenant,seq,kind,recorded_at,payload,prev_hash,event_hash)
            VALUES(%s,%s,%s,%s,%s,%s,%s)''',
            (tenant,seq,kind,at,_canonical(payload),prev,digest))
        db.execute('''UPDATE mission_pg_tenant_runtime
            SET event_count=%s,last_hash=%s WHERE tenant=%s''',
            (seq,digest,tenant))

    def provision_tenant(self, *, tenant: str, reason: str = 'operator_provisioned_suspended') -> dict:
        """Explicit operator action. A new tenant is ALWAYS born stopped."""
        _validate_tenant(tenant)
        if not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240:
            raise MissionError('invalid_provision_reason')
        with self._tx() as db:
            row = db.execute('''INSERT INTO mission_pg_tenant_runtime
                (tenant,suspended,updated_at,reason_sha256,last_hash)
                VALUES(%s,TRUE,%s,%s,%s)
                ON CONFLICT (tenant) DO NOTHING RETURNING tenant''',
                (tenant,_iso(),hashlib.sha256(reason.encode()).hexdigest(),EMPTY_HASH)).fetchone()
            # Following writes of same tenant happen only after the row lock.
            self._lock_tenant(db,tenant)
            if row is not None:
                self._tenant_event(db,tenant,'TENANT_PROVISIONED_SUSPENDED',
                                   {'reason_sha256':hashlib.sha256(reason.encode()).hexdigest()})
        return {'tenant':tenant,'execution_suspended':self.tenant_status(tenant=tenant)['execution_suspended'],
                'created':row is not None,'duplicate':row is None}

    def tenant_status(self, *, tenant: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            row = db.execute('''SELECT suspended,revision,event_count,last_hash,updated_at
                FROM mission_pg_tenant_runtime WHERE tenant=%s''', (tenant,)).fetchone()
            if row is None:
                raise MissionDenied('tenant_not_provisioned')
            return {'tenant':tenant,'execution_suspended':row['suspended'],
                    'revision':row['revision'],'event_count':row['event_count'],
                    'last_hash':row['last_hash'],'updated_at':row['updated_at'],
                    'external_execution_enabled':False}

    def set_tenant_suspension(self, *, tenant: str, suspended: bool,
                              reason: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if type(suspended) is not bool or not isinstance(reason,str) or not 8 <= len(reason.strip()) <= 240:
            raise MissionError('invalid_tenant_control_decision')
        t = _utc(now)
        with self._tx() as db:
            row = self._lock_tenant(db,tenant)
            if row['suspended'] == suspended:
                return {'tenant':tenant,'execution_suspended':suspended,
                        'revoked_leases':0,'revision':row['revision'],'duplicate':True}
            db.execute('''UPDATE mission_pg_tenant_runtime SET suspended=%s,
                revision=revision+1,updated_at=%s,reason_sha256=%s WHERE tenant=%s''',
                (suspended,_iso(t),hashlib.sha256(reason.strip().encode()).hexdigest(),tenant))
            revoked=[]
            if suspended:
                revoked=db.execute('''UPDATE mission_pg_steps SET status='REJECTED',
                    lease_token_hash=NULL,lease_expires_at=NULL
                    WHERE tenant=%s AND status='RUNNING'
                    RETURNING id,mission_id''', (tenant,)).fetchall()
                for item in revoked:
                    self._event(db,tenant,item['mission_id'],'STEP_REVOKED_BY_TENANT_STOP',
                                {'step_id':item['id']},now=t)
            self._tenant_event(db,tenant,'TENANT_SUSPENDED' if suspended else 'TENANT_RESUMED',
                {'revoked_leases':len(revoked),'reason_sha256':hashlib.sha256(reason.strip().encode()).hexdigest()},now=t)
            return {'tenant':tenant,'execution_suspended':suspended,
                    'revoked_leases':len(revoked),'revision':row['revision']+1,'duplicate':False}

    def create_mission(self, *, tenant: str, idempotency_key: str, objective: str,
                       evidence_sha256: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(idempotency_key)
        if not isinstance(objective,str) or not 8 <= len(objective.strip()) <= 500:
            raise MissionError('invalid_objective')
        if not _valid_sha(evidence_sha256):
            raise MissionError('invalid_source_evidence_digest')
        objective=objective.strip()
        input_hash=_digest({'objective':objective,'evidence_sha256':evidence_sha256})
        with self._tx() as db:
            self._lock_tenant(db,tenant)  # serialize tenant quotas and idempotence
            row=db.execute('''SELECT * FROM mission_pg_missions
                WHERE tenant=%s AND idempotency_key=%s''', (tenant,idempotency_key)).fetchone()
            if row:
                if not hmac.compare_digest(row['input_sha256'],input_hash):
                    raise MissionConflict('mission_idempotency_conflict')
                return {'mission_id':row['id'],'duplicate':True,'status':'OPEN'}
            mission_id='mis_'+uuid4().hex
            db.execute('''INSERT INTO mission_pg_missions
                (tenant,id,idempotency_key,input_sha256,objective,evidence_sha256,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                (tenant,mission_id,idempotency_key,input_hash,objective,evidence_sha256,_iso(now)))
            self._event(db,tenant,mission_id,'MISSION_CREATED',
                {'evidence_sha256':evidence_sha256,'objective_sha256':hashlib.sha256(objective.encode()).hexdigest()},now=now)
            return {'mission_id':mission_id,'duplicate':False,'status':'OPEN'}

    def propose(self, *, tenant: str, mission_id: str, action_key: str,
                capability: str, input_sha256: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(action_key)
        if capability not in CAPABILITIES:
            raise MissionDenied('capability_not_registered_or_external_effect')
        if not _valid_sha(input_sha256):
            raise MissionError('invalid_action_evidence_digest')
        with self._tx() as db:
            self._lock_tenant(db,tenant)
            self._row_mission(db,tenant,mission_id)
            row=db.execute('''SELECT * FROM mission_pg_steps WHERE tenant=%s
                AND mission_id=%s AND action_key=%s''',
                (tenant,mission_id,action_key)).fetchone()
            if row:
                if row['capability']!=capability or not hmac.compare_digest(row['input_sha256'],input_sha256):
                    raise MissionConflict('action_idempotency_conflict')
                return {'step_id':row['id'],'status':row['status'],'duplicate':True}
            count=db.execute('''SELECT count(*) AS n FROM mission_pg_steps
                WHERE tenant=%s AND status IN ('WAITING_APPROVAL','READY','RUNNING')''',
                (tenant,)).fetchone()['n']
            if count >= MAX_PENDING_STEPS:
                raise MissionDenied('tenant_pending_step_quota_exhausted')
            sid='stp_'+uuid4().hex
            db.execute('''INSERT INTO mission_pg_steps
                (tenant,id,mission_id,action_key,capability,input_sha256,status,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,'WAITING_APPROVAL',%s)''',
                (tenant,sid,mission_id,action_key,capability,input_sha256,_iso(now)))
            self._event(db,tenant,mission_id,'STEP_PROPOSED',
                {'step_id':sid,'capability':capability,'input_sha256':input_sha256},now=now)
            return {'step_id':sid,'status':'WAITING_APPROVAL','duplicate':False}

    def decide(self, *, tenant: str, step_id: str, approve: bool,
               decision_note: str, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if type(approve) is not bool or not isinstance(decision_note,str) or not 8 <= len(decision_note.strip()) <= 240:
            raise MissionError('invalid_operator_decision')
        with self._tx() as db:
            self._lock_tenant(db,tenant)
            step=self._row_step(db,tenant,step_id,for_update=True)
            if step['status']!='WAITING_APPROVAL':
                raise MissionConflict('decision_requires_waiting_step')
            status='READY' if approve else 'REJECTED'
            db.execute('''UPDATE mission_pg_steps SET status=%s,decided_at=%s
                WHERE tenant=%s AND id=%s''',(status,_iso(now),tenant,step_id))
            self._event(db,tenant,step['mission_id'],
                'STEP_APPROVED' if approve else 'STEP_REJECTED',
                {'step_id':step_id,'decision_note_sha256':hashlib.sha256(decision_note.strip().encode()).hexdigest()},now=now)
            return {'step_id':step_id,'status':status}

    @staticmethod
    def _lease_locked(db, tenant: str, step: dict, worker_id: str,
                      seconds: int, now: datetime) -> dict:
        if step['status']=='RUNNING':
            if not step['lease_expires_at'] or datetime.fromisoformat(step['lease_expires_at']) > now:
                raise MissionConflict('step_lease_active')
        elif step['status']!='READY':
            raise MissionConflict('step_not_ready')
        if step['attempts']>=3:
            db.execute('''UPDATE mission_pg_steps SET status='REVIEW_REQUIRED',
                lease_token_hash=NULL,lease_expires_at=NULL WHERE tenant=%s AND id=%s''',
                (tenant,step['id']))
            MissionPgControl._event(db,tenant,step['mission_id'],'STEP_REVIEW_REQUIRED',
                                     {'step_id':step['id']},now=now)
            return {'step_id':step['id'],'status':'REVIEW_REQUIRED','lease_token':None}
        token=secrets.token_urlsafe(32)
        expires=now+timedelta(seconds=seconds)
        db.execute('''UPDATE mission_pg_steps SET status='RUNNING',attempts=attempts+1,
            lease_token_hash=%s,lease_expires_at=%s WHERE tenant=%s AND id=%s''',
            (hashlib.sha256(token.encode()).hexdigest(),_iso(expires),tenant,step['id']))
        MissionPgControl._event(db,tenant,step['mission_id'],'STEP_LEASED',
            {'step_id':step['id'],'worker_id_sha256':hashlib.sha256(worker_id.encode()).hexdigest(),
             'attempt':step['attempts']+1},now=now)
        return {'step_id':step['id'],'status':'RUNNING','lease_token':token,'expires_at':_iso(expires)}

    def lease(self, *, tenant: str, step_id: str, worker_id: str,
              seconds: int = 60, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(worker_id)
        if type(seconds) is not int or not 10 <= seconds <= 300:
            raise MissionError('invalid_lease_duration')
        MissionControl._require_execution_enabled()
        stamp=_utc(now)
        with self._tx() as db:
            self._lock_tenant(db,tenant,allow_suspended=False)
            step=self._row_step(db,tenant,step_id,for_update=True)
            return self._lease_locked(db,tenant,step,worker_id,seconds,stamp)

    def claim_next(self, *, tenant: str, worker_id: str, seconds: int = 60,
                   capability: str | None = None, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        _validate_key(worker_id)
        if type(seconds) is not int or not 10 <= seconds <= 300:
            raise MissionError('invalid_lease_duration')
        if capability is not None and capability not in CAPABILITIES:
            raise MissionDenied('capability_not_registered_or_external_effect')
        MissionControl._require_execution_enabled()
        stamp=_utc(now)
        with self._tx() as db:
            self._lock_tenant(db,tenant,allow_suspended=False)
            sql='''SELECT * FROM mission_pg_steps WHERE tenant=%s
                AND status='READY' AND attempts<3'''
            args=[tenant]
            if capability is not None:
                sql += ' AND capability=%s'
                args.append(capability)
            sql += ' ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED'
            step=db.execute(sql,tuple(args)).fetchone()
            if step is None:
                return {'status':'EMPTY','step_id':None,'lease_token':None}
            return self._lease_locked(db,tenant,step,worker_id,seconds,stamp)

    def complete(self, *, tenant: str, step_id: str, lease_token: str,
                 result_sha256: str, success: bool, now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if type(success) is not bool or not _valid_sha(result_sha256):
            raise MissionError('invalid_worker_result')
        if not isinstance(lease_token,str) or len(lease_token)<24:
            raise MissionDenied('lease_token_required')
        stamp=_utc(now)
        with self._tx() as db:
            # Stop and completion serialize on the same tenant row.
            self._lock_tenant(db,tenant,allow_suspended=False)
            step=self._row_step(db,tenant,step_id,for_update=True)
            if not step['lease_token_hash'] or not hmac.compare_digest(
                hashlib.sha256(lease_token.encode()).hexdigest(),step['lease_token_hash']):
                raise MissionDenied('lease_token_mismatch')
            outcome='SUCCEEDED' if success else 'FAILED'
            if step['status'] in ('SUCCEEDED','FAILED'):
                if step['status']==outcome and hmac.compare_digest(step['result_sha256'] or '',result_sha256):
                    return {'step_id':step_id,'status':outcome,'duplicate':True}
                raise MissionConflict('completion_payload_conflict')
            if step['status']!='RUNNING':
                raise MissionConflict('step_not_running')
            if not step['lease_expires_at'] or datetime.fromisoformat(step['lease_expires_at'])<=stamp:
                raise MissionDenied('lease_expired')
            db.execute('''UPDATE mission_pg_steps SET status=%s,
                result_sha256=%s,lease_expires_at=NULL WHERE tenant=%s AND id=%s''',
                (outcome,result_sha256,tenant,step_id))
            self._event(db,tenant,step['mission_id'],'STEP_COMPLETED',
                {'step_id':step_id,'status':outcome,'result_sha256':result_sha256},now=stamp)
            return {'step_id':step_id,'status':outcome,'duplicate':False}

    def cancel(self, *, tenant: str, step_id: str, reason: str,
               now: datetime | None = None) -> dict:
        _validate_tenant(tenant)
        if not isinstance(reason,str) or not 8 <= len(reason.strip()) <= 240:
            raise MissionError('invalid_cancellation_reason')
        with self._tx() as db:
            self._lock_tenant(db,tenant)
            step=self._row_step(db,tenant,step_id,for_update=True)
            if step['status'] not in ('WAITING_APPROVAL','READY','RUNNING'):
                raise MissionConflict('cannot_cancel_terminal_step')
            db.execute('''UPDATE mission_pg_steps SET status='REJECTED',
                lease_token_hash=NULL,lease_expires_at=NULL WHERE tenant=%s AND id=%s''',
                (tenant,step_id))
            self._event(db,tenant,step['mission_id'],'STEP_CANCELLED',
                {'step_id':step_id,'reason_sha256':hashlib.sha256(reason.strip().encode()).hexdigest()},now=now)
            return {'step_id':step_id,'status':'REJECTED','cancelled':True}

    def worker_step(self, *, tenant: str, step_id: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            step=self._row_step(db,tenant,step_id)
            return {'step_id':step_id,'mission_id':step['mission_id'],
                    'capability':step['capability'],'input_sha256':step['input_sha256'],
                    'status':step['status']}

    def snapshot(self, *, tenant: str, mission_id: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            row=self._row_mission(db,tenant,mission_id)
            steps=db.execute('''SELECT id,action_key,capability,status,attempts,created_at,result_sha256
                FROM mission_pg_steps WHERE tenant=%s AND mission_id=%s ORDER BY created_at,id''',
                (tenant,mission_id)).fetchall()
            return {'mission_id':mission_id,'tenant':tenant,'objective':row['objective'],
                    'evidence_sha256':row['evidence_sha256'],'steps':steps}

    def list_steps(self, *, tenant: str, status: str | None = None,
                   limit: int = 25, offset: int = 0) -> dict:
        _validate_tenant(tenant)
        allowed={'WAITING_APPROVAL','READY','RUNNING','SUCCEEDED','FAILED','REJECTED','REVIEW_REQUIRED'}
        if status is not None and status not in allowed:
            raise MissionError('invalid_status_filter')
        if type(limit) is not int or not 1<=limit<=100 or type(offset) is not int or not 0<=offset<=10000:
            raise MissionError('invalid_pagination')
        with self._tx() as db:
            sql='''SELECT id,mission_id,capability,status,attempts,created_at
                FROM mission_pg_steps WHERE tenant=%s'''
            args=[tenant]
            if status:
                sql+=' AND status=%s'
                args.append(status)
            sql+=' ORDER BY created_at,id LIMIT %s OFFSET %s'
            args.extend([limit+1,offset])
            rows=db.execute(sql,tuple(args)).fetchall()
            return {'tenant':tenant,'steps':rows[:limit],
                    'next_offset':offset+limit if len(rows)>limit else None}

    def metrics(self, *, tenant: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            mission_count=db.execute('SELECT count(*) AS n FROM mission_pg_missions WHERE tenant=%s',(tenant,)).fetchone()['n']
            counts=db.execute('SELECT status,count(*) AS n FROM mission_pg_steps WHERE tenant=%s GROUP BY status',(tenant,)).fetchall()
            return {'tenant':tenant,'mission_count':mission_count,
                    'step_counts':{x['status']:x['n'] for x in counts},
                    'revenue_verified_usd':None,'external_execution_enabled':False}

    @staticmethod
    def _validate_timeline(tenant: str, mission_id: str | None, rows: list[dict]) -> tuple[bool,str | None]:
        prev=EMPTY_HASH
        for seq,item in enumerate(rows,1):
            try:
                value=json.loads(item['payload'])
                payload={'tenant':tenant,'seq':item['seq'],'kind':item['kind'],
                         'recorded_at':item['recorded_at'],'payload':value,'prev_hash':item['prev_hash']}
                if mission_id is not None:
                    payload['mission_id']=mission_id
                if item['seq']!=seq or item['prev_hash']!=prev or not hmac.compare_digest(_digest(payload),item['event_hash']):
                    return False,None
                prev=item['event_hash']
            except (ValueError,TypeError,KeyError):
                return False,None
        return True,prev

    def timeline(self, *, tenant: str, mission_id: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            self._row_mission(db,tenant,mission_id)
            rows=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_events WHERE tenant=%s AND mission_id=%s ORDER BY seq''',
                (tenant,mission_id)).fetchall()
            valid,tip=self._validate_timeline(tenant,mission_id,rows)
            return {'mission_id':mission_id,'verified':valid,'event_count':len(rows),
                    'last_hash':tip if valid else None,
                    'events':[{'sequence':x['seq'],'kind':x['kind'],'at':x['recorded_at'],
                         'payload':json.loads(x['payload']) if valid else None} for x in rows]}

    def tenant_timeline(self, *, tenant: str) -> dict:
        _validate_tenant(tenant)
        with self._tx() as db:
            runtime=db.execute('''SELECT event_count,last_hash FROM mission_pg_tenant_runtime
                WHERE tenant=%s''',(tenant,)).fetchone()
            if runtime is None:
                raise MissionDenied('tenant_not_provisioned')
            rows=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_tenant_events WHERE tenant=%s ORDER BY seq''',(tenant,)).fetchall()
            valid,tip=self._validate_timeline(tenant,None,rows)
            valid=valid and runtime['event_count']==len(rows) and runtime['last_hash']==tip
            return {'tenant':tenant,'verified':valid,'event_count':len(rows),
                    'last_hash':tip if valid else None}
