"""Pure local control plane tests; no network, secrets or real customer records."""
from __future__ import annotations
from datetime import datetime,timedelta,timezone
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory

from enterprise.mission_control import MissionControl,MissionConflict,MissionDenied,MissionError

AT=datetime(2026,11,29,18,0,tzinfo=timezone.utc)
D1=hashlib.sha256(b"fake-fixture-input-only").hexdigest()
D2=hashlib.sha256(b"another fake fixture").hexdigest()

class MissionTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"private.sqlite3"
        self.control=MissionControl(self.path)
        self.control.bootstrap()
        self.mid=self.control.create_mission(tenant="garcar",idempotency_key="client-task-001",
                        objective="Review buyer-owned evidence without any outbound actions",
                        evidence_sha256=D1,now=AT)["mission_id"]

    def proposed(self, key="action-001", capability="CHECK_POLICY"):
        return self.control.propose(tenant="garcar",mission_id=self.mid,action_key=key,
                   capability=capability,input_sha256=D1,now=AT)["step_id"]

    def approve(self,sid):
        return self.control.decide(tenant="garcar",step_id=sid,approve=True,
                    decision_note="Owner authorizes internal advisory assessment",now=AT)

    def test_bootstrap_is_explicit_and_private(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)
        self.assertTrue(self.control.ready())
        with self.assertRaises(MissionConflict): self.control.bootstrap()
        with self.assertRaises(MissionDenied): MissionControl(Path(self.temp.name)/"missing.sqlite").snapshot(tenant="garcar",mission_id=self.mid)

    def test_idempotency_and_changed_payload_conflict(self):
        dup=self.control.create_mission(tenant="garcar",idempotency_key="client-task-001",
                 objective="Review buyer-owned evidence without any outbound actions",evidence_sha256=D1)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["mission_id"],self.mid)
        with self.assertRaises(MissionConflict): self.control.create_mission(tenant="garcar",idempotency_key="client-task-001",objective="Different objective now",evidence_sha256=D1)
        s=self.proposed()
        out=self.control.propose(tenant="garcar",mission_id=self.mid,action_key="action-001",capability="CHECK_POLICY",input_sha256=D1)
        self.assertTrue(out["duplicate"])
        self.assertEqual(s,out["step_id"])
        with self.assertRaises(MissionConflict): self.control.propose(tenant="garcar",mission_id=self.mid,action_key="action-001",capability="REVIEW_SCOPE",input_sha256=D1)

    def test_cross_tenant_never_reads_or_mutates(self):
        sid=self.proposed()
        for fn in (lambda:self.control.snapshot(tenant="another",mission_id=self.mid),
                   lambda:self.control.timeline(tenant="another",mission_id=self.mid),
                   lambda:self.control.decide(tenant="another",step_id=sid,approve=True,decision_note="I allow this task"),
                   lambda:self.control.lease(tenant="another",step_id=sid,worker_id="worker-0001")):
            with self.assertRaises(MissionDenied): fn()

    def test_no_send_charge_or_arbitrary_adapter(self):
        for capability in ("SEND_EMAIL","CHARGE_CUSTOMER","DEPLOY_PRODUCTION","TRADE","SHELL","OPENAI_AGENT"):
            with self.subTest(capability=capability),self.assertRaises(MissionDenied):
                self.control.propose(tenant="garcar",mission_id=self.mid,action_key="step-"+capability,
                                     capability=capability,input_sha256=D1)

    def test_full_approved_internal_lifecycle_and_hash_chain(self):
        sid=self.proposed()
        with self.assertRaises(MissionConflict): self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001")
        self.approve(sid)
        lease=self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",seconds=60,now=AT)
        self.assertEqual(lease["status"],"RUNNING")
        with self.assertRaises(MissionDenied):
            self.control.complete(tenant="garcar",step_id=sid,lease_token="not-the-valid-token-123456789",result_sha256=D2,success=True,now=AT)
        done=self.control.complete(tenant="garcar",step_id=sid,lease_token=lease["lease_token"],result_sha256=D2,success=True,now=AT+timedelta(seconds=5))
        self.assertEqual(done["status"],"SUCCEEDED")
        self.assertFalse(done["duplicate"])
        dup=self.control.complete(tenant="garcar",step_id=sid,lease_token=lease["lease_token"],result_sha256=D2,success=True,now=AT+timedelta(seconds=5))
        self.assertTrue(dup["duplicate"])
        with self.assertRaises(MissionConflict):
            self.control.complete(tenant="garcar",step_id=sid,lease_token=lease["lease_token"],result_sha256=D1,success=True)
        snap=self.control.snapshot(tenant="garcar",mission_id=self.mid)
        self.assertEqual(snap["steps"][0]["status"],"SUCCEEDED")
        self.assertNotIn("lease_token",str(snap))
        t=self.control.timeline(tenant="garcar",mission_id=self.mid)
        self.assertEqual(t["event_count"],5)
        self.assertTrue(t["verified"])
        self.assertTrue(all("secret" not in str(x).lower() for x in t["events"]))

    def test_reject_and_reapprove_fail_closed(self):
        sid=self.proposed()
        self.control.decide(tenant="garcar",step_id=sid,approve=False,decision_note="Evidence is incomplete",now=AT)
        with self.assertRaises(MissionConflict):self.approve(sid)
        with self.assertRaises(MissionConflict):self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001")

    def test_expired_lease_and_token_rotation(self):
        sid=self.proposed();self.approve(sid)
        first=self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",seconds=10,now=AT)
        with self.assertRaises(MissionDenied):
            self.control.complete(tenant="garcar",step_id=sid,lease_token=first["lease_token"],result_sha256=D1,success=True,now=AT+timedelta(seconds=10))
        nextone=self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0002",seconds=10,now=AT+timedelta(seconds=11))
        self.assertNotEqual(first["lease_token"],nextone["lease_token"])
        with self.assertRaises(MissionDenied):
            self.control.complete(tenant="garcar",step_id=sid,lease_token=first["lease_token"],result_sha256=D1,success=True,now=AT+timedelta(seconds=12))
        final=self.control.complete(tenant="garcar",step_id=sid,lease_token=nextone["lease_token"],result_sha256=D1,success=False,now=AT+timedelta(seconds=13))
        self.assertEqual(final["status"],"FAILED")

    def test_three_attempts_cause_review_not_infinite_retry(self):
        sid=self.proposed();self.approve(sid)
        for n in range(3):
            lease=self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",seconds=10,now=AT+timedelta(seconds=n*12))
            self.assertEqual(lease["status"],"RUNNING")
        end=self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",seconds=10,now=AT+timedelta(seconds=36))
        self.assertEqual(end["status"],"REVIEW_REQUIRED")
        with self.assertRaises(MissionConflict):self.control.lease(tenant="garcar",step_id=sid,worker_id="worker-0001",now=AT+timedelta(seconds=40))

    def test_sqlite_serialization_prevents_two_workers_claiming_same_step(self):
        sid=self.proposed();self.approve(sid)
        def claim(n):
            try: return self.control.lease(tenant="garcar",step_id=sid,worker_id=f"worker-00{n}",now=AT)
            except MissionConflict:return "blocked"
        with ThreadPoolExecutor(max_workers=5) as pool:
            states=list(pool.map(claim,range(5)))
        self.assertEqual(sum(isinstance(x,dict) for x in states),1)

    def test_detects_db_event_tampering(self):
        sid=self.proposed();self.approve(sid)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE mission_events SET kind='FAKE' WHERE mission_id=? AND seq=2",(self.mid,))
        self.assertFalse(self.control.timeline(tenant="garcar",mission_id=self.mid)["verified"])

    def test_permissions_broken_fail_closed(self):
        # Simulate unsafe permissions without making an actual file public.
        original_stat = Path.stat
        real = original_stat(self.path)
        unsafe = os.stat_result((real.st_mode | stat.S_IROTH, *real[1:]))

        def simulated_stat(path, *args, **kwargs):
            if path == self.path:
                return unsafe
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", simulated_stat):
            self.assertFalse(self.control.ready())
            with self.assertRaises(MissionDenied):
                self.control.snapshot(tenant="garcar", mission_id=self.mid)

    def test_invalid_clocks_digests_and_keys(self):
        with self.assertRaises(MissionError):self.control.create_mission(tenant="garcar",idempotency_key="bad",objective="Some valid objective",evidence_sha256=D1)
        with self.assertRaises(MissionError):self.control.create_mission(tenant="garcar",idempotency_key="valid-0001",objective="Some valid objective",evidence_sha256="fake")
        with self.assertRaises(MissionError):self.control.propose(tenant="garcar",mission_id=self.mid,action_key="valid-step",capability="CHECK_POLICY",input_sha256="bad")

if __name__=="__main__":unittest.main()
