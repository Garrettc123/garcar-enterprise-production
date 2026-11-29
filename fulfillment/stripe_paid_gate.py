"""Operator-gated Stripe-to-Garcar fulfillment handoff for the $497 review.

This module never charges a customer, uploads a lead list, or sends an email.
By default it only READS Stripe and prints a redacted readiness summary.
Only --post makes one authenticated request to the existing *staging* receiver.
Never use an untrusted checkout-session ID as payment proof without this read.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener, HTTPRedirectHandler

STRIPE_API = "https://api.stripe.com/v1"
REVIEW_LINK = "plink_1UEcv4FKGbk21LK57hRic0dR"
REVIEW_PRICE = "price_1UEcuyFKGbk21LK5mqhbKQWZ"
REVIEW_AMOUNT = 49700
REVIEW_SKU = "MLS-497"
STAGING_RECEIVER = "https://garcar-sales-fulfillment-api-staging.up.railway.app/v1/fulfillment"
SESSION_RE = re.compile(r"^cs_live_[A-Za-z0-9]{8,180}$")
PAYMENT_INTENT_RE = re.compile(r"^pi_[A-Za-z0-9]{6,180}$")
CHARGE_RE = re.compile(r"^ch_[A-Za-z0-9]{6,180}$")
MAX_RESPONSE_BYTES = 256_000


class GateError(Exception):
    """A failure to prove a payment or safely persist its handoff."""


class ReceiptUnconfirmed(GateError):
    """A handoff was attempted, but its durable outcome is unknown."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GateError("redirect blocked")


def _json_http(method: str, url: str, headers: dict, body: bytes | None = None) -> dict:
    request = Request(url, data=body, method=method, headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=10) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise GateError("response exceeds maximum size")
            if response.status not in (200, 202):
                raise GateError("upstream did not confirm request")
            data = json.loads(raw)
    except (HTTPError, URLError, HTTPException, OSError, ValueError) as exc:
        # Do not log response bodies, URLs containing buyer information, or secrets.
        raise GateError("upstream request failed") from exc
    if not isinstance(data, dict):
        raise GateError("unexpected upstream JSON")
    return data


def fetch_stripe(path: str, secret_key: str) -> dict:
    if not secret_key.startswith(("rk_live_", "sk_live_")) or len(secret_key) < 20:
        raise GateError("a live Stripe secret key must be provided securely")
    auth = base64.b64encode((secret_key + ":").encode("utf-8")).decode("ascii")
    return _json_http("GET", STRIPE_API + path, {"Authorization": "Basic " + auth})


def verify_order(session: dict, intent: dict, line_items: dict, refunds: dict, charge: dict) -> dict:
    """Reject anything except a complete, paid, unreversed one-item review order."""
    if session.get("livemode") is not True or session.get("mode") != "payment":
        raise GateError("not a live one-time checkout")
    if session.get("status") != "complete" or session.get("payment_status") != "paid":
        raise GateError("checkout not paid and complete")
    if session.get("payment_link") != REVIEW_LINK:
        raise GateError("checkout is not the approved $497 review")
    if session.get("amount_total") != REVIEW_AMOUNT or session.get("currency") != "usd":
        raise GateError("unexpected checkout total or currency")
    payment_intent = session.get("payment_intent")
    if not isinstance(payment_intent, str) or not PAYMENT_INTENT_RE.fullmatch(payment_intent):
        raise GateError("invalid payment reference")
    if intent.get("id") != payment_intent or intent.get("livemode") is not True:
        raise GateError("wrong payment intent or mode")
    if intent.get("status") != "succeeded" or intent.get("amount_received") != REVIEW_AMOUNT:
        raise GateError("payment intent has not received the agreed amount")
    if intent.get("currency") != "usd":
        raise GateError("payment intent currency mismatch")
    charge_id = intent.get("latest_charge")
    if (not isinstance(charge_id, str) or not CHARGE_RE.fullmatch(charge_id)
            or charge.get("id") != charge_id or charge.get("payment_intent") != payment_intent
            or charge.get("object") != "charge" or charge.get("livemode") is not True):
        raise GateError("charge provenance could not be verified")
    if (charge.get("status") != "succeeded" or charge.get("paid") is not True
            or charge.get("captured") is not True or charge.get("amount_captured") != REVIEW_AMOUNT
            or charge.get("amount") != REVIEW_AMOUNT or charge.get("currency") != "usd"):
        raise GateError("charge not captured in full for the approved review")
    if (charge.get("disputed") is not False or charge.get("refunded") is not False
            or type(charge.get("amount_refunded")) is not int or charge["amount_refunded"] != 0):
        raise GateError("charge reversal status requires manual reconciliation")
    lines = line_items.get("data")
    if (line_items.get("has_more") is not False or not isinstance(lines, list)
            or len(lines) != 1 or not isinstance(lines[0], dict)):
        raise GateError("line item count cannot be verified")
    item = lines[0]
    price = item.get("price") if isinstance(item.get("price"), dict) else {}
    if (price.get("id") != REVIEW_PRICE or type(item.get("quantity")) is not int or item["quantity"] != 1
            or item.get("amount_total") != REVIEW_AMOUNT):
        raise GateError("checkout line item differs from approved product")
    refund_items = refunds.get("data")
    if refunds.get("has_more") is not False or not isinstance(refund_items, list):
        raise GateError("refund history cannot be confirmed")
    if refund_items:
        raise GateError("payment has refund activity; manual reconciliation required")
    created = session.get("created")
    if type(created) is not int or created <= 0:
        raise GateError("invalid creation timestamp")
    try:
        created_at = datetime.fromtimestamp(created, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError) as exc:
        raise GateError("invalid creation timestamp") from exc
    details = session.get("customer_details")
    details = details if isinstance(details, dict) else {}
    email = details.get("email") or session.get("customer_email")
    if (not isinstance(email, str) or "@" not in email or len(email) > 254
            or any(ch in email for ch in "\r\n\x00")):
        raise GateError("buyer receipt email unavailable")
    return {
        "event": "garcar.payment.received",
        "payment_reference": payment_intent,
        "idempotency_key": payment_intent,
        "amount_minor": REVIEW_AMOUNT,
        "currency": "usd",
        "sku": REVIEW_SKU,
        "offer_name": "Lead Follow-Up Review",
        "customer_email": email,
        "created_at": created_at,
        "fulfill_hours": None,  # Starts only after authorized usable data arrives.
    }


