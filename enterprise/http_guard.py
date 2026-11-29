"""Transport-level guard for the private Garcar enterprise API.

No network dependencies, credentials, or external effects. Limits requests before
FastAPI parses them, rejects ambiguous identity/framing headers, and applies a
bounded *per-process* burst limiter. Multi-replica enforcement belongs at the
trusted ingress, not this local fallback.
"""
from __future__ import annotations

from collections import OrderedDict
import secrets
import threading
import time
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

HEADER_LIMIT = 16_384
MISSION_BODY_LIMIT = 65_536
FULFILLMENT_BODY_LIMIT = 32_768
SENSITIVE_HEADERS = frozenset({b"authorization", b"content-length", b"x-garcar-tenant", b"idempotency-key", b"host"})


class _WindowLimiter:
    """Constant-memory token bucket per peer/route; not a distributed WAF."""

    def __init__(self, *, maximum: int, seconds: int, slots: int = 4096) -> None:
        if maximum < 1 or seconds < 1 or slots < 1:
            raise ValueError("invalid_rate_window")
        self.maximum, self.seconds, self.slots = maximum, seconds, slots
        self._state: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, address: str, route: str) -> bool:
        now = time.monotonic()
        key = (address[:128], route)
        with self._lock:
            current = self._state.get(key)
            if current is None:
                if len(self._state) >= self.slots:
                    # Only evict fully refilled buckets, never still-active senders.
                    for existing_key, (_tokens, last) in list(self._state.items()):
                        if now - last >= self.seconds:
                            del self._state[existing_key]
                            break
                    else:
                        return False
                tokens = float(self.maximum)
            else:
                remaining, last = current
                tokens = min(float(self.maximum),
                             remaining + (now - last) * self.maximum / self.seconds)
            if key in self._state:
                self._state.move_to_end(key)
            if tokens < 1:
                self._state[key] = (tokens, now)
                return False
            self._state[key] = (tokens - 1, now)
            return True


class RequestGuard:
    """Bounded ASGI body/header validation and uniform no-cache headers."""

    def __init__(self, app: ASGIApp, *, maximum: int = 600, window_seconds: int = 60,
                 header_limit: int = HEADER_LIMIT) -> None:
        self.app = app
        self._limiter = _WindowLimiter(maximum=maximum, seconds=window_seconds)
        self.header_limit = header_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = secrets.token_hex(12)
        is_tls = scope.get("scheme") == "https"

        async def secure_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                additions = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'; base-uri 'none'"),
                    (b"cache-control", b"no-store"),
                ]
                if is_tls:
                    additions.append((b"strict-transport-security", b"max-age=31536000"))
                # Always override weaker downstream security headers. Correlation
                # IDs are server-generated and never reflect caller input.
                overrides = {k for k, _ in additions} | {b"x-request-id"}
                headers = [(k, v) for k, v in headers if k.lower() not in overrides]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                headers.extend(additions)
                message = {**message, "headers": headers}
            await send(message)

        async def reject(code: int, reason: str) -> None:
            body = ('{"error":"' + reason + '"}').encode("ascii")
            await secure_send({"type": "http.response.start", "status": code,
                               "headers": [(b"content-type", b"application/json"),
                                           (b"content-length", str(len(body)).encode())]})
            await secure_send({"type": "http.response.body", "body": body})

        raw_headers = scope.get("headers", [])
        if (len(raw_headers) > 128 or
            sum(len(k) + len(v) for k, v in raw_headers) > self.header_limit):
            await reject(431, "request_headers_too_large")
            return
        if any(b"\x00" in v or b"\r" in v or b"\n" in v for _, v in raw_headers):
            await reject(400, "invalid_request_headers")
            return
        by_name: dict[bytes, list[bytes]] = {}
        for k, v in raw_headers:
            by_name.setdefault(k.lower(), []).append(v)
        if any(len(by_name.get(name, [])) > 1 for name in SENSITIVE_HEADERS):
            await reject(400, "ambiguous_request_headers")
            return
        if b"content-length" in by_name and b"transfer-encoding" in by_name:
            await reject(400, "ambiguous_request_framing")
            return
        length = by_name.get(b"content-length", [b""])[0]
        if length and (len(length) > 12 or not length.isascii() or not length.isdigit()):
            await reject(400, "invalid_content_length")
            return
        path = scope.get("path", "")
        group = ("mission" if path.startswith("/v1/mission-control") else
                 "fulfillment" if path in ("/v1/fulfillment", "/api/fulfillment") else "other")
        address = scope.get("client")
        # Never trust X-Forwarded-For here; deploy a trusted proxy/WAF for real IP policy.
        peer = str(address[0]) if address else "unknown-peer"
        if not self._limiter.allow(peer, group):
            await reject(429, "request_rate_limited")
            return
        method = scope.get("method", "GET")
        if method not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, secure_send)
            return
        limit = FULFILLMENT_BODY_LIMIT if group == "fulfillment" else MISSION_BODY_LIMIT
        if length and int(length) > limit:
            await reject(413, "payload_too_large")
            return
        chunks: list[bytes] = []
        total = 0
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            if event["type"] != "http.request":
                await reject(400, "invalid_request_stream")
                return
            part = event.get("body", b"")
            total += len(part)
            if total > limit:
                await reject(413, "payload_too_large")
                return
            chunks.append(part)
            if not event.get("more_body", False):
                break
        if length and int(length) != total:
            await reject(400, "invalid_content_length")
            return
        payload = b"".join(chunks)
        first = True

        async def replay() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()

        await self.app(scope, replay, secure_send)
