"""Sales Fleet runtime — autonomous cycle that feeds the revenue loop."""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from approval_gate import ApprovalRequired, require_approval  # GAR-530

from . import config
from .leads import Lead, source_leads
from .suppression import suppression_reason
from .revenue_policy import candidate_hold, require_offer


@dataclass
class OutreachPacket:
    lead: Lead
    subject: str
    body: str
    sku_key: str
    sku_url: str
    price: int
    provider_id: Optional[str] = None
    sent: bool = False
    send_error: Optional[str] = None


@dataclass
class FleetRunResult:
    run_id: str
    started_at: str
    finished_at: str
    dry_run: bool
    leads_sourced: int
    leads_scored: int
    outreach_ready: int
    outreach_sent: int
    packets: List[Dict[str, Any]] = field(default_factory=list)
    payments_health: Dict[str, Any] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def score_lead(lead: Lead) -> float:
    """Deterministic ICP score — no LLM required for the skeleton."""
    if not lead.company or not lead.title or not lead.vertical or not lead.email:
        return 0.0
    score = 40.0
    title = (lead.title or "").lower()
    for t in ("owner", "president", "ceo", "founder", "principal"):
        if t in title:
            score += 25
            break
    else:
        if "vp" in title or "director" in title or "gm" in title:
            score += 15
    if lead.email:
        score += 15
    if lead.vertical.lower() in [v.lower() for v in config.ICP_VERTICALS]:
        score += 10
    city = (lead.city or "").lower()
    if any(
        g in city
        for g in (
            "dallas",
            "fort worth",
            "arlington",
            "cleburne",
            "grandview",
            "dfw",
            "plano",
            "irving",
        )
    ):
        score += 10
    return min(100.0, score)


def build_outreach(lead: Lead, sku_key: str | None = None) -> OutreachPacket:
    sku_key = sku_key if sku_key is not None else config.DEFAULT_SKU
    require_offer(sku_key)
    sku = config.SKU_MAP[sku_key]
    first = (lead.contact_name or "there").split()[0]
    # A first contact invites buyer discovery, not immediate checkout.
    # $2,500 installation requires a separately approved written scope.
    # Cold copy must not embed a checkout URL or an unproven result.
    if sku_key == "497":
        body = (
            f"Hi {first} — I review up to 50 rows from a company's own lead "
            f"follow-up export and return an evidence-based callback sheet. "
            f"The fixed review is $497; no CRM migration is needed. "
            f"Would the intake requirements be useful?\n\n— Garrett"
        )
        subject = f"{lead.company} — Lead Follow-Up Review"
    else:
        body = (
            f"Hi {first} — following our scope discussion, I can prepare a "
            f"written plan for the Callback Clock installation. "
            f"The standard fixed installation offer is $2,500, subject "
            f"to the approved scope.\n\n— Garrett"
        )
        subject = f"{lead.company} — Callback Clock scope"
    return OutreachPacket(
        lead=lead,
        subject=subject,
        body=body,
        sku_key=sku_key,
        sku_url=sku["url"],
        price=sku["price"],
    )


# Drafting tools mark unfinished copy with bracketed notes or template tags.
# Any of these anywhere in a subject or body means it is not ready to send.
# Kept in step with governance/outreach_compliance.py in systems-master-hub (GAR-582).
_PLACEHOLDER_TAG = re.compile(
    r"\[\s*(?:review|do\s+not\s+send|(?:insert|todo|tbd|tbc|placeholder|fill\s*in)\b)[^\]]*\]",
    re.IGNORECASE,
)
# No word boundary after "review", so "[REVIEWED ...]" is blocked too.
_REVIEW_TAG = re.compile(r"\[\s*(?:review|do\s+not\s+send)[^\]]*\]", re.IGNORECASE)


def _has_placeholder(text: str) -> bool:
    """Return whether text still holds a bracketed placeholder or template tag."""
    return bool(_PLACEHOLDER_TAG.search(text)) or "{{" in text or "}}" in text


