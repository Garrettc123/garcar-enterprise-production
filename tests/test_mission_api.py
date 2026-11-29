"""Real TestClient HTTP requests against a private SQLite ledger, no external actions."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from enterprise.mission_api import router
from enterprise.mission_control import MissionControl

TOKEN_OPERATOR="operator-private-test-token-01234567890123456789"
TOKEN_WORKER="worker-private-test-token-ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIGEST=hashlib.sha256(b"fixture-only").hexdigest()

class APITests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        path=Path(self.tmp.name)/"db.sqlite"
        MissionControl(path).bootstrap()
        keys={"garcar":{"operator":TOKEN_OPERATOR,"worker":TOKEN_WORKER},
              "client-a":{"operator":"client-a-operator-test-token-01234567890123",
                          "worker":"client-a-worker-test-token-012345678901234"}}
        self.env=patch.dict(os.environ,{
            "GARCAR_MISSION_DB_PATH":str(path),"GARCAR_MISSION_TENANTS":"garcar,client-a",
            "GARCAR_MISSION_TENANT_TOKENS_JSON":json.dumps(keys),
        });self.env.start();self.addCleanup(self.env.stop)
        app=FastAPI();app.include_router(router)
        self.client=TestClient(app)
        self.root="/v1/mission-control/tenants/garcar"
        self.op={"Authorization":"Bearer "+TOKEN_OPERATOR,"X-Garcar-Tenant":"garcar"}
        self.worker={"Authorization":"Bearer "+TOKEN_WORKER,"X-Garcar-Tenant":"garcar"}

    def create(self):
        return self.client.post(self.root+"/missions",headers=self.op,json={
            "idempotency_key":"real-operator-001","objective":"Prepare an internal buyer evidence classification",
            "evidence_sha256":DIGEST})

    def test_http_end_to_end(self):
        self.assertEqual(self.client.get("/v1/mission-control/readyz").status_code,200)
        m=self.create();self.assertEqual(m.status_code,201)
        mid=m.json()["mission_id"]
        self.assertTrue(self.create().json()["duplicate"])
        p=self.client.post(self.root+f"/missions/{mid}/steps",headers=self.op,json={
            "action_key":"policy-001","capability":"CHECK_POLICY","input_sha256":DIGEST})
        self.assertEqual(p.status_code,201)
        sid=p.json()["step_id"]
        fail=self.client.post(self.root+f"/steps/{sid}/lease",headers=self.worker,json={"worker_id":"worker-0001","seconds":30})
        self.assertEqual(fail.status_code,409)
        okay=self.client.post(self.root+f"/steps/{sid}/decision",headers=self.op,json={"approve":True,"reason":"Internal analysis approved"})
        self.assertEqual(okay.json()["status"],"READY")
        lease=self.client.post(self.root+f"/steps/{sid}/lease",headers=self.worker,json={"worker_id":"worker-0001","seconds":30})
        self.assertEqual(lease.status_code,200)
        secret=lease.json()["lease_token"]
        completed=self.client.post(self.root+f"/steps/{sid}/complete",headers=self.worker,json={
            "lease_token":secret,"result_sha256":DIGEST,"success":True})
        self.assertEqual(completed.json()["status"],"SUCCEEDED")
        snap=self.client.get(self.root+f"/missions/{mid}",headers=self.op).json()
        self.assertEqual(snap["steps"][0]["status"],"SUCCEEDED")
        self.assertNotIn("lease_token",str(snap))
        timeline=self.client.get(self.root+f"/missions/{mid}/timeline",headers=self.op)
        self.assertEqual(timeline.status_code,200)
        self.assertTrue(timeline.json()["verified"])
        self.assertEqual(timeline.json()["event_count"],5)

    def test_operator_worker_roles_and_tenant_isolation(self):
        mid=self.create().json()["mission_id"]
        self.assertEqual(self.client.post(self.root+"/missions",headers=self.worker,json={
            "idempotency_key":"worker-must-not-create","objective":"An unauthorized mission request",
            "evidence_sha256":DIGEST}).status_code,401)
        self.assertEqual(self.client.get(self.root+f"/missions/{mid}",headers=self.worker).status_code,401)
        other={"Authorization":"Bearer "+TOKEN_OPERATOR,"X-Garcar-Tenant":"client-a"}
        self.assertEqual(self.client.get(self.root+f"/missions/{mid}",headers=other).status_code,404)
        other_tenant={"Authorization":"Bearer client-a-operator-test-token-01234567890123","X-Garcar-Tenant":"client-a"}
        self.assertEqual(self.client.get("/v1/mission-control/tenants/client-a/missions/"+mid,headers=other_tenant).status_code,403)
        self.assertEqual(self.client.get(self.root+f"/missions/{mid}").status_code,404)

    def test_inactive_secret_configuration_fails_closed(self):
        with patch.dict(os.environ,{"GARCAR_MISSION_TENANT_TOKENS_JSON":"{}"}):
            self.assertEqual(self.client.get("/v1/mission-control/readyz").status_code,503)
            self.assertEqual(self.create().status_code,503)

    def test_external_effects_rejected_at_api_boundary(self):
        mid=self.create().json()["mission_id"]
        ans=self.client.post(self.root+f"/missions/{mid}/steps",headers=self.op,json={
            "action_key":"side-effect-001","capability":"SEND_EMAIL","input_sha256":DIGEST})
        self.assertEqual(ans.status_code,403)

    def test_payload_extra_fields_forbidden(self):
        result=self.client.post(self.root+"/missions",headers=self.op,json={
            "idempotency_key":"extra-field-0001","objective":"This is valid enough in length",
            "evidence_sha256":DIGEST,"send_to":"example@example.net"})
        self.assertEqual(result.status_code,422)

if __name__=="__main__":unittest.main()
