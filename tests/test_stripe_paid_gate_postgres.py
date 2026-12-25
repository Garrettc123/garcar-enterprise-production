"""Exercise the payment CLI and actual HTTP receiver with an isolated PostgreSQL DB.

Only Stripe reads use fixtures. The fixed database name, loopback target and
explicit opt-in keep this suite independent of an operator's DATABASE_URL.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import secrets
import socket
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fulfillment import stripe_paid_gate as gate
from test_stripe_paid_gate import fixture


@unittest.skipUnless(os.getenv("GARCAR_PAID_GATE_PG_TEST") == "1", "requires isolated PostgreSQL")
class PaymentReceiverIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import uvicorn
        from enterprise import db
        from enterprise.api import app

        pg_port = int(os.environ["GARCAR_PAID_GATE_PG_PORT"])
        dsn = f"postgresql://garcar_ci:garcar_ci@127.0.0.1:{pg_port}/garcar_paid_gate_test"
        env = patch.dict(os.environ, {"DATABASE_URL": dsn, "FULFILLMENT_WEBHOOK_TOKEN": secrets.token_hex(32)})
        env.start()
        cls.addClassCleanup(env.stop)
        db.migrate()
        sock = socket.socket()
        cls.addClassCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        def stop_server():
            server.should_exit = True
            thread.join(5)

        cls.addClassCleanup(stop_server)
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not server.started or gate._json_http("GET", base + "/readyz", {}).get("status") != "ready":
            raise RuntimeError("isolated receiver failed readiness")
        receiver = patch.object(gate, "STAGING_RECEIVER", base + "/v1/fulfillment")
        receiver.start()
        cls.addClassCleanup(receiver.stop)

    def setUp(self):
        self.order = fixture()
        self.session, intent, _, _, charge = self.order
        self.reference = "pi_CI" + uuid4().hex
        self.session["payment_intent"] = intent["id"] = charge["payment_intent"] = self.reference

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(gate, "fetch_stripe", side_effect=self.order), redirect_stdout(out), redirect_stderr(err):
            status = gate.main(["--session", self.session["id"], *args])
        return status, json.loads((err if status else out).getvalue())

    def stored(self):
        from enterprise.db import connect
        with connect() as db:
            return db.execute(
                "SELECT processing_status, fulfill_hours, customer_email FROM fulfillment_receipts WHERE payment_reference=%s",
                (self.reference,),
            ).fetchall()

    def test_lost_ack_retry_and_advanced_state(self):
        from enterprise.db import connect
        status, summary = self.run_cli()
        self.assertEqual(status, 0)
        self.assertFalse(summary["write_performed"])
        self.assertEqual(self.stored(), [])

        real_http = gate._json_http

        def lose_ack(*args, **kwargs):
            receipt = real_http(*args, **kwargs)
            self.assertFalse(receipt["duplicate"])
            raise gate.GateError("response lost after commit")

        with patch.object(gate, "_json_http", side_effect=lose_ack):
            status, summary = self.run_cli("--post")
        self.assertEqual(status, 1)
        self.assertTrue(summary["verified_paid"])
        self.assertIsNone(summary["recorded_in_staging"])
        status, summary = self.run_cli("--post")
        self.assertEqual(status, 0)
        self.assertTrue(summary["duplicate"])
        self.assertEqual(self.stored(), [("RECEIVED_UNFULFILLED", None, "buyer@example.invalid")])

        with connect() as db:
            db.execute("UPDATE fulfillment_receipts SET processing_status='FULFILLED' WHERE payment_reference=%s",
                       (self.reference,))
        status, summary = self.run_cli("--post")
        self.assertEqual(status, 0)
        self.assertTrue(summary["duplicate"])
        self.assertEqual(summary["fulfillment_status"], "FULFILLED")
        self.assertFalse(summary["delivery_performed"])

    def test_conflicting_replay_preserves_original(self):
        status, summary = self.run_cli("--post")
        self.assertEqual(status, 0)
        self.assertFalse(summary["duplicate"])
        original = self.stored()
        self.session["customer_details"]["email"] = "changed@example.invalid"
        status, summary = self.run_cli("--post")
        self.assertEqual(status, 1)
        self.assertIsNone(summary["recorded_in_staging"])
        self.assertEqual(self.stored(), original)
        self.assertEqual(len(original), 1)

    def test_disputed_charge_never_reaches_receiver(self):
        self.order[-1]["disputed"] = True
        status, summary = self.run_cli("--post")
        self.assertEqual(status, 1)
        self.assertFalse(summary["verified_paid"])
        self.assertFalse(summary["recorded_in_staging"])
        self.assertEqual(self.stored(), [])
