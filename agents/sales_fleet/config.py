"""Sales Fleet configuration — live SKUs and ICP defaults."""
from __future__ import annotations

import os

from .revenue_policy import OFFERS

# Live commercial surface. Payment links are the version-controlled Stripe
# allowlist (read back 2026-11-29). Do not silently substitute environment
# overrides or retired checkout URLs, including the obsolete $47 product.
STOREFRONT = os.getenv(
    "GARCAR_STOREFRONT",
    "https://garcar-customer-acquisition-production.up.railway.app/",
)
SKU_497 = OFFERS["497"].payment_url
SKU_2500 = OFFERS["2500"].payment_url

PAYMENTS_BASE = os.getenv(
    "GARCAR_PAYMENTS_URL",
    "https://garcar-emergency-payments-production.up.railway.app",
)
DEFAULT_SKU = os.getenv("GARCAR_DEFAULT_SKU", "497")
SKU_MAP = {
    key: {"url": offer.payment_url, "label": offer.name, "price": offer.price_usd}
    for key, offer in OFFERS.items()
}

# ICP: Texas trades (HVAC / roofing / plumbing / GC)
ICP_VERTICALS = [
    "HVAC",
    "roofing",
    "plumbing",
    "general contractor",
    "electrical",
]
ICP_TITLES = [
    "Owner",
    "President",
    "CEO",
    "Founder",
    "Principal",
    "VP Operations",
    "Director of Operations",
    "General Manager",
]
ICP_GEO = "DFW / North Texas / Grandview / Cleburne / Fort Worth / Dallas"

# Fleet limits (safe defaults)
MAX_LEADS_PER_RUN = int(os.getenv("FLEET_MAX_LEADS", "25"))
MIN_SCORE_TO_OUTREACH = float(os.getenv("FLEET_MIN_SCORE", "55"))
DRY_RUN = os.getenv("FLEET_DRY_RUN", "true").lower() in ("1", "true", "yes")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
# GAR-530: Garrett-issued send.email approval (python -m approval_gate.cli grant ...)
APPROVAL_ID = os.getenv("FLEET_APPROVAL_ID", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "Garrett at Garcar <gwc2780@gmail.com>")
LEDGER_PATH = os.getenv("FLEET_LEDGER_PATH", "agents/sales_fleet/fleet_ledger.json")
