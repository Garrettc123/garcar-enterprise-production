"""Standard Webhooks verification for Parallel Task and Monitor callbacks.

Spec: https://docs.parallel.ai/resources/webhook-setup — HMAC-SHA256 over
"<webhook-id>.<webhook-timestamp>.<raw body>", key = base64-decoded secret with
the ``whsec_`` prefix removed, signature header "v1,<base64>" (space-delimited).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import threading
import time
from collections import OrderedDict
from typing import Mapping

DEFAULT_TOLERANCE_S = 300


class WebhookVerificationError(ValueError):
    pass


def _signing_key(secret: str) -> bytes:
    trimmed = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        return base64.b64decode(trimmed, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WebhookVerificationError("PARALLEL_WEBHOOK_SECRET is not valid base64 after the whsec_ prefix") from exc


def sign(secret: str, webhook_id: str, timestamp: str, body: bytes) -> str:
    payload = webhook_id.encode() + b"." + timestamp.encode() + b"." + body
    digest = hmac.new(_signing_key(secret), payload, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def verify(
    secret: str | None,
    headers: Mapping[str, str],
    body: bytes,
    *,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
    now: float | None = None,
) -> str:
    """Return the webhook-id when the signature is valid; raise otherwise."""
    if not secret:
        raise WebhookVerificationError("PARALLEL_WEBHOOK_SECRET is not set; refusing unsigned webhooks")
    lower = {k.lower(): v for k, v in headers.items()}
    webhook_id = lower.get("webhook-id")
    timestamp = lower.get("webhook-timestamp")
    header = lower.get("webhook-signature")
    if not (webhook_id and timestamp and header):
        raise WebhookVerificationError("missing webhook-id, webhook-timestamp or webhook-signature header")
    try:
        ts = int(timestamp)
    except ValueError as exc:
        raise WebhookVerificationError("webhook-timestamp is not an integer") from exc
    if abs((now if now is not None else time.time()) - ts) > tolerance_s:
        raise WebhookVerificationError("webhook-timestamp outside tolerance; possible replay")
    expected = sign(secret, webhook_id, timestamp, body)
    for part in header.split():
        version, _, sig = part.partition(",")
        if version == "v1" and sig and hmac.compare_digest(sig, expected):
            return webhook_id
    raise WebhookVerificationError("signature mismatch")


class SeenIds:
    """Bounded memory of processed webhook-ids; Parallel may deliver duplicates."""

    def __init__(self, max_items: int = 5000):
        self._max = max_items
        self._ids: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def first_time(self, webhook_id: str) -> bool:
        with self._lock:
            if webhook_id in self._ids:
                return False
            self._ids[webhook_id] = None
            if len(self._ids) > self._max:
                self._ids.popitem(last=False)
            return True
