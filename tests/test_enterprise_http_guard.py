"""Ingress and privacy regressions without external network, money or real buyer data."""
from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from enterprise.api import app
from enterprise.http_guard import RequestGuard, _WindowLimiter

TOKEN = "test-fulfillment-token-with-at-least-32-bytes-long"


def fixture() -> dict:
    return {"event": "garcar.payment.received", "payment_reference": "pi_test_internal_only",
            "amount_minor": 49700, "currency": "usd", "sku": "MLS-497",
            "offer_name": "Offline review", "customer_email": "fixture@example.invalid",
            "created_at": "2026-11-29T00:00:00Z", "fulfill_hours": 48}


class EnterpriseGuardHTTPTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.headers = {"Authorization": "Bearer " + TOKEN,
                        "Idempotency-Key": "pi_test_internal_only"}

    def test_real_handoff_payload_replayed_without_alteration(self):
        with patch.dict(os.environ, {"FULFILLMENT_WEBHOOK_TOKEN": TOKEN}):
            with patch("enterprise.api.record_receipt", return_value=True) as db:
                r = self.client.post("/v1/fulfillment", json=fixture(), headers=self.headers)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(db.call_count, 1)
        self.assertEqual(db.call_args.args[0]["customer_email"], "fixture@example.invalid")
        self.assertEqual(r.json()["processing_status"], "RECEIVED_UNFULFILLED")
        self.assertEqual(r.json()["revenue_verification"], "upstream_stripe_reconciliation_required")

    def test_default_route_security_headers_and_server_generated_request_id(self):
        r = self.client.get("/health", headers={"X-Request-ID": "external-guess"})
        self.assertEqual(r.status_code, 200)
        for name in ("cache-control", "x-content-type-options", "x-frame-options",
                     "content-security-policy", "referrer-policy", "permissions-policy"):
            self.assertIn(name, r.headers)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(r.headers["x-frame-options"], "DENY")
        self.assertRegex(r.headers["x-request-id"], r"^[a-f0-9]{24}$")
        self.assertNotEqual(r.headers["x-request-id"], "external-guess")
        self.assertNotIn("strict-transport-security", r.headers)
        tls = TestClient(app, base_url="https://testserver").get("/health")
        self.assertIn("strict-transport-security", tls.headers)

    def test_reject_large_handoff_before_persistence_even_without_trust(self):
        with patch.dict(os.environ, {"FULFILLMENT_WEBHOOK_TOKEN": TOKEN}):
            with patch("enterprise.api.record_receipt", side_effect=AssertionError("must not write")):
                r = self.client.post("/v1/fulfillment", content=b"x" * 32769,
                                     headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)
        self.assertEqual(r.json()["error"], "payload_too_large")
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_large_mission_payload_rejected_before_authorization(self):
        r = self.client.post("/v1/mission-control/tenants/garcar/missions",
                             content=b"x" * 65537,
                             headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_duplicate_authorization_is_denied_without_persistence(self):
        hdr = [("Authorization", "Bearer " + TOKEN),
               ("Authorization", "Bearer other"),
               ("Content-Type", "application/json"),
               ("Idempotency-Key", "pi_test_internal_only")]
        with patch.dict(os.environ, {"FULFILLMENT_WEBHOOK_TOKEN": TOKEN}):
            with patch("enterprise.api.record_receipt", side_effect=AssertionError("must not write")):
                response = self.client.post("/v1/fulfillment", json=fixture(), headers=hdr)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "ambiguous_request_headers")

    def test_invalid_mission_body_cannot_echo_private_input(self):
        secret = "SECRET-INPUT-MUST-NOT-APPEAR-89999"
        response = self.client.post("/v1/mission-control/tenants/garcar/missions",
                                    json={"objective": secret, "idempotency_key": "bad"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"error": "invalid_request"})
        self.assertNotIn(secret, response.text)

    def test_oversized_headers_denied_without_secret_echo(self):
        secret = "d" * 16500
        response = self.client.get("/health", headers={"Authorization": "Bearer " + secret})
        self.assertEqual(response.status_code, 431)
        self.assertNotIn(secret, response.text)

    def test_unsupported_media_type_still_fails_closed(self):
        with patch.dict(os.environ, {"FULFILLMENT_WEBHOOK_TOKEN": TOKEN}):
            r = self.client.post("/v1/fulfillment", content=b"{}", headers={**self.headers,
                                "Content-Type": "text/plain"})
        self.assertEqual(r.status_code, 415)

    def test_unauthorized_client_does_not_access_database(self):
        with patch.dict(os.environ, {"FULFILLMENT_WEBHOOK_TOKEN": TOKEN}):
            with patch("enterprise.api.record_receipt", side_effect=AssertionError("must not write")):
                r = self.client.post("/v1/fulfillment", json=fixture())
        self.assertEqual(r.status_code, 401)


