"""Offline mission queue tests using fictitious examples only."""
import json
import stat
from datetime import datetime, timedelta, timezone
import pytest

from agents.sales_fleet.revenue_mission import (
    MissionInputError, prepare, prepare_file, evidence_url_ok,
)

NOW = datetime(2026, 11, 29, 17, 0, tzinfo=timezone.utc)


def lead(**kw):
    item = {
        "company": "Example Service Company", "contact_name": "Pat Smith",
        "email": "pat@example.net", "title": "Owner", "vertical": "HVAC",
        "city": "Cleburne", "evidence_url": "https://example.net/reply",
        "evidence_note": "Buyer asked for an export review with scope details.",
        "source_type": "buyer_inbound", "verified_at": NOW.isoformat(),
        "verified_by_operator": True, "offer_key": "497",
    }
    item.update(kw)
    return item


def allowed(monkeypatch):
    monkeypatch.setenv("FLEET_VERIFIED_EMAILS", "pat@example.net")


def test_empty_does_not_invent_buyers():
    out = prepare([], at=NOW)
    assert out["owner_review_count"] == 0 and out["candidate_count"] == 0
    assert out["revenue_verified_usd"] is None and out["no_external_actions"]


def test_verified_draft_has_no_checkout_and_no_send(monkeypatch):
    allowed(monkeypatch)
    out = prepare([lead()], at=NOW)
    p = out["packets"][0]
    assert p["status"] == "OWNER_REVIEW"
    assert p["price_usd"] == 497
    assert "buy.stripe.com" not in p["draft_body"]
    assert len(p["draft_sha256"]) == 64


@pytest.mark.parametrize("mod,reason", [
    ({"company": "Tarrant Roofing"}, "company_suppressed"),
    ({"source_type": "cold_business"}, "no_verified_buyer_interest"),
    ({"verified_by_operator": False}, "operator_verification_required"),
    ({"evidence_note": "ok"}, "insufficient_buyer_evidence"),
    ({"evidence_url": "http://example.net"}, "invalid_evidence_url"),
    ({"verified_at": (NOW - timedelta(days=15)).isoformat()}, "expired_or_future_verification"),
    ({"last_outbound_at": (NOW-timedelta(days=1)).isoformat()}, "recent_or_future_outbound"),
    ({"title": ""}, "incomplete_contact_facts"),
])
def test_holds_without_draft(monkeypatch, mod, reason):
    allowed(monkeypatch)
    p = prepare([lead(**mod)], at=NOW)["packets"][0]
    assert p["status"] == "HOLD"
    assert p["hold_reason"] == reason
    assert "draft_body" not in p


def test_unverified_recipient_and_installer_scope(monkeypatch):
    monkeypatch.delenv("FLEET_VERIFIED_EMAILS", raising=False)
    assert prepare([lead()], at=NOW)["packets"][0]["hold_reason"] == "contact_not_operator_verified"
    allowed(monkeypatch)
    assert prepare([lead(offer_key="2500")], at=NOW)["packets"][0]["hold_reason"] == "written_scope_not_confirmed"
    monkeypatch.setenv("FLEET_SCOPE_APPROVED_EMAILS", "pat@example.net")
    assert prepare([lead(offer_key="2500")], at=NOW)["owner_review_count"] == 1


def test_duplicate_and_obsolete(monkeypatch):
    allowed(monkeypatch)
    out = prepare([lead(), lead()], at=NOW)
    assert out["owner_review_count"] == 1 and out["hold_reasons"]["duplicate_candidate"] == 1
    with pytest.raises(ValueError, match="unsupported_or_obsolete_offer"):
        prepare([lead(offer_key="47")], at=NOW)


def test_malformed_data_and_evidence_url():
    for bad in ("not a list", {}, [1], [{}]):
        with pytest.raises(MissionInputError):
            prepare(bad, at=NOW)
    assert evidence_url_ok("https://app.hubspot.com/contacts/123/record/0-1/456")
    assert not evidence_url_ok("http://example.net")
    assert not evidence_url_ok("https://user:password@example.com/private")
    assert not evidence_url_ok("https://example.net/page#section")


def test_output_private_and_no_overwrite(tmp_path, monkeypatch):
    allowed(monkeypatch)
    inp, out = tmp_path / "lead.json", tmp_path / "private" / "queue.json"
    inp.write_text(json.dumps([lead(verified_at=datetime.now(timezone.utc).isoformat())]))
    result = prepare_file(inp, out)
    assert result["owner_review_count"] == 1
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert json.loads(out.read_text())["packets"][0]["status"] == "OWNER_REVIEW"
    with pytest.raises(MissionInputError, match="output_already_exists"):
        prepare_file(inp, out)


def test_customer_packet_must_not_be_written_inside_repository(tmp_path):
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    inp = tmp_path / "source.json"
    inp.write_text("[]")
    with pytest.raises(MissionInputError, match="private_output_inside_git_repo"):
        prepare_file(inp, repo / "review.json")
    assert not (repo / "review.json").exists()
