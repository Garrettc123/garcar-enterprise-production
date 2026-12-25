"""Real PostgreSQL 16/18 audit-anchor integration; disposable CI database only."""
from pathlib import Path
from uuid import uuid4
import os

import pytest

from enterprise.mission_control import MissionConflict, MissionDenied
from enterprise.mission_pg import MissionPgControl
from enterprise.mission_pg_anchor import capture, sign, verify_database_prefix

DSN = os.environ.get("GARCAR_PG_TEST_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="requires the CI-only disposable PostgreSQL server")
KEY = b"offline-test-key-do-not-ever-use-in-production-0000001"
KID = "ephemeral-audit-key"


@pytest.fixture(scope="module")
def db():
    if not DSN:
        pytest.skip("no local PostgreSQL test server")
    from psycopg.conninfo import conninfo_to_dict
    parsed = conninfo_to_dict(DSN)
    assert parsed.get("dbname") == "garcar_mission_pg_test"
    assert parsed.get("host") in {"127.0.0.1", "localhost"}
    control = MissionPgControl(dsn=DSN, min_connections=1, max_connections=3, allow_insecure_loopback=True)
    try:
        try:
            control.bootstrap()
        except MissionConflict as exc:
            if "postgres_schema_already_installed" not in str(exc):
                raise
        yield control
    finally:
        control.close()


@pytest.fixture
def tenant(db):
    name = "a" + uuid4().hex[:18]
    db.provision_tenant(tenant=name)
    # Audit can be captured while the tenant is suspended.
    return name


def new_mission(db, tenant):
    return db.create_mission(tenant=tenant, idempotency_key="independent-anchor-0001",
        objective="Verify signed audit anchors for authorized advisory work",
        evidence_sha256="a"*64)["mission_id"]


def test_checkpoint_captures_real_db_and_survives_append(db, tenant):
    mid = new_mission(db, tenant)
    snapshot = capture(db, tenant=tenant)
    assert snapshot["tenant"] == tenant
    assert snapshot["execution_suspended"] is True
    assert snapshot["mission_count"] == 1
    assert snapshot["total_audit_events"] >= 2
    signed = sign(snapshot, key=KEY, kid=KID)
    assert verify_database_prefix(db, document=signed, key=KEY, kid=KID)["database_prefix_verified"]
    db.propose(tenant=tenant, mission_id=mid, action_key="analysis-0001",
               capability="ANALYZE_EVIDENCE", input_sha256="a"*64)
    verification = verify_database_prefix(db, document=signed, key=KEY, kid=KID)
    assert verification["newer_audit_events_possible"]


def test_checkpoint_rejects_silent_history_rewrite(db, tenant):
    mid = new_mission(db, tenant)
    old = sign(capture(db, tenant=tenant), key=KEY, kid=KID)
    with db._tx() as conn:
        conn.execute("""UPDATE mission_pg_events SET kind='FAKE' WHERE tenant=%s AND mission_id=%s AND seq=1""",(tenant,mid))
    with pytest.raises(MissionDenied, match="audit_chain_invalid"):
        capture(db, tenant=tenant)
    with pytest.raises(MissionDenied, match="audit_chain_invalid"):
        verify_database_prefix(db, document=old, key=KEY, kid=KID)


def test_checkpoint_rejects_different_tenant(db, tenant):
    signed = sign(capture(db, tenant=tenant), key=KEY, kid=KID)
    new_tenant = "b" + uuid4().hex[:18]
    db.provision_tenant(tenant=new_tenant)
    signed["checkpoint"]["tenant"] = new_tenant
    with pytest.raises(MissionDenied):
        verify_database_prefix(db, document=signed, key=KEY, kid=KID)


def test_checkpoint_runtime_prefix_rewrite_rejected(db, tenant):
    signed = sign(capture(db, tenant=tenant), key=KEY, kid=KID)
    # Alter a historical tenant event. The tip alone might still match, so
    # capture must verify the entire chain before signing/validating.
    with db._tx() as conn:
        conn.execute("""UPDATE mission_pg_tenant_events SET kind='REWRITTEN' WHERE tenant=%s AND seq=1""",(tenant,))
    with pytest.raises(MissionDenied, match="audit_chain_invalid"):
        verify_database_prefix(db, document=signed, key=KEY, kid=KID)
