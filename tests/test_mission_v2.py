"""Mission Control v2 tenant kill, atomic revocation, migration and audit tests.

All examples use private local SQLite only. No network/provider/paid activity.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from enterprise.mission_control import MissionControl, MissionDenied, MissionError, MissionConflict
from enterprise.mission_ops import backup
from enterprise.mission_ops_cli import main as ops_cli
from enterprise.mission_api import router

D = hashlib.sha256(b"v2 internal fixture").hexdigest()
NOW = datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc)
OP = "operator-isolated-local-token-abcdefghijklmnopqrstuvwxyz"
WK = "worker-isolated-local-token-abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def control(tmp_path):
    db = MissionControl(tmp_path / "db.sqlite")
    db.bootstrap()
    return db


def new(control, tenant="garcar", key="mission-0001"):
    mid = control.create_mission(tenant=tenant, idempotency_key=key,
        objective="Analyze authorized internal evidence without external side effects",
        evidence_sha256=D, now=NOW)["mission_id"]
    sid = control.propose(tenant=tenant,mission_id=mid,action_key="task-0001",
        capability="ANALYZE_EVIDENCE",input_sha256=D,now=NOW)["step_id"]
    control.decide(tenant=tenant,step_id=sid,approve=True,
        decision_note="Only internal non-public advisory work",now=NOW)
    return mid,sid


def test_new_database_has_v2_tables_and_per_tenant_state(control):
    assert control.ready()
    mid,sid=new(control)
    state=control.tenant_status(tenant="garcar")
    assert state["execution_suspended"] is False
    assert state["external_execution_enabled"] is False
    assert control.tenant_timeline(tenant="garcar")["verified"]
    assert control.tenant_timeline(tenant="garcar")["event_count"]==0


def test_tenant_stop_revokes_all_active_lease_and_blocks_claim(control):
    mid,sid=new(control)
    lease=control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW)
    result=control.set_tenant_suspension(tenant="garcar",suspended=True,
        reason="Operator emergency halt during evidence review",now=NOW+timedelta(seconds=1))
    assert result["revoked_leases"]==1
    assert result["revision"]==1
    assert control.worker_step(tenant="garcar",step_id=sid)["status"]=="REJECTED"
    with pytest.raises(MissionDenied,match="lease_token_mismatch"):
        control.complete(tenant="garcar",step_id=sid,lease_token=lease["lease_token"],
            result_sha256=D,success=True,now=NOW+timedelta(seconds=2))
    # A second approved step cannot run during the suspension.
    sid2=control.propose(tenant="garcar",mission_id=mid,action_key="task-0002",
        capability="CHECK_POLICY",input_sha256=D,now=NOW)["step_id"]
    control.decide(tenant="garcar",step_id=sid2,approve=True,
        decision_note="Internal controls review only",now=NOW)
    with pytest.raises(MissionDenied,match="tenant_execution_suspended"):
        control.claim_next(tenant="garcar",worker_id="worker-0001",now=NOW+timedelta(seconds=3))
    with pytest.raises(MissionDenied,match="tenant_execution_suspended"):
        control.lease(tenant="garcar",step_id=sid2,worker_id="worker-0001",now=NOW+timedelta(seconds=3))
    assert control.timeline(tenant="garcar",mission_id=mid)["verified"]
    assert control.tenant_timeline(tenant="garcar")["verified"]


def test_only_explicit_resume_unblocks_pending_work(control):
    mid,sid=new(control)
    control.set_tenant_suspension(tenant="garcar",suspended=True,reason="Suspend pending operator review",now=NOW)
    with pytest.raises(MissionDenied):
        control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW)
    result=control.set_tenant_suspension(tenant="garcar",suspended=False,
        reason="Operator authorizes isolated advisory run",now=NOW+timedelta(seconds=2))
    assert result["revision"]==2
    lease=control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW+timedelta(seconds=3))
    assert lease["status"]=="RUNNING"
    assert control.tenant_timeline(tenant="garcar")["event_count"]==2


def test_idempotent_suspend_does_not_duplicate_audit(control):
    new(control)
    one=control.set_tenant_suspension(tenant="garcar",suspended=True,reason="Suspension requested by operator",now=NOW)
    two=control.set_tenant_suspension(tenant="garcar",suspended=True,reason="Repeated suspension request",now=NOW)
    assert one["duplicate"] is False and two["duplicate"] is True
    assert one["revision"]==two["revision"]
    assert control.tenant_timeline(tenant="garcar")["event_count"]==1


def test_one_tenant_suspension_does_not_halt_another(control):
    new(control,tenant="garcar")
    mid,sid=new(control,tenant="client-a")
    control.set_tenant_suspension(tenant="garcar",suspended=True,reason="Operator temporary halt on garcar",now=NOW)
    lease=control.lease(tenant="client-a",step_id=sid,worker_id="worker-0001",now=NOW)
    assert lease["status"]=="RUNNING"
    assert control.tenant_status(tenant="client-a")["execution_suspended"] is False


def test_concurrent_lease_and_stop_cannot_leave_running_step(control):
    mid,sid=new(control)
    def lease_or_stop(which):
        if which == "stop":
            return control.set_tenant_suspension(tenant="garcar",suspended=True,
                reason="Emergency concurrent operator stop",now=NOW)
        try:
            return control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW)
        except MissionDenied:
            return "blocked"
    with ThreadPoolExecutor(max_workers=2) as pool:
        got=list(pool.map(lease_or_stop,["lease","stop"]))
    assert control.worker_step(tenant="garcar",step_id=sid)["status"] != "RUNNING"
    assert control.tenant_status(tenant="garcar")["execution_suspended"]
    assert control.timeline(tenant="garcar",mission_id=mid)["verified"]


def test_tenant_audit_detects_midchain_and_truncation(control):
    new(control)
    control.set_tenant_suspension(tenant="garcar",suspended=True,reason="First operator emergency stop",now=NOW)
    control.set_tenant_suspension(tenant="garcar",suspended=False,reason="Operator approved manual restart",now=NOW+timedelta(seconds=1))
    assert control.tenant_timeline(tenant="garcar")["verified"]
    with sqlite3.connect(control.path) as db:
        db.execute("UPDATE tenant_events SET kind='FORGED' WHERE tenant='garcar' AND seq=1")
    assert not control.tenant_timeline(tenant="garcar")["verified"]
    with pytest.raises(MissionDenied,match="tampered_tenant_control_chain"):
        backup(control,control.path.parent/"backup.sqlite")


def test_deleted_tenant_control_history_is_detected(control):
    new(control)
    control.set_tenant_suspension(tenant="garcar",suspended=True,reason="Operator emergency stop",now=NOW)
    with sqlite3.connect(control.path) as db:
        db.execute("DELETE FROM tenant_events")
    assert not control.tenant_timeline(tenant="garcar")["verified"]
    with pytest.raises(MissionDenied,match="tenant_event_history_integrity_failure"):
        control.set_tenant_suspension(tenant="garcar",suspended=False,reason="Operator requests resume",now=NOW)


def test_admission_quota_is_atomic_and_duplicate_allowed(control,monkeypatch):
    import enterprise.mission_control as mc
    monkeypatch.setattr(mc,"MAX_PENDING_STEPS",1)
    mid,sid=new(control)
    assert control.propose(tenant="garcar",mission_id=mid,action_key="task-0001",
        capability="ANALYZE_EVIDENCE",input_sha256=D)["duplicate"]
    with pytest.raises(MissionDenied,match="quota"):
        control.propose(tenant="garcar",mission_id=mid,action_key="task-0002",
            capability="CHECK_POLICY",input_sha256=D)
    control.cancel(tenant="garcar",step_id=sid,reason="Operator canceled stale advisory")
    p=control.propose(tenant="garcar",mission_id=mid,action_key="task-0002",
            capability="CHECK_POLICY",input_sha256=D)
    assert p["status"]=="WAITING_APPROVAL"


def test_explicit_legacy_migration_holds_existing_work(control):
    mid,sid=new(control)
    # Emulate an existing v1 database from before the new tables were shipped.
    with sqlite3.connect(control.path) as db:
        db.execute("DROP TABLE tenant_events")
        db.execute("DROP TABLE tenant_runtime")
    assert not control.ready()
    assert control.migrate_runtime_schema()["tenants_newly_suspended"]==1
    assert control.ready()
    assert control.tenant_status(tenant="garcar")["execution_suspended"]
    with pytest.raises(MissionDenied,match="tenant_execution_suspended"):
        control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW)
    again=control.migrate_runtime_schema()
    assert again["tenants_newly_suspended"]==0
    assert control.tenant_timeline(tenant="garcar")["verified"]


def test_cli_migration_requires_explicit_verified_backup_ack(control,monkeypatch,capsys):
    import enterprise.mission_ops_cli as cli
    monkeypatch.setattr(sys,"argv",["mission_ops","--db",str(control.path),"upgrade-runtime"])
    assert cli.main()==1
    assert "blocked" in capsys.readouterr().out
    monkeypatch.setattr(sys,"argv",["mission_ops","--db",str(control.path),"upgrade-runtime",
         "--acknowledge-verified-backup"])
    assert cli.main()==0
    assert json.loads(capsys.readouterr().out)["schema"]=="v2"


def test_tenant_operator_only_http_controls(control,monkeypatch):
    mid,sid=new(control)
    monkeypatch.setenv("GARCAR_MISSION_DB_PATH",str(control.path))
    monkeypatch.setenv("GARCAR_MISSION_TENANTS","garcar")
    monkeypatch.setenv("GARCAR_MISSION_TENANT_TOKENS_JSON",json.dumps({"garcar":{"operator":OP,"worker":WK}}))
    app=FastAPI();app.include_router(router)
    client=TestClient(app)
    base="/v1/mission-control/tenants/garcar/runtime"
    op={"Authorization":"Bearer "+OP,"X-Garcar-Tenant":"garcar"}
    wk={"Authorization":"Bearer "+WK,"X-Garcar-Tenant":"garcar"}
    assert client.get(base,headers=wk).status_code==401
    assert client.post(base+"/suspend",json={"reason":"Stop all internal work now"},headers=wk).status_code==401
    resp=client.post(base+"/suspend",json={"reason":"Stop all internal work now"},headers=op)
    assert resp.status_code==200
    assert resp.json()["execution_suspended"]
    assert client.get(base+"/audit",headers=op).json()["verified"]
    assert client.post(base+"/resume",json={"reason":"Approved bounded advisory restart"},headers=op).status_code==200
    assert not client.get(base,headers=op).json()["execution_suspended"]


def test_invalid_reason_never_resumes(control):
    new(control)
    control.set_tenant_suspension(tenant="garcar",suspended=True,reason="operator stopped execution")
    with pytest.raises(MissionError):
        control.set_tenant_suspension(tenant="garcar",suspended=False,reason="short")
    assert control.tenant_status(tenant="garcar")["execution_suspended"]


def test_broken_tenant_chain_tip_blocks_new_lease(control):
    mid,sid=new(control)
    control.set_tenant_suspension(tenant="garcar",suspended=True,
        reason="Pause before checking persistent evidence")
    control.set_tenant_suspension(tenant="garcar",suspended=False,
        reason="Resume narrowly approved internal work")
    with sqlite3.connect(control.path) as db:
        db.execute("DELETE FROM tenant_events WHERE tenant='garcar' AND seq=2")
    with pytest.raises(MissionDenied,match="tenant_control_audit_unverified"):
        control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001")


def test_migration_revokes_existing_running_leases(control):
    mid,sid=new(control)
    leased=control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=NOW)
    with sqlite3.connect(control.path) as db:
        db.execute("DROP TABLE tenant_events")
        db.execute("DROP TABLE tenant_runtime")
    outcome=control.migrate_runtime_schema()
    assert outcome["tenants_newly_suspended"]==1
    assert control.worker_step(tenant="garcar",step_id=sid)["status"]=="REJECTED"
    with pytest.raises(MissionDenied,match="lease_token_mismatch"):
        control.complete(tenant="garcar",step_id=sid,lease_token=leased["lease_token"],
            result_sha256=D,success=True,now=NOW+timedelta(seconds=2))
    assert control.timeline(tenant="garcar",mission_id=mid)["verified"]