def _compliant_delivery_body(packet: OutreachPacket) -> tuple[str | None, str | None]:
    """Validate a separately configured business footer at the final send boundary.

    This is a local input gate, not proof of mailing-address legitimacy or of
    operational unsubscribe handling. A real owner review remains mandatory.
    """
    from urllib.parse import urlsplit

    if not isinstance(packet.subject, str) or not isinstance(packet.body, str):
        return "email_unresolved_placeholder", None
    subject = packet.subject.strip().upper()
    if subject.startswith(("[REVIEW", "[DO NOT SEND", "DRAFT:")) or _REVIEW_TAG.search(packet.subject):
        return "email_review_only_subject", None
    body = packet.body.casefold()
    if _has_placeholder(packet.subject) or _has_placeholder(packet.body) or any(placeholder in body for placeholder in (
        "[insert valid business postal mailing address",
        "[your_business_address]", "[unsubscribe_link]",
        "[recipient_email]", "[specific_use_case]",
    )):
        return "email_unresolved_placeholder", None

    address = os.getenv("FLEET_MAILING_ADDRESS", "").strip()
    if (
        len(address) < 12 or "[" in address or "]" in address
        or "\r" in address or "\n" in address
        or not any(char.isdigit() for char in address)
    ):
        return "email_business_address_required", None

    url = os.getenv("FLEET_UNSUBSCRIBE_URL", "").strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "email_unsubscribe_url_required", None
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or any(c.isspace() for c in url)
        or "[" in url or "]" in url
    ):
        return "email_unsubscribe_url_required", None

    return None, (
        packet.body.rstrip()
        + "\n\nGarcar Enterprise LLC\n"
        + address
        + "\nOpt out of commercial emails: " + url
    )


