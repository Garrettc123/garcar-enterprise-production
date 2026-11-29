"""Mission Control next-gen operator controls; tests use local fake records only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from enterprise.mission_api import router
from enterprise.mission_control import MissionControl, MissionConflict, MissionDenied, MissionError

NOW=datetime(2026,11,29,20,0,tzinfo=timezone.utc)
D=hashlib.sha256(b"fixture-only-operator-owned-data").hexdigest()
OP="garcar-operator-test-012345678901234567890"
WK="garcar-worker-test-01234567890123456789012"
COP="client-a-operator-test-01234567890123456"
CWK="client-a-worker-test-0123456789012345678"

@pytest.fixture
def ctx(tmp_path):
    path=tmp_path/"private.sqlite"
    mc=MissionControl(path)
    mc.bootstrap()
    m=mc.create_mission(tenant="garcar",idempotency_key="mission-001",objective="Check authorized internal evidence without any external action",evidence_sha256=D,now=NOW)
    return mc,m["mission_id"],tmp_path


def step(mc, mid, key="step-0001", tenant="garcar", capability="CHECK_POLICY"):
    return mc.propose(tenant=tenant,mission_id=mid,action_key=key,capability=capability,input_sha256=D,now=NOW)["step_id"]


def approve(mc,sid,tenant="garcar"):
    return mc.decide(tenant=tenant,step_id=sid,approve=True,decision_note="Internal advisory approval for tests",now=NOW)


def test_claim_empty_is_not_a_fabricated_success(ctx):
    mc,_,_=ctx
    assert mc.claim_next(tenant="garcar",worker_id="worker-001",now=NOW)=={"status":"EMPTY","step_id":None,"lease_token":None}


def test_unapproved_steps_cannot_be_claimed(ctx):
    mc,mid,_=ctx; sid=step(mc,mid)
    assert mc.claim_next(tenant="garcar",worker_id="worker-001")["status"]=="EMPTY"
    assert mc.worker_step(tenant="garcar",step_id=sid)["status"]=="WAITING_APPROVAL"


def test_claim_next_returns_oldest_approved_only(ctx):
    mc,mid,_=ctx
    first=step(mc,mid,"step-0001")
    second=step(mc,mid,"step-0002")
    approve(mc,first);approve(mc,second)
    out=mc.claim_next(tenant="garcar",worker_id="worker-001",now=NOW)
    assert out["status"]=="RUNNING"
    assert out["step_id"] in {first,second}
    nxt=mc.claim_next(tenant="garcar",worker_id="worker-002",now=NOW)
    assert nxt["status"]=="RUNNING"
    assert {out["step_id"],nxt["step_id"]}=={first,second}
    assert mc.claim_next(tenant="garcar",worker_id="worker-003")["status"]=="EMPTY"


def test_concurrent_atomic_claims_have_no_duplicate(ctx):
    mc,mid,_=ctx
    steps=[step(mc,mid,f"step-{i:04d}") for i in range(15)]
    for sid in steps:approve(mc,sid)
    def take(i):return mc.claim_next(tenant="garcar",worker_id=f"worker-{i:04d}",now=NOW)
    with ThreadPoolExecutor(max_workers=12) as pool: result=list(pool.map(take,range(30)))
    winners=[r["step_id"] for r in result if r["status"]=="RUNNING"]
    assert len(winners)==15 and len(set(winners))==15


def test_filter_only_claims_specified_capability(ctx):
    mc,mid,_=ctx
    sid=step(mc,mid,"scope-001",capability="REVIEW_SCOPE")
    approve(mc,sid)
    assert mc.claim_next(tenant="garcar",worker_id="worker-001",capability="CHECK_POLICY")["status"]=="EMPTY"
    assert mc.claim_next(tenant="garcar",worker_id="worker-001",capability="REVIEW_SCOPE")["step_id"]==sid


def test_cancel_running_revokes_lease_immediately(ctx):
    mc,mid,_=ctx; sid=step(mc,mid);approve(mc,sid)
    lease=mc.lease(tenant="garcar",step_id=sid,worker_id="worker-001",now=NOW)
    out=mc.cancel(tenant="garcar",step_id=sid,reason="Operator halted processing for review",now=NOW)
    assert out["cancelled"] and out["status"]=="REJECTED"
    with pytest.raises(MissionDenied,match="lease_token_mismatch"):
        mc.complete(tenant="garcar",step_id=sid,lease_token=lease["lease_token"],result_sha256=D,success=True,now=NOW+timedelta(seconds=1))
    assert [e["kind"] for e in mc.timeline(tenant="garcar",mission_id=mid)["events"]][-1]=="STEP_CANCELLED"


def test_cancel_waiting_approval_and_ready(ctx):
    mc,mid,_=ctx
    waiting=step(mc,mid)
    ready=step(mc,mid,"step-0002"); approve(mc,ready)
    for sid in (waiting,ready):
        assert mc.cancel(tenant="garcar",step_id=sid,reason="Explicit operator cancellation")["cancelled"]
        with pytest.raises(MissionConflict):mc.lease(tenant="garcar",step_id=sid,worker_id="worker-001")


def test_cancel_terminal_rejected(ctx):
    mc,mid,_=ctx;sid=step(mc,mid);approve(mc,sid)
    mc.cancel(tenant="garcar",step_id=sid,reason="Operator cancelled internal job")
    with pytest.raises(MissionConflict):mc.cancel(tenant="garcar",step_id=sid,reason="Operator cancelled internal job")


def test_kill_switch_blocks_new_claim_and_named_lease(ctx,monkeypatch):
    mc,mid,folder=ctx;sid=step(mc,mid);approve(mc,sid)
    kill=folder/"HALT";kill.write_text("stop")
    monkeypatch.setenv("GARCAR_MISSION_KILL_FILE",str(kill))
    with pytest.raises(MissionDenied,match="execution_suspended"):
        mc.lease(tenant="garcar",step_id=sid,worker_id="worker-001")
    with pytest.raises(MissionDenied,match="execution_suspended"):
        mc.claim_next(tenant="garcar",worker_id="worker-001")
    assert mc.snapshot(tenant="garcar",mission_id=mid)["steps"][0]["status"]=="READY"
    assert mc.metrics(tenant="garcar")["mission_count"]==1


def test_kill_rejects_relative_path(ctx,monkeypatch):
    mc,mid,_=ctx;sid=step(mc,mid);approve(mc,sid)
    monkeypatch.setenv("GARCAR_MISSION_KILL_FILE","HALT")
    with pytest.raises(MissionDenied,match="kill_configuration_invalid"):
        mc.lease(tenant="garcar",step_id=sid,worker_id="worker-001")


def test_kill_can_be_cleared_only_by_operator_fs_action(ctx,monkeypatch):
    mc,mid,folder=ctx;sid=step(mc,mid);approve(mc,sid)
    kill=folder/"HALT";kill.touch()
    monkeypatch.setenv("GARCAR_MISSION_KILL_FILE",str(kill))
    with pytest.raises(MissionDenied):mc.claim_next(tenant="garcar",worker_id="worker-001")
    kill.unlink()
    assert mc.claim_next(tenant="garcar",worker_id="worker-001")["step_id"]==sid


def test_list_steps_is_paged_and_leak_free(ctx):
    mc,mid,_=ctx
    for i in range(8):step(mc,mid,f"step-{i:04d}")
    first=mc.list_steps(tenant="garcar",limit=3)
    second=mc.list_steps(tenant="garcar",limit=3,offset=first["next_offset"])
    third=mc.list_steps(tenant="garcar",limit=3,offset=second["next_offset"])
    ids=[x["id"] for part in (first,second,third) for x in part["steps"]]
    assert len(ids)==len(set(ids))==8
    assert third["next_offset"] is None
    assert "lease_token" not in str(first)


def test_list_filter_status(ctx):
    mc,mid,_=ctx
    sid=step(mc,mid);approve(mc,sid)
    assert mc.list_steps(tenant="garcar",status="READY")["steps"][0]["id"]==sid
    assert mc.list_steps(tenant="garcar",status="FAILED")["steps"]==[]


def test_metrics_do_not_claim_revenue(ctx):
    mc,mid,_=ctx
    s=step(mc,mid);approve(mc,s)
    m=mc.metrics(tenant="garcar")
    assert m["mission_count"]==1 and m["step_counts"]=={"READY":1}
    assert m["revenue_verified_usd"] is None and not m["external_execution_enabled"]


def test_tenant_queue_isolation(ctx):
    mc,mid,_=ctx;sid=step(mc,mid);approve(mc,sid)
    assert mc.list_steps(tenant="client-a")["steps"]==[]
    assert mc.metrics(tenant="client-a")["mission_count"]==0
    assert mc.claim_next(tenant="client-a",worker_id="worker-001")["status"]=="EMPTY"
    with pytest.raises(MissionDenied):mc.cancel(tenant="client-a",step_id=sid,reason="This tenant may not operate it")


@pytest.mark.parametrize("bad",[0,-1,101,1.25,True,[],"3"])
def test_invalid_limit_fails_closed(ctx,bad):
    mc,_,_=ctx
    with pytest.raises(MissionError):mc.list_steps(tenant="garcar",limit=bad)


@pytest.mark.parametrize("bad",[-1,10001,True,"2",None])
def test_invalid_offset_fails_closed(ctx,bad):
    mc,_,_=ctx
    with pytest.raises(MissionError):mc.list_steps(tenant="garcar",offset=bad)


@pytest.mark.parametrize("bad",["SEND_EMAIL","TRADE","",object()])
def test_invalid_capability_claim_denied(ctx,bad):
    mc,_,_=ctx
    with pytest.raises(MissionDenied):mc.claim_next(tenant="garcar",worker_id="worker-001",capability=bad)


@pytest.mark.parametrize("bad",["", "stop",None,True, "x"*300])
def test_invalid_cancel_reason(ctx,bad):
    mc,mid,_=ctx;sid=step(mc,mid)
    with pytest.raises(MissionError):mc.cancel(tenant="garcar",step_id=sid,reason=bad)


def api_client(ctx, monkeypatch, tenants="garcar,client-a", mapping=None):
    mc, _, _=ctx
    keys=mapping if mapping is not None else {"garcar":{"operator":OP,"worker":WK},"client-a":{"operator":COP,"worker":CWK}}
    monkeypatch.setenv("GARCAR_MISSION_DB_PATH",str(mc.path))
    monkeypatch.setenv("GARCAR_MISSION_TENANTS",tenants)
    monkeypatch.setenv("GARCAR_MISSION_TENANT_TOKENS_JSON",json.dumps(keys))
    app=FastAPI();app.include_router(router)
    return TestClient(app)


def hdr(token, tenant="garcar"):
    return {"Authorization":"Bearer "+token,"X-Garcar-Tenant":tenant}


def test_api_distinct_tenant_tokens_block_cross_tenant(ctx,monkeypatch):
    mc,mid,_=ctx;client=api_client(ctx,monkeypatch)
    assert client.get(f"/v1/mission-control/tenants/garcar/missions/{mid}",headers=hdr(COP)).status_code==401
    assert client.get(f"/v1/mission-control/tenants/garcar/missions/{mid}",headers=hdr(OP)).status_code==200
    assert client.get(f"/v1/mission-control/tenants/client-a/missions/{mid}",headers=hdr(COP,"client-a")).status_code==403
    assert client.get(f"/v1/mission-control/tenants/client-a/missions/{mid}",headers=hdr(OP,"client-a")).status_code==401


def test_api_worker_cannot_cancel_or_list(ctx,monkeypatch):
    mc,mid,_=ctx;sid=step(mc,mid);client=api_client(ctx,monkeypatch)
    root="/v1/mission-control/tenants/garcar"
    assert client.post(f"{root}/steps/{sid}/cancel",json={"reason":"Operator would cancel job"},headers=hdr(WK)).status_code==401
    assert client.get(f"{root}/steps",headers=hdr(WK)).status_code==401
    assert client.get(f"{root}/metrics",headers=hdr(WK)).status_code==401


def test_api_operator_cannot_lease_or_claim(ctx,monkeypatch):
    mc,mid,_=ctx;sid=step(mc,mid);approve(mc,sid);client=api_client(ctx,monkeypatch)
    root="/v1/mission-control/tenants/garcar"
    assert client.post(f"{root}/steps/{sid}/lease",json={"worker_id":"worker-0001"},headers=hdr(OP)).status_code==401
    assert client.post(f"{root}/steps/claim-next",json={"worker_id":"worker-0001"},headers=hdr(OP)).status_code==401


def test_api_operator_lists_and_worker_claims(ctx,monkeypatch):
    mc,mid,_=ctx;sid=step(mc,mid);approve(mc,sid);client=api_client(ctx,monkeypatch)
    root="/v1/mission-control/tenants/garcar"
    listing=client.get(f"{root}/steps?status=READY&limit=1",headers=hdr(OP))
    assert listing.status_code==200 and listing.json()["steps"][0]["id"]==sid
    metrics=client.get(f"{root}/metrics",headers=hdr(OP))
    assert metrics.status_code==200 and metrics.json()["mission_count"]==1
    lease=client.post(f"{root}/steps/claim-next",json={"worker_id":"worker-0001"},headers=hdr(WK))
    assert lease.status_code==200 and lease.json()["step_id"]==sid
    assert client.post(f"{root}/steps/{sid}/cancel",json={"reason":"Operator cancel after claim"},headers=hdr(OP)).status_code==200
    assert mc.timeline(tenant="garcar",mission_id=mid)["verified"]


def test_api_shared_global_tokens_rejected_for_multi_tenant(ctx,monkeypatch):
    mc,mid,_=ctx
    client=api_client(ctx,monkeypatch)
    monkeypatch.delenv("GARCAR_MISSION_TENANT_TOKENS_JSON",raising=False)
    monkeypatch.setenv("GARCAR_MISSION_OPERATOR_TOKEN",OP)
    monkeypatch.setenv("GARCAR_MISSION_WORKER_TOKEN",WK)
    assert client.get("/v1/mission-control/readyz").status_code==503
    assert client.get(f"/v1/mission-control/tenants/garcar/missions/{mid}",headers=hdr(OP)).status_code==503


def test_api_single_tenant_legacy_credentials_still_usable(ctx,monkeypatch):
    mc,mid,_=ctx
    client=api_client(ctx,monkeypatch,tenants="garcar",mapping={"garcar":{"operator":OP,"worker":WK}})
    monkeypatch.delenv("GARCAR_MISSION_TENANT_TOKENS_JSON",raising=False)
    monkeypatch.setenv("GARCAR_MISSION_OPERATOR_TOKEN",OP)
    monkeypatch.setenv("GARCAR_MISSION_WORKER_TOKEN",WK)
    assert client.get("/v1/mission-control/readyz").status_code==200
    assert client.get(f"/v1/mission-control/tenants/garcar/missions/{mid}",headers=hdr(OP)).status_code==200


@pytest.mark.parametrize("broken",[
    {},
    {"garcar":{"operator":OP,"worker":WK}},
    {"garcar":{"operator":OP,"worker":WK},"client-a":{"operator":OP,"worker":CWK}},
    {"garcar":{"operator":OP,"worker":OP},"client-a":{"operator":COP,"worker":CWK}},
    {"garcar":{"operator":"tiny","worker":WK},"client-a":{"operator":COP,"worker":CWK}},
    {"garcar":{"operator":OP,"worker":WK},"client-a":{"operator":COP,"worker":CWK,"admin":OP}},
])
def test_bad_multi_tenant_credential_map_fails_closed(ctx,monkeypatch,broken):
    client=api_client(ctx,monkeypatch,mapping=broken)
    assert client.get("/v1/mission-control/readyz").status_code==503


def test_no_customer_side_effect_routes(ctx,monkeypatch):
    client=api_client(ctx,monkeypatch)
    paths={r.path for r in client.app.routes if hasattr(r,"path")}
    assert not any(x in p for p in paths for x in ("/send", "/charge", "/trade", "/deploy"))
