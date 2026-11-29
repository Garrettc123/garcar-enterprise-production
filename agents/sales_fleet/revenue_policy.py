"""Garcar Enterprise single-source commercial policy for agent-generated sales.

Source: currently active Garcar live Stripe payment links verified 2026-11-29.
This module does not verify a charge, create an invoice, or authorize outreach.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re

from .suppression import suppression_reason


@dataclass(frozen=True)
class Offer:
    key: str
    name: str
    price_usd: int
    payment_url: str
    stage: str


# Explicit, version-controlled allowlist. Obsolete $47 offers are not valid
# substitutes when a requested SKU is missing or misconfigured.
OFFERS = {
    "497": Offer("497", "Lead Follow-Up Review", 497,
                 "https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h", "review"),
    "2500": Offer("2500", "Callback Clock Installation", 2500,
                  "https://buy.stripe.com/6oUaEX4MJ0hQevhf0f43S2i", "scoped_install"),
}

# Confirmed suppressions in the Nov 29 revenue operations incident.
# Exact normalized company names; recipient/domain suppression still applies.
KNOWN_COMPANY_HOLDS = frozenset({
    "tarrant roofing", "alliance roofing dfw", "dfw roofing pro",
})
_SPACE = re.compile(r"\s+")


def normalized(value: object) -> str:
    return _SPACE.sub(" ", str(value or "").casefold().strip())


def _env_entries(name: str) -> set[str]:
    return {normalized(v) for v in os.environ.get(name, "").split(",") if normalized(v)}


def require_offer(key: object) -> Offer:
    if not isinstance(key, str) or key not in OFFERS:
        raise ValueError("unsupported_or_obsolete_offer")
    return OFFERS[key]


def company_suppression(company: object) -> str | None:
    name = normalized(company)
    # Company-controlled fields enter the outbound subject line; refuse
    # carriage returns, line feeds and other control characters.
    if any(ord(c) < 32 or ord(c) == 127 for c in str(company or "")):
        return "unsafe_company_header"
    if not name or name in {"unknown", "unknown co", "n/a"}:
        return "unverified_company"
    if name in KNOWN_COMPANY_HOLDS or name in _env_entries("FLEET_SUPPRESSED_COMPANIES"):
        return "company_suppressed"
    return None


def candidate_hold(*, company: object, email: object, offer_key: object,
                   price: object, payment_url: object) -> str | None:
    """Return pre-send denial. An absence of denial is NOT approval to send.

    The legacy recipient-bound GAR-530 approval gate remains mandatory.
    Only operator-verified recipients may reach it. $2,500 requires an
    additional written-scope authorization per recipient.
    """
    if not isinstance(offer_key, str) or offer_key not in OFFERS:
        return "unsupported_or_obsolete_offer"
    offer = OFFERS[offer_key]
    if type(price) is not int or price != offer.price_usd or payment_url != offer.payment_url:
        return "offer_mismatch"
    suppressed = company_suppression(company)
    if suppressed is not None:
        return suppressed
    reason = suppression_reason(email)
    if reason is not None:
        return reason
    address = normalized(email)
    if address not in _env_entries("FLEET_VERIFIED_EMAILS"):
        return "contact_not_operator_verified"
    if offer.stage == "scoped_install" and address not in _env_entries("FLEET_SCOPE_APPROVED_EMAILS"):
        return "written_scope_not_confirmed"
    return None
