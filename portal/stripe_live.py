"""Read-only live Stripe validation. No charge creation, refunds or transfers."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import json
import os
import re
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

PRICE_CENTS = 49700
CURRENCY = "usd"
SKU = "MLS-497"
# Confirmed active livemode link in Garcar Stripe as of 2026-11-30.
PAYMENT_LINK_ID = "plink_1UEcv4FKGbk21LK57hRic0dR"
PAYMENT_LINK_URL = "https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h"
STRIPE_HOST = "https://api.stripe.com"

class PaymentNotVerified(Exception):
    pass

class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise PaymentNotVerified("stripe_redirect_rejected")


def key_from_env():
    key = os.environ.get("GARCAR_STRIPE_READ_KEY", "")
    if (not key.startswith("rk_live_") or not 20 <= len(key) <= 512
            or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key)):
        raise PaymentNotVerified("live_read_key_unconfigured")
    return key


def stripe_get(path, params=None, fetch=None):
    """Read only, fixed Stripe host and controlled resource path."""
    if not re.fullmatch(r"/v1/(?:checkout/sessions/cs_live_[A-Za-z0-9]+|payment_intents/pi_[A-Za-z0-9]+|charges/ch_[A-Za-z0-9]+|charges)", path):
        raise PaymentNotVerified("invalid_stripe_resource")
    if fetch is not None:
        return fetch(path, params)
    key = key_from_env()
    url = STRIPE_HOST + path + ("?" + urlencode(params) if params else "")
    request = Request(url, headers={"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "GarcarCashflow/1"},method="GET")
    try:
        with build_opener(NoRedirects()).open(request, timeout=12) as response:
            raw = response.read(262145)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        # Deliberately do not emit provider body / key or request details.
        raise PaymentNotVerified("stripe_read_unavailable") from None
    if len(raw)>262144:
        raise PaymentNotVerified("stripe_response_too_large")
    try:
        obj=json.loads(raw)
    except (ValueError,UnicodeDecodeError):
        raise PaymentNotVerified("stripe_response_invalid") from None
    if not isinstance(obj,dict) or obj.get("error"):
        raise PaymentNotVerified("stripe_response_invalid")
    return obj


def valid_id(value, prefix):
    return isinstance(value,str) and re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9]{8,120}",value) is not None


def charge_amounts(charge):
    """Accept only explicit integer minor units and consistent capture/refund bounds."""
    amount = charge.get("amount")
    captured = charge.get("amount_captured")
    refunded = charge.get("amount_refunded")
    if any(type(value) is not int for value in (amount, captured, refunded)):
        raise PaymentNotVerified("invalid_charge_amount")
    if not 0 <= refunded <= captured <= amount:
        raise PaymentNotVerified("invalid_charge_amount_bounds")
    return amount, captured, refunded


def verify_paid_session(session_id, buyer_email, fetch=None):
    if not valid_id(session_id,"cs_live_"):
        raise PaymentNotVerified("invalid_live_checkout_session")
    session=stripe_get("/v1/checkout/sessions/"+session_id,fetch=fetch)
    buyer_email=buyer_email.strip().casefold()
    checkout_email=((session.get("customer_details") or {}).get("email") or session.get("customer_email") or "").strip().casefold()
    if not all((session.get("id")==session_id,
                session.get("livemode") is True,
                session.get("status")=="complete",
                session.get("payment_status")=="paid",
                session.get("mode")=="payment",
                type(session.get("amount_total")) is int and session["amount_total"]==PRICE_CENTS,
                session.get("currency")==CURRENCY,
                session.get("payment_link")==PAYMENT_LINK_ID,
                checkout_email == buyer_email and bool(buyer_email))):
        raise PaymentNotVerified("checkout_not_verified_for_order")
    pi=session.get("payment_intent")
    if not valid_id(pi,"pi_"):
        raise PaymentNotVerified("missing_payment_intent")
    intent=stripe_get("/v1/payment_intents/"+pi,fetch=fetch)
    if not all((intent.get("id")==pi,intent.get("livemode") is True,
                intent.get("status")=="succeeded",
                type(intent.get("amount_received")) is int and intent["amount_received"]==PRICE_CENTS,
                intent.get("currency")==CURRENCY)):
        raise PaymentNotVerified("payment_intent_not_succeeded")
    charge_id=intent.get("latest_charge")
    if not valid_id(charge_id,"ch_"):
        raise PaymentNotVerified("missing_captured_charge")
    charge=stripe_get("/v1/charges/"+charge_id,fetch=fetch)
    amount, captured, refunded = charge_amounts(charge)
    if not all((charge.get("id")==charge_id,charge.get("payment_intent")==pi,
                charge.get("livemode") is True,charge.get("paid") is True,
                charge.get("captured") is True,charge.get("status")=="succeeded",
                amount==PRICE_CENTS, captured==PRICE_CENTS, charge.get("currency")==CURRENCY,
                refunded==0,charge.get("refunded") is False,
                charge.get("disputed") is False)):
        raise PaymentNotVerified("charge_not_captured_or_reversed")
    return {"session_id":session_id,"intent_id":pi,"charge_id":charge_id,"amount_cents":PRICE_CENTS,"livemode":True}


def verify_stripe_signature(payload, signature_header, signing_secret, now_unix=None):
    if not signing_secret or not signing_secret.startswith("whsec_"):
        raise PaymentNotVerified("webhook_secret_unconfigured")
    if not signature_header or len(signature_header)>2048:
        raise PaymentNotVerified("signature_missing")
    parts={}
    for segment in signature_header.split(","):
        k,sep,v=segment.strip().partition("=")
        if sep:
            parts.setdefault(k,[]).append(v)
    try:
        timestamp=int(parts["t"][0])
    except (KeyError,ValueError,IndexError):
        raise PaymentNotVerified("signature_timestamp_invalid") from None
    from time import time
    now_value=int(time() if now_unix is None else now_unix)
    if abs(now_value-timestamp)>300:
        raise PaymentNotVerified("signature_expired")
    message=str(timestamp).encode()+b"."+payload
    digest=hmac.new(signing_secret.encode(),message,hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(digest,v) for v in parts.get("v1",[])):
        raise PaymentNotVerified("signature_invalid")
    return True


def live_charge_truth(days=30, fetch=None):
    if not isinstance(days,int) or not 1<=days<=365:
        raise ValueError("days_must_be_1_to_365")
    start=int((datetime.now(timezone.utc)-timedelta(days=days)).timestamp())
    cursor=None
    collected=0; successful=0; failed=0; refunded=0; count=0
    for page in range(100):
        params={"limit":100,"created[gte]":start}
        if cursor: params["starting_after"]=cursor
        body=stripe_get("/v1/charges",params=params,fetch=fetch)
        data=body.get("data")
        if not isinstance(data,list):raise PaymentNotVerified("invalid_charge_page")
        for row in data:
            if not isinstance(row,dict):raise PaymentNotVerified("invalid_charge")
            if row.get("livemode") is not True:continue
            if row.get("currency") != "usd":continue
            count+=1
            if row.get("paid") is True and row.get("captured") is True and row.get("status")=="succeeded":
                _, captured, refund = charge_amounts(row)
                if captured == 0:
                    raise PaymentNotVerified("invalid_successful_capture")
                successful+=1
                collected+=captured
                refunded+=refund
            else: failed+=1
        if not body.get("has_more"):
            return {"source":"Stripe live charges","period_days":days,"currency":"usd","gross_captured_cents":collected,"refunds_cents":refunded,"captured_less_refunds_cents":collected-refunded,"successful_charges":successful,"failed_or_uncaptured_charges":failed,"scanned_usd_charges":count,"limitations":"Not payouts, profit, recognized revenue, subscription MRR, disputed funds, or fee-adjusted cash. Other currencies omitted."}
        if not data or not valid_id(data[-1].get("id"),"ch_"):
            raise PaymentNotVerified("stripe_pagination_invalid")
        cursor=data[-1]["id"]
    raise PaymentNotVerified("stripe_pagination_incomplete")
