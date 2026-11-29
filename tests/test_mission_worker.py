"""Test a genuine worker-driven mission end to end using only internal fixture data."""
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from enterprise.mission_control import MissionControl,MissionDenied
from enterprise.mission_worker import advisory,run_once

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.db=MissionControl(root/"state.sqlite")
        self.db.bootstrap()
        self.source=root/"source.json"
        self.source.write_text(json.dumps([{"evidence":"internal test fixture"}]))
        self.digest=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.mission=self.db.create_mission(tenant="garcar",idempotency_key="fake-mission-0001",
            objective="Evaluate internal evidence without contacting any users",evidence_sha256=self.digest)["mission_id"]
        self.step=self.db.propose(tenant="garcar",mission_id=self.mission,action_key="fixture-analysis-0001",
            capability="ANALYZE_EVIDENCE",input_sha256=self.digest)["step_id"]
        self.output=root/"private_result.json"

    def approve(self):
        self.db.decide(tenant="garcar",step_id=self.step,approve=True,
                       decision_note="Safe internal test verification")

    def test_actual_internal_advisory_execution_and_audit(self):
        self.approve()
        result=run_once(control=self.db,tenant="garcar",step_id=self.step,worker_id="worker-0001",
                        source=self.source,output=self.output)
        self.assertEqual(result["status"],"SUCCEEDED")
        self.assertEqual(result["external_actions"],0)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode),0o600)
        payload=json.loads(self.output.read_text())
        self.assertEqual(payload["record_count"],1)
        self.assertIsNone(payload["verified_buyer_count"])
        self.assertTrue(self.db.timeline(tenant="garcar",mission_id=self.mission)["verified"])
        self.assertEqual(self.db.worker_step(tenant="garcar",step_id=self.step)["status"],"SUCCEEDED")

    def test_unapproved_never_writes_result(self):
        with self.assertRaises(MissionDenied):
            run_once(control=self.db,tenant="garcar",step_id=self.step,worker_id="worker-0001",
                     source=self.source,output=self.output)
        self.assertFalse(self.output.exists())

    def test_tampered_input_rejected_before_lease(self):
        self.approve()
        self.source.write_text('[{"tampered":true}]')
        with self.assertRaises(MissionDenied):
            run_once(control=self.db,tenant="garcar",step_id=self.step,worker_id="worker-0001",
                     source=self.source,output=self.output)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.db.worker_step(tenant="garcar",step_id=self.step)["status"],"READY")

    def test_reject_unsafe_output_inside_repository(self):
        self.approve()
        repo=Path(self.tmp.name)/"repo"; (repo/".git").mkdir(parents=True)
        with self.assertRaises(MissionDenied):
            run_once(control=self.db,tenant="garcar",step_id=self.step,worker_id="worker-0001",
                     source=self.source,output=repo/"result.json")

    def test_scope_advisory_does_not_assert_payment(self):
        review=advisory("REVIEW_SCOPE",b'{"buyer":"Example Corp","authorized_contact":"Pat"}')
        self.assertEqual(review["state"],"INCOMPLETE")
        self.assertEqual(review["payment_status"],"not_independently_verified")
        self.assertFalse(review["buyer_signature_verified"])

    def test_unregistered_capability_never_executes(self):
        with self.assertRaises(MissionDenied):advisory("SEND_EMAIL",b'{}')

if __name__=="__main__":unittest.main()
