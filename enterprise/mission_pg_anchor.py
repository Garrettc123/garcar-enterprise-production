"""Offline-signable PostgreSQL Mission Control audit checkpoint.

A transactional, tenant-scoped, read-only snapshot; signed by a separately
provisioned operator key. This produces a checkpoint suitable for export to an
independent retention system, but DOES NOT itself perform external anchoring.
No deploy, charge, send, trade or mutation of mission tables occurs here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from .mission_control import MissionDenied, MissionError, _canonical, _validate_tenant

FORMAT = "garcar.mission.pg-anchor.v1"
DOMAIN = b"garcar-mission-pg-anchor-v1\n"
KID = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
HEX = re.compile(r"^[a-f0-9]{64}$")
MAX_ANCHOR_BYTES = 1_000_000
MAX_MISSIONS = 2000
MAX_EVENTS = 100000


def _key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) < 32:
        raise MissionDenied("operator_signing_key_at_least_32_bytes_required")


def _valid_kid(kid: str) -> None:
    if not isinstance(kid, str) or not KID.fullmatch(kid):
        raise MissionDenied("invalid_operator_key_id")


def _verify_chain(control, tenant: str, mission_id: str | None, rows: list[dict]) -> tuple[int, str]:
    from .mission_control import EMPTY_HASH
    valid, tip = control._validate_timeline(tenant, mission_id, rows)
    if not valid or tip is None and rows:
        raise MissionDenied("audit_chain_invalid")
    return len(rows), tip if tip is not None else EMPTY_HASH


def capture(control, *, tenant: str, at: datetime | None = None) -> dict:
    """Snapshot all tenant/mission chains under ONE serialized PG transaction.

    Locks the tenant control row so no compliant writer can commit an audit
    mutation until the snapshot is complete. Does not lock or mutate users.
    Oversized tenants fail closed rather than emitting partial audit evidence.
    """
    _validate_tenant(tenant)
    if at is None:
        at = datetime.now(timezone.utc)
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise MissionError("timezone_aware_capture_timestamp_required")
    with control._tx() as db:
        runtime = control._lock_tenant(db, tenant)
        tenant_events = db.execute(
            """SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                 FROM mission_pg_tenant_events WHERE tenant=%s ORDER BY seq LIMIT %s""",
            (tenant, MAX_EVENTS + 1)
        ).fetchall()
        if len(tenant_events) > MAX_EVENTS:
            raise MissionDenied("audit_capture_exceeds_bounded_event_limit")
        count, tip = _verify_chain(control, tenant, None, tenant_events)
        if (count != runtime["event_count"] or
                not hmac.compare_digest(tip, runtime["last_hash"])):
            raise MissionDenied("tenant_audit_runtime_mismatch")
        if count > MAX_EVENTS:
            raise MissionDenied("audit_capture_exceeds_bounded_event_limit")
        missions = db.execute(
            "SELECT id FROM mission_pg_missions WHERE tenant=%s ORDER BY id LIMIT %s",
            (tenant, MAX_MISSIONS + 1)
        ).fetchall()
        if len(missions) > MAX_MISSIONS:
            raise MissionDenied("audit_capture_exceeds_bounded_mission_limit")
        chains = []
        for mission in missions:
            mid = mission["id"]
            rows = db.execute(
                """SELECT seq,kind,recorded_at,payload,prev_hash,event_hash
                   FROM mission_pg_events WHERE tenant=%s AND mission_id=%s ORDER BY seq LIMIT %s""",
                (tenant, mid, MAX_EVENTS - count + 1)
            ).fetchall()
            if len(rows) > MAX_EVENTS - count:
                raise MissionDenied("audit_capture_exceeds_bounded_event_limit")
            n, last = _verify_chain(control, tenant, mid, rows)
            if n < 1:
                raise MissionDenied("mission_audit_history_missing")
            count += n
            if count > MAX_EVENTS:
                raise MissionDenied("audit_capture_exceeds_bounded_event_limit")
            chains.append({"mission_id": mid, "event_count": n, "last_hash": last})
        result = {
            "format": FORMAT,
            "tenant": tenant,
            "captured_at": at.astimezone(timezone.utc).isoformat(),
            "schema_version": 1,
            "tenant_revision": runtime["revision"],
            "execution_suspended": runtime["suspended"],
            "tenant_chain": {"event_count": len(tenant_events), "last_hash": tip},
            "mission_chains": chains,
            "mission_count": len(chains),
            "total_audit_events": count,
            "external_anchor_verified": False,
            "live_payment_or_fulfillment_verified": False,
        }
    return result


def sign(checkpoint: dict, *, key: bytes, kid: str) -> dict:
    """Sign only a validated checkpoint structure, without exposing key bytes."""
    _key(key)
    _valid_kid(kid)
    _validate_structure(checkpoint)
    signature = hmac.new(key, DOMAIN + _canonical(checkpoint).encode("ascii"), hashlib.sha256).hexdigest()
    return {"checkpoint": checkpoint, "signature": {"alg": "HMAC-SHA256", "kid": kid, "mac": signature}}


def _validate_structure(checkpoint: object) -> None:
    if not isinstance(checkpoint, dict) or set(checkpoint) != {
        "format", "tenant", "captured_at", "schema_version", "tenant_revision",
        "execution_suspended", "tenant_chain", "mission_chains", "mission_count",
        "total_audit_events", "external_anchor_verified", "live_payment_or_fulfillment_verified"
    }:
        raise MissionDenied("checkpoint_structure_invalid")
    if checkpoint["format"] != FORMAT or checkpoint["schema_version"] != 1:
        raise MissionDenied("checkpoint_version_invalid")
    _validate_tenant(checkpoint["tenant"])
    stamp = checkpoint["captured_at"]
    try:
        if not isinstance(stamp, str) or datetime.fromisoformat(stamp).utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise MissionDenied("checkpoint_timestamp_invalid") from exc
    if type(checkpoint["tenant_revision"]) is not int or checkpoint["tenant_revision"] < 0:
        raise MissionDenied("checkpoint_revision_invalid")
    if type(checkpoint["execution_suspended"]) is not bool:
        raise MissionDenied("checkpoint_suspension_invalid")
    if checkpoint["external_anchor_verified"] is not False or checkpoint["live_payment_or_fulfillment_verified"] is not False:
        raise MissionDenied("checkpoint_unverifiable_claim")
    chain = checkpoint["tenant_chain"]
    if (not isinstance(chain, dict) or set(chain) != {"event_count", "last_hash"} or
            type(chain["event_count"]) is not int or chain["event_count"] < 1 or
            not isinstance(chain["last_hash"], str) or not HEX.fullmatch(chain["last_hash"])):
        raise MissionDenied("checkpoint_tenant_chain_invalid")
    items = checkpoint["mission_chains"]
    if not isinstance(items, list) or len(items) > MAX_MISSIONS or type(checkpoint["mission_count"]) is not int or checkpoint["mission_count"] != len(items):
        raise MissionDenied("checkpoint_mission_count_invalid")
    seen, last = set(), ""
    total = chain["event_count"]
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"mission_id", "event_count", "last_hash"} or
                not isinstance(item["mission_id"], str) or len(item["mission_id"]) > 128 or
                not item["mission_id"].startswith("mis_") or
                type(item["event_count"]) is not int or item["event_count"] < 1 or
                not isinstance(item["last_hash"], str) or not HEX.fullmatch(item["last_hash"])):
            raise MissionDenied("checkpoint_mission_chain_invalid")
        mid = item["mission_id"]
        if mid in seen or mid <= last:
            raise MissionDenied("checkpoint_mission_order_invalid")
        seen.add(mid)
        last = mid
        total += item["event_count"]
    if type(checkpoint["total_audit_events"]) is not int or checkpoint["total_audit_events"] != total or total > MAX_EVENTS:
        raise MissionDenied("checkpoint_event_count_invalid")


def verify(document: object, *, key: bytes, expected_kid: str) -> dict:
    """Cryptographically verify a detached checkpoint; no live DB required."""
    _key(key)
    _valid_kid(expected_kid)
    if not isinstance(document, dict) or set(document) != {"checkpoint", "signature"}:
        raise MissionDenied("signed_checkpoint_structure_invalid")
    checkpoint = document["checkpoint"]
    _validate_structure(checkpoint)
    envelope = document["signature"]
    if (not isinstance(envelope, dict) or set(envelope) != {"alg", "kid", "mac"} or
            envelope["alg"] != "HMAC-SHA256" or envelope["kid"] != expected_kid or
            not isinstance(envelope["mac"], str) or not HEX.fullmatch(envelope["mac"])):
        raise MissionDenied("signed_checkpoint_signature_metadata_invalid")
    expected = hmac.new(key, DOMAIN + _canonical(checkpoint).encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, envelope["mac"]):
        raise MissionDenied("signed_checkpoint_signature_mismatch")
    return {"verified": True, "tenant": checkpoint["tenant"],
            "mission_count": checkpoint["mission_count"],
            "audit_event_count": checkpoint["total_audit_events"],
            "independently_retained": False}


def verify_database_prefix(control, *, document: dict, key: bytes, kid: str) -> dict:
    """Require current PG history to contain every checkpointed chain prefix.

    The full live chains are revalidated first (including events appended since
    the checkpoint); exact historical tips must still exist. No db writes.
    """
    details = verify(document, key=key, expected_kid=kid)
    expected = document["checkpoint"]
    present = capture(control, tenant=expected["tenant"])
    # Re-capture may have newer entries. Compare checkpoint sequence hashes
    # inside a second serialized transaction and reject missing/deleted tips.
    with control._tx() as db:
        control._lock_tenant(db, expected["tenant"])
        ch = expected["tenant_chain"]
        row = db.execute(
            "SELECT event_hash FROM mission_pg_tenant_events WHERE tenant=%s AND seq=%s",
            (expected["tenant"], ch["event_count"])
        ).fetchone()
        if row is None or not hmac.compare_digest(row["event_hash"], ch["last_hash"]):
            raise MissionDenied("checkpoint_tenant_prefix_missing_or_changed")
        for mission in expected["mission_chains"]:
            row = db.execute(
                """SELECT event_hash FROM mission_pg_events
                   WHERE tenant=%s AND mission_id=%s AND seq=%s""",
                (expected["tenant"], mission["mission_id"], mission["event_count"])
            ).fetchone()
            if row is None or not hmac.compare_digest(row["event_hash"], mission["last_hash"]):
                raise MissionDenied("checkpoint_mission_prefix_missing_or_changed")
    return {**details, "database_prefix_verified": True,
            "newer_audit_events_possible": present["total_audit_events"] > expected["total_audit_events"]}


def private_write(document: dict, *, output: Path) -> None:
    """Create a new private checkpoint (0600) outside Git, never overwrite."""
    if not isinstance(output, Path) or not output.is_absolute() or output.exists() or output.is_symlink():
        raise MissionDenied("absolute_new_private_checkpoint_path_required")
    location = output.resolve(strict=False)
    if any((ancestor / ".git").exists() for ancestor in location.parents):
        raise MissionDenied("checkpoint_inside_git_checkout")
    location.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name == "posix" and location.parent.stat().st_mode & 0o077:
        raise MissionDenied("private_checkpoint_directory_required")
    raw = (_canonical(document) + "\n").encode("ascii")
    if len(raw) > MAX_ANCHOR_BYTES:
        raise MissionDenied("signed_checkpoint_too_large")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(location, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as writer:
            writer.write(raw)
            writer.flush()
            os.fsync(writer.fileno())
    except BaseException:
        location.unlink(missing_ok=True)
        raise


def private_read(path: Path) -> dict:
    if not isinstance(path, Path) or not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise MissionDenied("private_checkpoint_file_unavailable")
    if path.stat().st_size > MAX_ANCHOR_BYTES or os.name == "posix" and path.stat().st_mode & 0o077:
        raise MissionDenied("checkpoint_size_or_permissions_unsafe")
    try:
        with path.open("rb") as infile:
            raw = infile.read(MAX_ANCHOR_BYTES + 1)
        if len(raw) > MAX_ANCHOR_BYTES:
            raise MissionDenied("signed_checkpoint_too_large")
        return json.loads(raw.decode("ascii"), object_pairs_hook=_unique_pairs)
    except MissionDenied:
        raise
    except (ValueError, UnicodeError, TypeError) as exc:
        raise MissionDenied("malformed_signed_checkpoint") from exc


def _unique_pairs(items):
    result = {}
    for k, v in items:
        if k in result:
            raise MissionDenied("duplicate_checkpoint_json_key")
        result[k] = v
    return result