class GuardTransportTests(unittest.TestCase):
    def test_local_window_limit_cannot_reset_by_rotating_proxy_header(self):
        inner = FastAPI()

        @inner.get("/ping")
        def ping():
            return {"ok": True}

        guarded = RequestGuard(inner, maximum=2, window_seconds=60)
        client = TestClient(guarded)
        self.assertEqual(client.get("/ping", headers={"X-Forwarded-For": "1.1.1.1"}).status_code, 200)
        self.assertEqual(client.get("/ping", headers={"X-Forwarded-For": "2.2.2.2"}).status_code, 200)
        blocked = client.get("/ping", headers={"X-Forwarded-For": "3.3.3.3"})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["error"], "request_rate_limited")

    def test_window_capacity_fails_closed(self):
        limiter = _WindowLimiter(maximum=10, seconds=60, slots=1)
        self.assertTrue(limiter.allow("first", "mission"))
        self.assertFalse(limiter.allow("second", "mission"))

    def test_ambiguous_framing_rejected_at_asgi_boundary(self):
        async def dummy(scope, receive, send):
            raise AssertionError("unsafe request must not reach app")

        guard = RequestGuard(dummy)
        sent = []
        async def send(msg):
            sent.append(msg)
        async def recv():
            return {"type": "http.request", "body": b"{}", "more_body": False}
        scope = {"type": "http", "method": "POST", "path": "/v1/fulfillment",
                 "scheme": "http", "client": ("127.0.0.1", 1000),
                 "headers": [(b"content-length", b"2"), (b"transfer-encoding", b"chunked")]}
        asyncio.run(guard(scope, recv, send))
        self.assertEqual(sent[0]["status"], 400)

    def test_invalid_content_length_rejected_without_int_crash(self):
        async def dummy(scope, receive, send):
            raise AssertionError("unsafe request must not reach app")
        guard = RequestGuard(dummy)
        sent = []
        async def recv():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(msg):
            sent.append(msg)
        scope = {"type": "http", "method": "POST", "path": "/v1/fulfillment",
                 "scheme": "http", "client": ("127.0.0.1", 1000),
                 "headers": [(b"content-length", b"not-a-number")]}
        asyncio.run(guard(scope, recv, send))
        self.assertEqual(sent[0]["status"], 400)

    def test_no_content_length_streaming_has_hard_byte_limit(self):
        async def dummy(scope, receive, send):
            raise AssertionError("oversized unframed body must not reach application")
        guard = RequestGuard(dummy)
        sent = []
        queue = [
            {"type": "http.request", "body": b"A" * 20_000, "more_body": True},
            {"type": "http.request", "body": b"B" * 20_000, "more_body": False},
        ]
        async def recv():
            return queue.pop(0)
        async def send(msg):
            sent.append(msg)
        scope = {"type": "http", "method": "POST", "path": "/api/fulfillment",
                 "scheme": "http", "client": ("127.0.0.1", 1000), "headers": []}
        asyncio.run(guard(scope, recv, send))
        self.assertEqual(sent[0]["status"], 413)
        self.assertEqual(queue, [])

    def test_sensitive_header_newline_is_rejected(self):
        async def dummy(scope, receive, send):
            raise AssertionError("invalid header must not reach application")
        guard = RequestGuard(dummy)
        sent = []
        async def recv():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(msg):
            sent.append(msg)
        scope = {"type": "http", "method": "GET", "path": "/health",
                 "scheme": "http", "client": ("127.0.0.1", 1000),
                 "headers": [(b"authorization", b"Bearer unsafe\r\nOther: injected")]}
        asyncio.run(guard(scope, recv, send))
        self.assertEqual(sent[0]["status"], 400)


class ContainerContractTests(unittest.TestCase):
    def test_runtime_image_excludes_test_source_and_development_venv(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "Dockerfile.enterprise").read_text()
        self.assertIn("FROM python:3.12-slim-bookworm AS builder", source)
        runtime = source.split("\nFROM python:3.12-slim-bookworm\n", 1)[-1]
        self.assertIn("USER app", runtime)
        self.assertIn("COPY --from=builder /opt/runtime /opt/runtime", runtime)
        self.assertNotIn("COPY tests/", runtime)
        self.assertNotIn("/opt/testenv", runtime)
        self.assertIn('CMD ["python", "-m", "enterprise.mission_entrypoint"]', runtime)
        from enterprise.mission_entrypoint import command
        self.assertIn("--no-proxy-headers", command({}))
        self.assertIn("--no-access-log", command({}))

    def test_advisory_modules_and_gar530_guard_included(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "Dockerfile.enterprise").read_text()
        self.assertIn("COPY agents/sales_fleet ./agents/sales_fleet", source)
        self.assertIn("COPY backend/approval_gate ./approval_gate", source)
        self.assertIn("COPY --from=builder /build/approval_gate /app/approval_gate", source)



if __name__ == "__main__":
    unittest.main()