def retrieve_and_verify(session_id: str, secret_key: str) -> dict:
    if not SESSION_RE.fullmatch(session_id):
        raise GateError("expected a real live Checkout Session ID")
    session = fetch_stripe("/checkout/sessions/" + quote(session_id, safe=""), secret_key)
    if session.get("id") != session_id:
        raise GateError("checkout session identity mismatch")
    intent_id = session.get("payment_intent")
    if not isinstance(intent_id, str) or not PAYMENT_INTENT_RE.fullmatch(intent_id):
        raise GateError("session missing payment intent")
    intent = fetch_stripe("/payment_intents/" + quote(intent_id, safe=""), secret_key)
    charge_id = intent.get("latest_charge")
    if not isinstance(charge_id, str) or not CHARGE_RE.fullmatch(charge_id):
        raise GateError("payment intent missing charge reference")
    items = fetch_stripe("/checkout/sessions/" + quote(session_id, safe="") + "/line_items?limit=10", secret_key)
    refunds = fetch_stripe("/refunds?payment_intent=" + quote(intent_id, safe="") + "&limit=100", secret_key)
    charge = fetch_stripe("/charges/" + quote(charge_id, safe=""), secret_key)
    return verify_order(session, intent, items, refunds, charge)


def post_to_staging(payload: dict, receiver_token: str) -> dict:
    if len(receiver_token) < 32:
        raise GateError("staging receiver token must be configured")
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    try:
        result = _json_http("POST", STAGING_RECEIVER, {
            "Authorization": "Bearer " + receiver_token,
            "Content-Type": "application/json",
            "Idempotency-Key": payload["payment_reference"],
        }, body=body)
    except GateError as exc:
        raise ReceiptUnconfirmed("staging receipt unconfirmed; reconcile using the same session") from exc
    duplicate = result.get("duplicate")
    states = ("RECEIVED_UNFULFILLED", "REVIEW_REQUIRED", "FULFILLED") if duplicate is True else ("RECEIVED_UNFULFILLED",)
    if (result.get("accepted") is not True or result.get("payment_reference") != payload["payment_reference"]
            or result.get("processing_status") not in states or type(duplicate) is not bool):
        raise ReceiptUnconfirmed("receiver did not confirm the exact handoff; reconcile using the same session")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify one live $497 Checkout payment, optionally register in staging")
    parser.add_argument("--session", required=True, help="Stripe Checkout Session ID (cs_live_...)")
    parser.add_argument("--post", action="store_true", help="Explicitly write a confirmed receipt to staging")
    args = parser.parse_args(argv)
    verified = False
    try:
        payload = retrieve_and_verify(args.session, os.getenv("STRIPE_SECRET_KEY", ""))
        verified = True
        if not args.post:
            print(json.dumps({"verified_paid": True, "approved_sku": REVIEW_SKU,
                              "write_performed": False, "delivery_performed": False,
                              "next": "Run --post to record the verified receipt in staging"}))
            return 0
        receipt = post_to_staging(payload, os.getenv("FULFILLMENT_WEBHOOK_TOKEN", ""))
        print(json.dumps({"verified_paid": True, "recorded_in_staging": True,
                          "duplicate": receipt["duplicate"],
                          "fulfillment_status": receipt["processing_status"],
                          "delivery_performed": False}))
        return 0
    except GateError as exc:
        print(json.dumps({"verified_paid": verified,
                          "recorded_in_staging": None if isinstance(exc, ReceiptUnconfirmed) else False,
                          "delivery_performed": False,
                          "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
