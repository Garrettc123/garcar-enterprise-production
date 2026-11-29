"""Explicit, verifiable SQLite -> isolated PostgreSQL migration for advisory missions.

Never reads the live SQLite DB for export; requires an independently hashed
PRIVATE SQLite backup. Never performs automatic cutover or resumes a tenant.
Import targets an EMPTY, explicitly initialized PostgreSQL schema and is
transactional. Existing approvals are revoked on import (READY -> WAITING_APPROVAL).
No buyer records or credentials appear in CLI output.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path

from .mission_control import MissionControl, MissionConflict, MissionDenied, MissionError, _canonical, _digest, _iso, _valid_sha, _validate_tenant
from .mission_ops import _verify_database, _write_private
from .mission_pg import MissionPgControl

BUNDLE_SCHEMA = "garcar-mission-sqlite-pg-import-v1"
IMPORT_ACK = "I_APPROVE_EMPTY_ISOLATED_POSTGRES_IMPORT"
TABLES = {
    "tenant_runtime": ("tenant", "suspended", "revision", "updated_at", "reason_sha256", "event_count", "last_hash"),
    "tenant_events": ("tenant", "seq", "kind", "recorded_at", "payload", "prev_hash", "event_hash"),
    "missions": ("tenant", "id", "idempotency_key", "input_sha256", "objective", "evidence_sha256", "created_at"),
    "steps": ("tenant", "id", "mission_id", "action_key", "capability", "input_sha256", "status", "created_at", "decided_at", "attempts", "lease_token_hash", "lease_expires_at", "result_sha256"),
    "mission_events": ("tenant", "mission_id", "seq", "kind", "recorded_at", "payload", "prev_hash", "event_hash"),
}
MAX_EXPORT_BYTES = 64 * 1024 * 1024


def _hash_file(source: Path) -> str:
    h = hashlib.sha256()
    with source.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _private_backup(source: Path, expected: str) -> MissionControl:
    if not _valid_sha(expected) or not source.is_absolute() or not source.is_file() or source.is_symlink():
        raise MissionDenied("private_sqlite_backup_with_independent_hash_required")
    if source.stat().st_size > MAX_EXPORT_BYTES:
        raise MissionDenied("sqlite_backup_too_large")
    if os.name == "posix" and (source.stat().st_mode & 0o077 or source.parent.stat().st_mode & 0o077):
        raise MissionDenied("sqlite_backup_permissions_unsafe")
    if not hmac.compare_digest(_hash_file(source), expected):
        raise MissionDenied("sqlite_backup_hash_mismatch")
    return MissionControl(source)


def export_backup(*, source: Path, expected_source_sha256: str, output: Path) -> dict:
    """Export only offline, suspended, chain-verified state to private JSON."""
    control = _private_backup(source, expected_source_sha256)
    proof = _verify_database(control)
    if proof["legacy_schema"]:
        raise MissionDenied("upgrade_sqlite_runtime_schema_before_export")
    with closing(control._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            datasets: dict[str, list[dict]] = {}
            for table, fields in TABLES.items():
                # Identifiers are static code constants, never external input.
                order = "tenant,mission_id,seq" if table == "mission_events" else (
                    "tenant,seq" if table == "tenant_events" else (
                    "tenant,id" if table in ("missions", "steps") else "tenant"))
                rows = db.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY {order}").fetchall()
                datasets[table] = [dict(row) for row in rows]
            if any(item["suspended"] != 1 for item in datasets["tenant_runtime"]):
                raise MissionDenied("source_tenants_must_be_explicitly_suspended")
            if any(item["status"] == "RUNNING" for item in datasets["steps"]):
                raise MissionDenied("source_has_unrevoked_running_work")
            names = {x["tenant"] for x in datasets["tenant_runtime"]}
            if {x["tenant"] for x in datasets["missions"]} - names:
                raise MissionDenied("source_mission_without_runtime")
            # Avoid exporting an active database changed after its backup was hashed.
            if not hmac.compare_digest(_hash_file(source), expected_source_sha256):
                raise MissionDenied("source_backup_changed_during_export")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    counts = {table:len(rows) for table, rows in datasets.items()}
    digest = _digest(datasets)
    payload = {"schema":BUNDLE_SCHEMA, "backup_sha256":expected_source_sha256,
               "exported_at":datetime.now(timezone.utc).isoformat(),
               "rows_sha256":digest, "counts":counts, "rows":datasets,
               "all_target_tenants_must_start_suspended":True,
               "production_cutover":False}
    raw = (json.dumps(payload,sort_keys=True,indent=2,ensure_ascii=True)+"\n").encode("utf-8")
    if len(raw) > MAX_EXPORT_BYTES:
        raise MissionDenied("export_exceeds_private_limit")
    _write_private(output,raw)
    return {"export_sha256":hashlib.sha256(raw).hexdigest(),"counts":counts,
            "target_all_suspended":True,"production_cutover":False}


def _read_bundle(bundle: Path, expected_sha256: str) -> dict:
    if not bundle.is_absolute() or not bundle.is_file() or bundle.is_symlink() or not _valid_sha(expected_sha256):
        raise MissionDenied("private_import_bundle_and_independent_hash_required")
    if bundle.stat().st_size > MAX_EXPORT_BYTES:
        raise MissionDenied("import_bundle_exceeds_size_limit")
    if os.name == "posix" and (bundle.stat().st_mode & 0o077 or bundle.parent.stat().st_mode & 0o077):
        raise MissionDenied("import_bundle_permissions_unsafe")
    raw = bundle.read_bytes()
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(),expected_sha256):
        raise MissionDenied("import_bundle_hash_mismatch")
    try:
        document=json.loads(raw)
        if set(document) != {"schema","backup_sha256","exported_at","rows_sha256","counts","rows",
                             "all_target_tenants_must_start_suspended","production_cutover"}:
            raise ValueError
        if document["schema"] != BUNDLE_SCHEMA or document["production_cutover"] is not False or document["all_target_tenants_must_start_suspended"] is not True:
            raise ValueError
        rows=document["rows"]
        if not isinstance(rows,dict) or set(rows)!=set(TABLES):
            raise ValueError
        if any(not isinstance(rows[table],list) or
               any(not isinstance(r,dict) or set(r)!=set(cols) for r in rows[table])
               for table,cols in TABLES.items()):
            raise ValueError
        if document["counts"] != {table:len(v) for table,v in rows.items()}:
            raise ValueError
        if not hmac.compare_digest(document["rows_sha256"],_digest(rows)):
            raise ValueError
        if not _valid_sha(document["backup_sha256"]):
            raise ValueError
        if any(item["suspended"] != 1 for item in rows["tenant_runtime"]):
            raise ValueError
        if any(item["status"] == "RUNNING" for item in rows["steps"]):
            raise ValueError
        for runtime in rows["tenant_runtime"]:
            _validate_tenant(runtime["tenant"])
    except (ValueError,TypeError,KeyError,UnicodeError,AttributeError) as exc:
        raise MissionDenied("invalid_import_bundle_content") from exc
    return document


def import_bundle(*, control: MissionPgControl, source: Path,
                  expected_bundle_sha256: str, operator_ack: str) -> dict:
    """All-or-nothing import to empty installed schema, tenants always stopped.

    READY steps become WAITING_APPROVAL, and worker lease hashes are cleared.
    The operator must review evidence and explicitly reapprove/enable execution.
    """
    if operator_ack != IMPORT_ACK:
        raise MissionDenied("explicit_isolated_import_approval_required")
    document = _read_bundle(source,expected_bundle_sha256)
    rows = document["rows"]
    with control._tx() as db:
        db.execute("SELECT pg_advisory_xact_lock(43879, 9003)")
        required = ("mission_pg_tenant_runtime", "mission_pg_missions", "mission_pg_steps",
                    "mission_pg_events", "mission_pg_tenant_events")
        db.execute("LOCK TABLE " + ", ".join(required) + " IN ACCESS EXCLUSIVE MODE")
        current=db.execute("SELECT version FROM mission_pg_schema_versions").fetchone()
        if current is None or current["version"]!=1:
            raise MissionDenied("postgres_schema_version_mismatch")
        for table in required:
            if db.execute(f"SELECT 1 AS present FROM {table} LIMIT 1").fetchone():
                raise MissionConflict("isolated_postgres_target_not_empty")
        for item in rows["tenant_runtime"]:
            db.execute('''INSERT INTO mission_pg_tenant_runtime
                (tenant,suspended,revision,updated_at,reason_sha256,event_count,last_hash)
                VALUES(%s,TRUE,%s,%s,%s,%s,%s)''',
                (item["tenant"],item["revision"]+1,_iso(),
                 hashlib.sha256(b"isolated_sqlite_import_forced_stop").hexdigest(),
                 item["event_count"],item["last_hash"]))
        for item in rows["missions"]:
            db.execute('''INSERT INTO mission_pg_missions
                (tenant,id,idempotency_key,input_sha256,objective,evidence_sha256,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''',tuple(item[k] for k in TABLES["missions"]))
        for item in rows["tenant_events"]:
            db.execute('''INSERT INTO mission_pg_tenant_events
                (tenant,seq,kind,recorded_at,payload,prev_hash,event_hash)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''',tuple(item[k] for k in TABLES["tenant_events"]))
        for item in rows["mission_events"]:
            db.execute('''INSERT INTO mission_pg_events
                (tenant,mission_id,seq,kind,recorded_at,payload,prev_hash,event_hash)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',tuple(item[k] for k in TABLES["mission_events"]))
        revoked=[]
        for item in rows["steps"]:
            status = item["status"]
            if status == "READY":
                status="WAITING_APPROVAL"
                revoked.append(item)
            db.execute('''INSERT INTO mission_pg_steps
                (tenant,id,mission_id,action_key,capability,input_sha256,status,created_at,
                 decided_at,attempts,lease_token_hash,lease_expires_at,result_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL,%s)''',
                (item["tenant"],item["id"],item["mission_id"],item["action_key"],
                 item["capability"],item["input_sha256"],status,item["created_at"],
                 None if status == "WAITING_APPROVAL" else item["decided_at"],
                 item["attempts"],item["result_sha256"]))
        # Verify every imported source event chain BEFORE writing migration events.
        for item in rows["missions"]:
            evs=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_events WHERE tenant=%s AND mission_id=%s ORDER BY seq''',
                (item["tenant"],item["id"])).fetchall()
            valid,_=control._validate_timeline(item["tenant"],item["id"],evs)
            if not valid:
                raise MissionDenied("imported_mission_chain_invalid")
        for item in rows["tenant_runtime"]:
            evs=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_tenant_events WHERE tenant=%s ORDER BY seq''',
                (item["tenant"],)).fetchall()
            valid,tip=control._validate_timeline(item["tenant"],None,evs)
            if not valid or len(evs)!=item["event_count"] or tip!=item["last_hash"]:
                raise MissionDenied("imported_tenant_chain_invalid")
        for item in revoked:
            control._event(db,item["tenant"],item["mission_id"],
                "STEP_APPROVAL_REVOKED_ON_IMPORT",{"step_id":item["id"]})
        for item in rows["tenant_runtime"]:
            control._tenant_event(db,item["tenant"],"TENANT_IMPORTED_SUSPENDED",
                {"source_backup_sha256":document["backup_sha256"],
                 "source_rows_sha256":document["rows_sha256"],
                 "approval_revocations":sum(s["tenant"]==item["tenant"] for s in revoked)})
        # Verify final event-chain continuity and tenant-stop status while still
        # inside the import transaction. Any error rolls back the full import.
        for item in rows["tenant_runtime"]:
            tenant=item["tenant"]
            runtime=db.execute('''SELECT suspended,event_count,last_hash FROM mission_pg_tenant_runtime
                WHERE tenant=%s''',(tenant,)).fetchone()
            evs=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_tenant_events WHERE tenant=%s ORDER BY seq''',(tenant,)).fetchall()
            valid,tip=control._validate_timeline(tenant,None,evs)
            if not runtime["suspended"] or not valid or len(evs)!=runtime["event_count"] or tip!=runtime["last_hash"]:
                raise MissionDenied("import_postgres_tenant_verification_failed")
        for item in rows["missions"]:
            evs=db.execute('''SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                FROM mission_pg_events WHERE tenant=%s AND mission_id=%s ORDER BY seq''',
                (item["tenant"],item["id"])).fetchall()
            if not control._validate_timeline(item["tenant"],item["id"],evs)[0]:
                raise MissionDenied("import_postgres_mission_verification_failed")
    return {"import_complete":True,"counts":document["counts"],
            "source_rows_sha256":document["rows_sha256"],
            "approvals_revoked":len(revoked),
            "all_tenants_suspended":True,"production_cutover":False}
