"""Offline-JWKS JWT access-token verification for Mission Control operators.

No discovery URL, network access, token exchange, credential minting, or
identity-provider provisioning. Only RFC-9068-style RS256 access tokens from a
single preconfigured issuer are accepted. Operator access also requires a
separate exact (tenant, IdP subject) allowlist controlled by the deployer.

This is a foundation for enterprise IdP integration, not SSO certification.
"""
from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import urlsplit
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import InvalidTokenError
from jwt.algorithms import RSAAlgorithm


_KID = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_MAX_JWKS_BYTES = 64_000
_MAX_TOKEN_BYTES = 8192
_MAX_TTL_SECONDS = 900
_SCOPE = "mission-control:operator"


class InvalidIdentityConfiguration(ValueError):
    """Cannot trust the configured issuer, keys or subject grants."""


def _pairs_no_duplicates(items: list[tuple[str, Any]]) -> dict:
    obj: dict = {}
    for key, value in items:
        if key in obj:
            raise InvalidIdentityConfiguration("duplicate_identity_configuration_key")
        obj[key] = value
    return obj


def _json_config(raw: str) -> Any:
    if not raw or len(raw.encode("utf-8")) > _MAX_JWKS_BYTES:
        raise InvalidIdentityConfiguration("identity_configuration_missing_or_oversized")
    try:
        return json.loads(raw, object_pairs_hook=_pairs_no_duplicates)
    except (ValueError, TypeError) as exc:
        raise InvalidIdentityConfiguration("invalid_identity_configuration_json") from exc


def _expected_issuer(raw: str) -> bool:
    try:
        url = urlsplit(raw)
        return (url.scheme == "https" and bool(url.hostname) and
                not url.username and not url.password and not url.query and
                not url.fragment and not any(c.isspace() for c in raw))
    except ValueError:
        return False


@dataclass(frozen=True)
class OIDCConfig:
    issuer: str
    audience: str
    keys: dict[str, Any]
    operators: dict[str, frozenset[str]]


def load_oidc_config(tenants: set[str]) -> OIDCConfig:
    """Read only preconfigured trusted keys. No dynamic untrusted JWKS URL."""
    issuer = os.environ.get("GARCAR_MISSION_OIDC_ISSUER", "")
    audience = os.environ.get("GARCAR_MISSION_OIDC_AUDIENCE", "")
    if not _expected_issuer(issuer) or not (2 <= len(audience) <= 256) or audience.strip() != audience:
        raise InvalidIdentityConfiguration("invalid_issuer_or_audience")

    jwks = _json_config(os.environ.get("GARCAR_MISSION_OIDC_JWKS_JSON", ""))
    if not isinstance(jwks, dict) or set(jwks) != {"keys"} or not isinstance(jwks["keys"], list):
        raise InvalidIdentityConfiguration("jwks_shape_invalid")
    entries = jwks["keys"]
    if not 1 <= len(entries) <= 16:
        raise InvalidIdentityConfiguration("jwks_key_count_invalid")
    keys: dict[str, Any] = {}
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get("kty") != "RSA" or
            entry.get("alg") != "RS256" or entry.get("use") != "sig" or
            entry.get("key_ops", ["verify"]) != ["verify"] or
            any(k in entry for k in ("d", "p", "q", "dp", "dq", "qi", "oth", "k", "x5u"))):
            raise InvalidIdentityConfiguration("untrusted_public_key_properties")
        kid = entry.get("kid")
        if not isinstance(kid, str) or not _KID.fullmatch(kid) or kid in keys:
            raise InvalidIdentityConfiguration("invalid_or_duplicate_key_id")
        try:
            key = RSAAlgorithm.from_jwk(json.dumps(entry))
            if not hasattr(key, "key_size") or key.key_size < 2048:
                raise InvalidIdentityConfiguration("weak_public_key")
        except (ValueError, TypeError, KeyError, jwt.PyJWTError) as exc:
            raise InvalidIdentityConfiguration("invalid_rsa_public_key") from exc
        keys[kid] = key

    raw_allowed = _json_config(os.environ.get("GARCAR_MISSION_OIDC_OPERATORS_JSON", ""))
    if not isinstance(raw_allowed, dict) or set(raw_allowed) != tenants:
        raise InvalidIdentityConfiguration("subject_allowlist_missing_tenant")
    allowed: dict[str, frozenset[str]] = {}
    for tenant in tenants:
        subjects = raw_allowed[tenant]
        if (not isinstance(subjects, list) or not subjects or len(subjects) > 1000 or
            any(not isinstance(sub, str) or not 1 <= len(sub) <= 256 or sub.strip() != sub for sub in subjects)):
            raise InvalidIdentityConfiguration("subject_allowlist_invalid")
        if len(set(subjects)) != len(subjects):
            raise InvalidIdentityConfiguration("duplicate_subject")
        allowed[tenant] = frozenset(subjects)
    return OIDCConfig(issuer, audience, keys, allowed)


def verify_operator_access_token(
    token: str, *, tenant: str, config: OIDCConfig, required_scope: str = _SCOPE
) -> bool:
    """Return only an authorization decision, never claims or raw token."""
    if not isinstance(token, str) or not 16 <= len(token) <= _MAX_TOKEN_BYTES:
        return False
    try:
        header = jwt.get_unverified_header(token)
        if (not isinstance(header, dict) or header.get("alg") != "RS256" or
            header.get("typ") != "at+jwt" or
            not isinstance(header.get("kid"), str)):
            return False
        key = config.keys.get(header["kid"])
        if key is None:
            return False
        payload = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=config.audience,
            issuer=config.issuer,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nbf"],
                     "strict_aud": True},
            leeway=15,
        )
        now = time.time()
        for numeric in ("iat", "exp", "nbf"):
            if type(payload.get(numeric)) not in (int, float):
                return False
        if not (0 < payload["exp"] - payload["iat"] <= _MAX_TTL_SECONDS):
            return False
        if payload["iat"] > now + 15 or payload["nbf"] > now + 15:
            return False
        if (not isinstance(payload.get("sub"), str) or
            payload["sub"] not in config.operators.get(tenant, frozenset()) or
            payload.get("garcar_tenant") != tenant):
            return False
        scope = payload.get("scope")
        if not isinstance(scope, str) or _SCOPE not in scope.split() or required_scope not in scope.split():
            return False
        return True
    except (InvalidTokenError, ValueError, TypeError, KeyError, UnicodeError):
        return False
