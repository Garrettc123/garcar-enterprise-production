"""Real PostgreSQL 16: existing HTTP API + bounded worker, not just the adapter.

Runs only in ephemeral localhost CI. No charges, CRM operations or outbound.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from enterprise.mission_backend import POSTGRES_ACK, close_api_pool
from enterprise.mission_api import router
from enterprise.mission_pg import MissionPgControl
from enterprise.mission_worker import run_once
from enterprise.mission_control import MissionConflict

DSN = os.environ.get("GARCAR_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL 16 CI service")


def client_pg():
    return MissionPgControl(dsn=DSN, allow_insecure_loopback=True)


@pytest.fixture(scope="module", autouse=True)
def schema():
    if DSN is None:
        return
    pg = client_pg()
    try:
        try:
            pg.bootstrap()
        except MissionConflict as exc:
            if "postgres_schema_already_installed" not in str(exc):
                raise
    finally:
        pg.close()


@pytest.fixture
def service(monkeypatch):
    pg = client_pg()
    tenant = "t" + uuid4().hex[:16]
    pg.provision_tenant(tenant=tenant)
    pg.set_tenant_suspension(tenant=tenant, suspended=False,
                             reason="Operator approved isolated CI integration")
    operator, worker = "o" * 48, "w" * 48
    values = {
        "GARCAR_MISSION_BACKEND": "postgres",
        "GARCAR_MISSION_POSTGRES_ACK": POSTGRES_ACK,
        "GARCAR_MISSION_PG_DSN": DSN,
        "GARCAR_MISSION_PG_LOOPBACK_CI_ACK": "EPHEMERAL_LOCAL_PG16_CI_ONLY",
        "GARCAR_MISSION_AUTH_MODE": "static",
        "GARCAR_MISSION_TENANTS": tenant,
        "GARCAR_MISSION_TENANT_TOKENS_JSON": json.dumps({tenant: {"operator":operator,"worker":worker}}),
    }
    close_api_pool()
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    # An app with no hidden payments or send endpoints.
    app = FastAPI()
    app.include_router(router)
    cli = TestClient(app)
    yield (pg, tenant, cli, operator, worker)
    close_api_pool()
    pg.close()


def headers(tenant, secret):
    return {"X-Garcar-Tenant": tenant, "Authorization": "Bearer " + secret}


def test_api_worker_postgres_end_to_end(service, tmp_path):
    pg, tenant, http, operator, worker = service
    source = tmp_path / "input.json"
    source.write_text(json.dumps({"internal": "research only"}))
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    base = f"/v1/mission-control/tenants/{tenant}"
    op = headers(tenant, operator)
    wk = headers(tenant, worker)
    assert http.get("/v1/mission-control/readyz").status_code == 200
    assert http.get("/v1/mission-control/readyz").json()["storage_backend"] == "postgres"
    mission = http.post(base + "/missions", headers=op,
                        json={"idempotency_key":"ci-mission-0001",
                              "objective":"Classify internal authorized evidence only",
                              "evidence_sha256":digest})
    assert mission.status_code == 201, mission.text
    mid = mission.json()["mission_id"]
    again = http.post(base + "/missions", headers=op,
                      json={"idempotency_key":"ci-mission-0001",
                            "objective":"Classify internal authorized evidence only",
                            "evidence_sha256":digest})
    assert again.status_code == 201 and again.json()["duplicate"]
    proposed = http.post(base + f"/missions/{mid}/steps", headers=op,
                         json={"action_key":"ci-review-0001","capability":"ANALYZE_EVIDENCE",
                               "input_sha256":digest})
    assert proposed.status_code == 201, proposed.text
    sid = proposed.json()["step_id"]
    assert http.post(base + f"/steps/{sid}/decision", headers=wk,
                     json={"approve":True,"reason":"Only internal information"}).status_code == 401
    approved = http.post(base + f"/steps/{sid}/decision", headers=op,
                         json={"approve":True,"reason":"Authorized test evidence review"})
    assert approved.status_code == 200, approved.text
    assert http.post(base + "/steps/claim-next", headers=op,
                     json={"worker_id":"worker-0001"}).status_code == 401
    wrong = http.get(f"/v1/mission-control/tenants/other99/missions/{mid}", headers=op)
    assert wrong.status_code in (401, 404)

    # A separate, real worker connection executes the authorized deterministic step.
    result = run_once(control=pg, tenant=tenant, step_id=sid,
                      worker_id="ci-agent-0001", source=source,
                      output=tmp_path / "result.json")
    assert result["status"] == "SUCCEEDED"
    assert result["external_actions"] == 0
    state = http.get(base + f"/missions/{mid}", headers=op)
    assert state.status_code == 200
    assert state.json()["steps"][0]["status"] == "SUCCEEDED"
    timeline = http.get(base + f"/missions/{mid}/timeline", headers=op)
    assert timeline.status_code == 200 and timeline.json()["verified"]
    metrics = http.get(base + "/metrics", headers=op)
    assert metrics.status_code == 200 and metrics.json()["step_counts"]["SUCCEEDED"] == 1
    assert http.post(base + "/steps/claim-next", headers=wk,
                     json={"worker_id":"worker-0001"}).json()["status"] == "EMPTY"


def test_api_suspension_blocks_and_revokes_real_postgres_leases(service):
    pg, tenant, http, operator, worker = service
    digest = "c" * 64
    base = f"/v1/mission-control/tenants/{tenant}"
    op, wk = headers(tenant, operator), headers(tenant, worker)
    mission = http.post(base+"/missions",headers=op,json={
        "idempotency_key":"ci-mission-0002", "objective":"Research approved internal records",
        "evidence_sha256":digest}).json()["mission_id"]
    sid = http.post(base+f"/missions/{mission}/steps",headers=op,json={
        "action_key":"ci-review-0002","capability":"REVIEW_SCOPE",
        "input_sha256":digest}).json()["step_id"]
    assert http.post(base+f"/steps/{sid}/decision",headers=op,
                     json={"approve":True,"reason":"Operator approves bounded scope review"}).status_code == 200
    lease = http.post(base+"/steps/claim-next",headers=wk,json={"worker_id":"worker-0002"})
    assert lease.status_code == 200 and lease.json()["status"] == "RUNNING"
    token = lease.json()["lease_token"]
    stop = http.post(base+"/runtime/suspend",headers=op,
                     json={"reason":"Authorized emergency stop for test"})
    assert stop.status_code == 200
    assert stop.json()["revoked_leases"] == 1
    denied = http.post(base+f"/steps/{sid}/complete",headers=wk,json={
        "lease_token":token,"result_sha256":"d"*64,"success":True})
    assert denied.status_code == 403
    blocked = http.post(base+"/steps/claim-next",headers=wk,json={"worker_id":"worker-0002"})
    assert blocked.status_code == 403
    assert http.get(base+"/runtime/audit",headers=op).json()["verified"]
    restarted = http.post(base+"/runtime/resume",headers=op,
                          json={"reason":"Authorized test restart after inspection"})
    assert restarted.status_code == 200
    assert pg.worker_step(tenant=tenant,step_id=sid)["status"] == "REJECTED"
