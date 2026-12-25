"""Prepare private, evidence-gated revenue review queues; never send or charge."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .fleet import build_outreach
from .leads import Lead
from .revenue_policy import candidate_hold, company_suppression, require_offer
from .suppression import suppression_reason

REQUIRED = frozenset({"company", "contact_name", "email", "title", "vertical",
 "city", "evidence_url", "evidence_note", "source_type", "verified_at",
 "verified_by_operator", "offer_key"})
SOURCES = frozenset({"buyer_inbound", "buyer_introduction", "existing_customer", "cold_business"})


class MissionInputError(ValueError):
    pass


def parse_time(value: object) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise MissionInputError("timezone_aware_timestamp_required") from exc
    return stamp.astimezone(timezone.utc)


def evidence_url_ok(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == "https" and bool(url.hostname) and not url.username and not url.password and not url.fragment
    except ValueError:
        return False


def clean(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def prepare(rows: object, *, at: datetime | None = None) -> dict:
    if not isinstance(rows, list) or len(rows) > 100:
        raise MissionInputError("expected_at_most_100_real_candidates")
    now = at or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise MissionInputError("timezone_aware_clock_required")
    now = now.astimezone(timezone.utc)
    seen = set()
    packets = []
    for i, item in enumerate(rows):
        if not isinstance(item, dict) or not REQUIRED.issubset(item):
            raise MissionInputError(f"candidate_{i}_missing_required_evidence")
        key = clean(item["offer_key"])
        offer = require_offer(key)  # Unsupported SKUs fail, never substitute $47.
        company = clean(item["company"])
        email = clean(item["email"]).casefold()
        identity = (company.casefold(), email)
        hold = "duplicate_candidate" if identity in seen else None
        seen.add(identity)
        if not hold:
            hold = company_suppression(company) or suppression_reason(email)
        if not hold and not evidence_url_ok(item["evidence_url"]):
            hold = "invalid_evidence_url"
        if not hold and len(clean(item["evidence_note"])) < 12:
            hold = "insufficient_buyer_evidence"
        if not hold and item["source_type"] not in SOURCES:
            hold = "unknown_provenance"
        if not hold and item["source_type"] == "cold_business":
            hold = "no_verified_buyer_interest"
        if not hold and item["verified_by_operator"] is not True:
            hold = "operator_verification_required"
        if not hold and not all(clean(item[f]) for f in ("contact_name", "title", "vertical")):
            hold = "incomplete_contact_facts"
        if not hold:
            try:
                stamp = parse_time(item["verified_at"])
                if now - stamp > timedelta(days=14) or stamp > now + timedelta(minutes=5):
                    hold = "expired_or_future_verification"
            except MissionInputError:
                hold = "invalid_verification_timestamp"
        if not hold and item.get("last_outbound_at"):
            try:
                stamp = parse_time(item["last_outbound_at"])
                if stamp > now + timedelta(minutes=5) or now - stamp < timedelta(days=7):
                    hold = "recent_or_future_outbound"
            except MissionInputError:
                hold = "invalid_outbound_timestamp"
        if not hold:
            hold = candidate_hold(company=company, email=email, offer_key=key,
                                  price=offer.price_usd, payment_url=offer.payment_url)
        result = {
            "status": "HOLD" if hold else "OWNER_REVIEW",
            "hold_reason": hold, "company": company, "email": email,
            "offer_key": key, "price_usd": offer.price_usd,
            "evidence_url": clean(item["evidence_url"]),
            "evidence_note": clean(item["evidence_note"]),
            "owner_action": ("Review this evidence and seek separate recipient-bound GAR-530 approval"
                             if not hold else "Resolve hold before requesting approval"),
        }
        if not hold:
            lead = Lead(company=company, contact_name=clean(item["contact_name"]),
                        email=email, title=clean(item["title"]),
                        vertical=clean(item["vertical"]), city=clean(item["city"]),
                        source="operator_verified_record")
            draft = build_outreach(lead, sku_key=key)
            result["draft_subject"] = draft.subject
            result["draft_body"] = draft.body
            result["draft_sha256"] = hashlib.sha256(
                (draft.subject + "\n" + draft.body).encode()).hexdigest()
        packets.append(result)
    counts = Counter(p["status"] for p in packets)
    return {
        "schema_version": "garcar-revenue-mission-v1",
        "created_at": now.isoformat(),
        "no_external_actions": True,
        "revenue_verified_usd": None,
        "revenue_status": "not_checked_against_live_stripe",
        "candidate_count": len(packets),
        "owner_review_count": counts["OWNER_REVIEW"],
        "hold_count": counts["HOLD"],
        "hold_reasons": dict(Counter(p["hold_reason"] for p in packets if p["hold_reason"])),
        "packets": packets,
    }


def prepare_file(source: Path, output: Path) -> dict:
    if not source.is_file() or source.stat().st_size > 2_000_000:
        raise MissionInputError("missing_or_oversized_input")
    if output.exists():
        raise MissionInputError("output_already_exists")
    # Buyer contacts must never be written into a Git checkout, even if
    # the operator accidentally supplies a path inside this repository.
    location = output.resolve(strict=False)
    if any((parent / ".git").exists() for parent in location.parents):
        raise MissionInputError("private_output_inside_git_repo")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise MissionInputError("invalid_input_file") from exc
    report = prepare(data)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {k: report[k] for k in ("candidate_count", "owner_review_count", "hold_count", "hold_reasons")}


def main() -> None:
    parser = argparse.ArgumentParser(description="Garcar private review-only mission; no email, payment or CRM writes")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = prepare_file(args.input, args.output)
    except (MissionInputError, ValueError, OSError) as exc:
        parser.error(str(exc))
        return  # parser.error exits; this also makes initialization explicit.
    print(json.dumps({"status": "private_review_only", **result}))


if __name__ == "__main__":
    main()