def send_email(packet: OutreachPacket, dry_run: bool | None = None) -> OutreachPacket:
    """Send via Resend when key present and not dry-run. Else leave as ready."""
    # Fail before the approval gate or any network call for bounced, suppressed,
    # missing, or malformed recipients. Holds also apply to dry-run previews.
    # All agents must re-check price, live link, recipient, and scope at the
    # LAST send boundary; a forged or stale packet cannot bypass this gate.
    reason = suppression_reason(packet.lead.email)
    if reason is None:
        reason = candidate_hold(
            company=packet.lead.company, email=packet.lead.email,
            offer_key=packet.sku_key, price=packet.price,
            payment_url=packet.sku_url,
        )
    if reason is None:
        try:
            expected = build_outreach(packet.lead, sku_key=packet.sku_key)
            if packet.subject != expected.subject or packet.body != expected.body:
                reason = "packet_content_mismatch"
        except (ValueError, TypeError, KeyError):
            reason = "unsupported_or_obsolete_offer"
    if reason is not None:
        packet.sent = False
        packet.send_error = reason
        return packet
    if config.DRY_RUN if dry_run is None else dry_run:
        packet.sent = False
        packet.send_error = "dry_run"
        return packet
    # Refuse unconfigured, incomplete, or review-only commercial content
    # before touching the approval store or the Resend network.
    reason, delivery_body = _compliant_delivery_body(packet)
    if reason is not None:
        packet.sent = False
        packet.send_error = reason
        return packet
    if not packet.lead.eligible_for_outreach:
        packet.sent = False
        packet.send_error = "verified_email_source_and_consent_required"
        return packet
    if not config.RESEND_API_KEY:
        packet.send_error = "resend_not_configured"
        return packet
    try:  # GAR-530: live sends need FLEET_APPROVAL_ID covering this recipient
        require_approval("send.email", config.APPROVAL_ID, to=packet.lead.email,
                         site="agents.sales_fleet.fleet.send_email")
    except ApprovalRequired as exc:
        packet.send_error = f"approval_required:{exc.reason}"
        return packet
    try:
        import urllib.request

        payload = json.dumps(
            {
                "from": config.EMAIL_FROM,
                "to": [packet.lead.email],
                "subject": packet.subject,
                "text": delivery_body,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={
                "Authorization": f"Bearer {config.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                receipt = json.load(resp)
                provider_id = receipt.get("id") if isinstance(receipt, dict) else None
                if isinstance(provider_id, str) and provider_id.strip():
                    packet.provider_id = provider_id
                    packet.sent = True
                else:
                    packet.send_error = "provider_acceptance_unknown"
            else:
                packet.send_error = f"resend_http_{resp.status}"
    except Exception as exc:
        packet.send_error = f"{type(exc).__name__}:{exc}"
    return packet


def check_payments_edge() -> Dict[str, Any]:
    """Confirm payments control plane (webhook path) is reachable."""
    import urllib.request

    url = f"{config.PAYMENTS_BASE.rstrip('/')}/health"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            body = json.load(resp)
            ready = isinstance(body, dict) and body.get("ready_for_live_webhooks") is True and body.get("unsigned_local_test_enabled") is False
            return {"ok": ready, "status": resp.status, "url": url}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"}


def append_ledger(result: FleetRunResult) -> None:
    path = Path(config.LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    history: list = []
    if path.exists():
        history = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(history, list):
            raise ValueError("Existing ledger must contain a list")
    history.append(result.to_dict())
    path.write_text(json.dumps(history[-100:], indent=2), encoding="utf-8")


class SalesFleet:
    """Five-agent autonomous sales fleet."""

    def __init__(self, sku_key: str | None = None, limit: int | None = None):
        self.sku_key = require_offer(sku_key if sku_key is not None else config.DEFAULT_SKU).key
        self.limit = config.MAX_LEADS_PER_RUN if limit is None else limit

    def run(self, dry_run: bool | None = None) -> FleetRunResult:
        dry_run = config.DRY_RUN if dry_run is None else dry_run
        started = datetime.now(timezone.utc)
        run_id = f"fleet_{started.strftime('%Y%m%dT%H%M%SZ')}"
        notes: List[str] = []

        leads = source_leads(limit=self.limit)
        notes.append(f"scout:sourced={len(leads)}")

        for lead in leads:
            lead.score = score_lead(lead)
        ranked = sorted(leads, key=lambda L: L.score, reverse=True)
        qualified = [L for L in ranked if L.score >= config.MIN_SCORE_TO_OUTREACH
                     and L.eligible_for_outreach]
        notes.append(f"scorer:qualified={len(qualified)} min={config.MIN_SCORE_TO_OUTREACH}")

        packets: List[OutreachPacket] = []
        sent = 0
        payments = check_payments_edge()
        for lead in qualified:
            packet = build_outreach(lead, sku_key=self.sku_key)
            if not dry_run and not payments.get("ok"):
                packet.send_error = "payments_health_unavailable"
            else:
                packet = send_email(packet, dry_run)
            if packet.sent:
                sent += 1
            packets.append(packet)

        if not payments.get("ok"):
            notes.append("watcher:payments_edge_degraded — fix before expecting cash")
        else:
            notes.append("watcher:payments_edge_ok")

        finished = datetime.now(timezone.utc)
        result = FleetRunResult(
            run_id=run_id,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
            dry_run=dry_run,
            leads_sourced=len(leads),
            leads_scored=len(ranked),
            outreach_ready=sum(1 for p in packets if p.send_error in ("dry_run", "resend_not_configured") or (p.send_error or "").startswith("approval_required:")),
            outreach_sent=sent,
            packets=[
                {
                    "company": p.lead.company,
                    "contact": p.lead.contact_name,
                    "email": p.lead.email,
                    "score": p.lead.score,
                    "vertical": p.lead.vertical,
                    "subject": p.subject,
                    "sku": p.sku_key,
                    "price": p.price,
                    "sku_url": p.sku_url,
                    "source": p.lead.source,
                    "source_id": p.lead.source_id,
                    "provider_id": p.provider_id,
                    "sent": p.sent,
                    "send_error": p.send_error,
                    "body_preview": p.body[:180],
                }
                for p in packets
            ],
            payments_health=payments,
            notes=notes,
        )
        append_ledger(result)
        return result


def run_fleet_once(
    sku_key: str | None = None,
    limit: int | None = None,
    dry_run: bool | None = None,
) -> FleetRunResult:
    fleet = SalesFleet(sku_key=sku_key, limit=limit)
    return fleet.run(dry_run)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Garcar autonomous sales fleet")
    parser.add_argument("--sku", default=None, choices=list(config.SKU_MAP))
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--live", action="store_true", help="Disable dry-run (sends email if Resend configured)"
    )
    args = parser.parse_args()
    result = run_fleet_once(sku_key=args.sku, limit=args.limit, dry_run=not args.live)
    summary = result.to_dict()
    summary.pop("packets")
    print(json.dumps(summary, indent=2))
    if not result.payments_health.get("ok") or (not result.dry_run and result.outreach_sent < result.outreach_ready):
        raise SystemExit(1)
