"""Offline privileged Mission Control operations: consistent backup and signed audit checkpoints.

Never sends emails, connects to Stripe, executes tools or authorizes customer actions.
A signed checkpoint is tamper-evident ONLY while its key remains uncompromised;
without independent retention/anchoring, a privileged operator can replace it.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3

from .mission_control import MissionControl, MissionDenied, MissionError


def _private_new_file(path: Path) -> Path:
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise MissionDenied("absolute_unused_private_destination_required")
    target = path.resolve(strict=False)
    if any((parent / ".git").exists() for parent in target.parents):
        raise MissionDenied("output_inside_git_checkout")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and (target.parent.stat().st_mode & 0o077):
        raise MissionDenied("private_output_directory_required")
    return target


def _write_private(path: Path, body: bytes) -> None:
    target = _private_new_file(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target,flags,0o600)
    try:
        with os.fdopen(fd,"wb") as writer:
            writer.write(body)
            writer.flush()
            os.fsync(writer.fileno())
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _verify_database(control: MissionControl) -> dict:
    with closing(control._connect()) as db:
        row = db.execute("PRAGMA integrity_check").fetchone()
        if row is None or row[0] != "ok":
            raise MissionDenied("database_integrity_check_failed")
        missions = [(r["tenant"],r["id"]) for r in
                    db.execute("SELECT tenant,id FROM missions ORDER BY tenant,id")]
    for tenant, mission_id in missions:
        if not control.timeline(tenant=tenant,mission_id=mission_id)["verified"]:
            raise MissionDenied("tampered_audit_chain")
    with closing(control._connect()) as db:
        legacy_schema = not db.execute("""SELECT name FROM sqlite_master
          WHERE type='table' AND name='tenant_runtime'""").fetchone()
        tenants=[] if legacy_schema else [r[0] for r in
                    db.execute("SELECT tenant FROM tenant_runtime ORDER BY tenant")]
    for tenant in tenants:
        if not control.tenant_timeline(tenant=tenant)["verified"]:
            raise MissionDenied("tampered_tenant_control_chain")
    return {"missions_verified":len(missions),"tenant_control_chains_verified":len(tenants),
            "legacy_schema":legacy_schema}


def backup(control: MissionControl, destination: Path) -> dict:
    """SQLite Online Backup API; verify snapshot SQL and all mission hash chains."""
    target = _private_new_file(destination)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os,"O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd=os.open(target,flags,0o600)
    os.close(fd)
    try:
        with closing(control._connect()) as source:
            with closing(sqlite3.connect(target.as_uri()+"?mode=rw",uri=True)) as dest:
                source.backup(dest,pages=128,sleep=0.05)
        result = _verify_database(MissionControl(target))
        # Hash the completed, closed DB, not a live -wal/-shm file.
        digest=hashlib.sha256(target.read_bytes()).hexdigest()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return {"backup_path":str(target),"sha256":digest,**result,
            "production_restore_validated":False,
            "external_anchor_verified":False}


def _signing_key(key: bytes | None = None) -> bytes:
    material = key if key is not None else os.getenv("GARCAR_MISSION_AUDIT_SIGNING_KEY", "").encode()
    if not isinstance(material,bytes) or len(material)<32:
        raise MissionDenied("audit_signing_key_unconfigured")
    return material


def checkpoint(*, control: MissionControl, tenant: str, mission_id: str,
               destination: Path, signing_key: bytes | None = None,
               now: datetime | None = None) -> dict:
    """Sign the most recent event tip; output is owner-only, not publicly anchored."""
    key=_signing_key(signing_key)
    state=control.timeline(tenant=tenant,mission_id=mission_id)
    if not state["verified"] or state["event_count"]<1:
        raise MissionDenied("unverified_or_empty_chain")
    stamp=now or datetime.now(timezone.utc)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise MissionError("timezone_aware_clock_required")
    evidence={
        "schema":"garcar-audit-checkpoint-v1",
        "tenant":tenant,
        "mission_id":mission_id,
        "last_sequence":state["event_count"],
        "last_hash":state["last_hash"],
        "checkpoint_at":stamp.astimezone(timezone.utc).isoformat(),
        "key_algorithm":"HMAC-SHA256",
        "independent_external_anchor":False,
    }
    canonical=json.dumps(evidence,sort_keys=True,separators=(",", ":")).encode()
    signature=hmac.new(key,b"garcar-mission-checkpoint-v1\n"+canonical,hashlib.sha256).hexdigest()
    _write_private(destination,(json.dumps({"checkpoint":evidence,"signature":signature},sort_keys=True,indent=2)+"\n").encode())
    return {"checkpoint_file":str(destination),"last_sequence":state["event_count"],
            "last_hash":state["last_hash"],"independent_external_anchor":False}


def verify_checkpoint(*, control: MissionControl, source: Path,
                      signing_key: bytes | None = None) -> dict:
    key=_signing_key(signing_key)
    if not source.is_file() or source.is_symlink() or source.stat().st_size>8192:
        raise MissionDenied("checkpoint_unavailable_or_oversized")
    try:
        contents=json.loads(source.read_text(encoding="utf-8"))
        if set(contents)!={"checkpoint","signature"} or not isinstance(contents["checkpoint"],dict):
            raise ValueError
        payload=contents["checkpoint"]
        if set(payload)!={"schema","tenant","mission_id","last_sequence","last_hash","checkpoint_at","key_algorithm","independent_external_anchor"}:
            raise ValueError
        if payload["schema"]!="garcar-audit-checkpoint-v1" or payload["key_algorithm"]!="HMAC-SHA256" or payload["independent_external_anchor"] is not False:
            raise ValueError
        if type(payload["last_sequence"]) is not int or payload["last_sequence"]<1 or not isinstance(payload["last_hash"],str) or len(payload["last_hash"])!=64:
            raise ValueError
        canonical=json.dumps(payload,sort_keys=True,separators=(",", ":")).encode()
        expected=hmac.new(key,b"garcar-mission-checkpoint-v1\n"+canonical,hashlib.sha256).hexdigest()
        if not isinstance(contents["signature"],str) or not hmac.compare_digest(expected,contents["signature"]):
            raise MissionDenied("checkpoint_signature_invalid")
    except MissionDenied:
        raise
    except (ValueError,TypeError,KeyError,UnicodeError) as exc:
        raise MissionDenied("malformed_checkpoint") from exc
    state=control.timeline(tenant=payload["tenant"],mission_id=payload["mission_id"])
    if not state["verified"]:
        raise MissionDenied("database_audit_chain_invalid")
    with closing(control._connect()) as db:
        row=db.execute("SELECT event_hash FROM mission_events WHERE tenant=? AND mission_id=? AND seq=?",
                       (payload["tenant"],payload["mission_id"],payload["last_sequence"])).fetchone()
        if row is None or not hmac.compare_digest(row[0],payload["last_hash"]):
            raise MissionDenied("checkpoint_database_mismatch")
    return {"verified":True,"mission_id":payload["mission_id"],"sequence":payload["last_sequence"],
            "external_anchor_verified":False}


def rehearse_restore(*, backup_file: Path, destination: Path,
                     expected_sha256: str) -> dict:
    """Offline restore rehearsal into a NEW private file, never live DB.

    Checks the provided backup digest BEFORE copying; then validates SQLite
    integrity and all available mission/tenant chains on the restored copy.
    The signature/digest must be retained independently by the operator.
    """
    if (not isinstance(expected_sha256,str) or len(expected_sha256)!=64 or
            any(c not in "0123456789abcdef" for c in expected_sha256)):
        raise MissionDenied("expected_verified_backup_sha256_required")
    if not backup_file.is_absolute() or not backup_file.is_file() or backup_file.is_symlink():
        raise MissionDenied("private_backup_file_unavailable")
    if os.name == "posix" and backup_file.stat().st_mode & 0o077:
        raise MissionDenied("private_backup_permissions_required")
    digest=hashlib.sha256()
    with open(backup_file,"rb") as source:
        while True:
            chunk=source.read(1024*1024)
            if not chunk:
                break
            digest.update(chunk)
    if not hmac.compare_digest(digest.hexdigest(),expected_sha256):
        raise MissionDenied("backup_digest_mismatch")
    target=_private_new_file(destination)
    if target.resolve()==backup_file.resolve():
        raise MissionDenied("source_destination_must_differ")
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL
    if hasattr(os,"O_NOFOLLOW"):
        flags|=os.O_NOFOLLOW
    fd=os.open(target,flags,0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(backup_file.as_uri()+"?mode=ro",uri=True)) as src:
            with closing(sqlite3.connect(target.as_uri()+"?mode=rw",uri=True)) as dest:
                src.backup(dest,pages=128,sleep=0.05)
        validation=_verify_database(MissionControl(target))
        restored_hash=hashlib.sha256(target.read_bytes()).hexdigest()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return {"rehearsal_passed":True,"restored_database_path":str(target),
            "restored_sha256":restored_hash,**validation,
            "production_recovery_certified":False,"offsite_backup_proven":False}
