"""Real ephemeral PG migration and reapproval; NEVER connects to user data."""
from pathlib import Path
from uuid import uuid4
import os
import pytest

from enterprise.mission_control import MissionControl, MissionDenied, MissionConflict
from enterprise.mission_ops import backup
from enterprise.mission_pg import MissionPgControl
from enterprise.mission_pg_migrate import export_backup, import_bundle, IMPORT_ACK

DSN=os.environ.get("GARCAR_PG_TEST_DSN")
pytestmark=pytest.mark.skipif(not DSN,reason="requires disposable PostgreSQL 16 CI service")


def test_isolated_backup_to_postgres_requires_new_approval(tmp_path):
    from psycopg.conninfo import conninfo_to_dict
    conn=conninfo_to_dict(DSN)
    assert conn["host"]=="127.0.0.1" and conn["dbname"]=="garcar_mission_pg_test"
    pg=MissionPgControl(dsn=DSN,allow_insecure_loopback=True)
    try:
        pg.bootstrap()
        source=MissionControl(tmp_path/"original.sqlite3")
        source.bootstrap()
        tenant="t"+uuid4().hex[:14]
        mission=source.create_mission(tenant=tenant,idempotency_key="migrate-0001",
            objective="Review existing internal evidence before any new execution",
            evidence_sha256="a"*64)["mission_id"]
        sid=source.propose(tenant=tenant,mission_id=mission,action_key="analyze-0001",
            capability="ANALYZE_EVIDENCE",input_sha256="b"*64)["step_id"]
        source.decide(tenant=tenant,step_id=sid,approve=True,
            decision_note="Approved internal advisory workflow before migration")
        source.set_tenant_suspension(tenant=tenant,suspended=True,
            reason="Freeze offline advisory data for staging import")
        backed=backup(source,tmp_path/"frozen.sqlite3")
        package=tmp_path/"private-export.json"
        manifest=export_backup(source=tmp_path/"frozen.sqlite3",
            expected_source_sha256=backed["sha256"],output=package)
        with pytest.raises(MissionDenied,match="explicit_isolated_import_approval_required"):
            import_bundle(control=pg,source=package,
                          expected_bundle_sha256=manifest["export_sha256"],operator_ack="missing")
        imported=import_bundle(control=pg,source=package,
            expected_bundle_sha256=manifest["export_sha256"],operator_ack=IMPORT_ACK)
        assert imported["import_complete"]
        assert imported["counts"]["missions"]==1
        assert imported["approvals_revoked"]==1
        assert imported["all_tenants_suspended"] is True
        assert pg.tenant_status(tenant=tenant)["execution_suspended"] is True
        assert pg.worker_step(tenant=tenant,step_id=sid)["status"]=="WAITING_APPROVAL"
        assert pg.timeline(tenant=tenant,mission_id=mission)["verified"]
        assert pg.tenant_timeline(tenant=tenant)["verified"]
        with pytest.raises(MissionDenied):
            pg.claim_next(tenant=tenant,worker_id="worker-0001")
        with pytest.raises(MissionConflict,match="isolated_postgres_target_not_empty"):
            import_bundle(control=pg,source=package,
                expected_bundle_sha256=manifest["export_sha256"],operator_ack=IMPORT_ACK)
        # Explicit, separately authenticated operator actions are still required.
        pg.decide(tenant=tenant,step_id=sid,approve=True,
            decision_note="Post-import operator reverified the evidence")
        pg.set_tenant_suspension(tenant=tenant,suspended=False,
            reason="Operator approves bounded post-import staging review")
        lease=pg.claim_next(tenant=tenant,worker_id="worker-0002")
        assert lease["step_id"]==sid
        assert pg.complete(tenant=tenant,step_id=sid,
            lease_token=lease["lease_token"],result_sha256="c"*64,success=True)["status"]=="SUCCEEDED"
        assert pg.timeline(tenant=tenant,mission_id=mission)["verified"]
        assert pg.tenant_timeline(tenant=tenant)["verified"]
    finally:
        pg.close()
