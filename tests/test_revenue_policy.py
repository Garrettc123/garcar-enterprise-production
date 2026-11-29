"""Fail-closed regression tests for offer routing and outbound suppression."""
import pytest

from agents.sales_fleet.revenue_policy import OFFERS, candidate_hold, company_suppression, require_offer
from agents.sales_fleet import config, fleet, leads


def lead(*, company="Verified Home Services", email="owner@example.net"):
    return leads.Lead(company=company, contact_name="Pat Morgan", email=email,
                      title="Owner", vertical="HVAC", city="Cleburne", source="operator")


def test_only_two_versioned_offers():
    assert set(OFFERS) == {"497", "2500"}
    assert OFFERS["497"].price_usd == 497
    assert OFFERS["2500"].price_usd == 2500
    for key in ("47", "299", "", None, "garbage", 47):
        with pytest.raises(ValueError, match="unsupported_or_obsolete_offer"):
            require_offer(key)


def test_invalid_offer_never_falls_back_to_47():
    for key in ("47", "unknown", "299"):
        with pytest.raises(ValueError):
            fleet.build_outreach(lead(), sku_key=key)
        with pytest.raises(ValueError):
            fleet.SalesFleet(sku_key=key)


def test_approved_497_draft_does_not_claim_results_or_push_checkout():
    packet = fleet.build_outreach(lead(), sku_key="497")
    assert packet.sku_key == "497"
    assert packet.price == 497
    assert packet.sku_url == OFFERS["497"].payment_url
    assert "50" in packet.body
    assert "buy.stripe.com" not in packet.body
    assert "$47" not in packet.body
    assert "48-hour lead leak map" not in packet.subject.lower()


def test_company_suppression_from_confirmed_incident_and_env(monkeypatch):
    for name in ("Tarrant Roofing", "ALLIANCE ROOFING  DFW", "dfw roofing pro"):
        assert company_suppression(name) == "company_suppressed"
    monkeypatch.setenv("FLEET_SUPPRESSED_COMPANIES", "Example Plumbing")
    assert company_suppression("example  plumbing") == "company_suppressed"
    assert company_suppression("Unknown") == "unverified_company"


def test_verified_recipient_and_scope_are_explicit(monkeypatch):
    monkeypatch.delenv("FLEET_VERIFIED_EMAILS", raising=False)
    monkeypatch.delenv("FLEET_SCOPE_APPROVED_EMAILS", raising=False)
    offer = OFFERS["497"]
    args = {"company": "Verified Home Services", "email": "owner@example.net",
            "offer_key": "497", "price": 497, "payment_url": offer.payment_url}
    assert candidate_hold(**args) == "contact_not_operator_verified"
    monkeypatch.setenv("FLEET_VERIFIED_EMAILS", "Owner@Example.net")
    assert candidate_hold(**args) is None
    args["offer_key"] = "2500"
    args["price"] = 2500
    args["payment_url"] = OFFERS["2500"].payment_url
    assert candidate_hold(**args) == "written_scope_not_confirmed"
    monkeypatch.setenv("FLEET_SCOPE_APPROVED_EMAILS", "owner@example.net")
    assert candidate_hold(**args) is None


def test_send_mismatch_rejected_before_approval_or_network(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "RESEND_API_KEY", "test-secret")
    monkeypatch.setenv("FLEET_VERIFIED_EMAILS", "owner@example.net")
    def forbidden(*a, **k):
        raise AssertionError("network or approval reached")
    monkeypatch.setattr(fleet, "require_approval", forbidden)
    packet = fleet.build_outreach(lead())
    packet.price = 47
    result = fleet.send_email(packet)
    assert result.sent is False
    assert result.send_error == "offer_mismatch"


def test_suppressed_company_denied_even_if_email_verified(monkeypatch):
    monkeypatch.setenv("FLEET_VERIFIED_EMAILS", "owner@example.net")
    packet = fleet.build_outreach(lead(company="Tarrant Roofing"))
    assert fleet.send_email(packet).send_error == "company_suppressed"


def test_default_dry_run_and_no_prospect_sending(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setenv("FLEET_VERIFIED_EMAILS", "owner@example.net")
    packet = fleet.build_outreach(lead())
    result = fleet.send_email(packet)
    assert not result.sent
    assert result.send_error == "dry_run"


def test_revenue_pain_engine_does_not_regenerate_retired_offer():
    from agents.revenue_pain_system.engine import build_offers, build_marketing_assets
    offers = build_offers([])
    assert {o.sku for o in offers} == {"497", "2500"}
    assets = build_marketing_assets(offers)
    assert len(assets) == 2
    for asset in assets:
        assert "$47" not in asset["email"]
        assert "buy.stripe.com" not in asset["email"]
        assert "buy.stripe.com" not in asset["sms"]
        assert "buy.stripe.com" not in asset["linkedin"]
        assert asset["url"].startswith("https://buy.stripe.com/")


def test_workflow_wires_verified_recipients_without_disabling_approval_gate():
    from pathlib import Path
    workflow = (Path(__file__).resolve().parents[1]
                / ".github" / "workflows" / "sales-fleet.yml").read_text()
    assert "secrets.FLEET_VERIFIED_EMAILS" in workflow
    assert "secrets.FLEET_SCOPE_APPROVED_EMAILS" in workflow
    assert "secrets.FLEET_SUPPRESSED_COMPANIES" in workflow
    assert "secrets.APPROVAL_VERIFY_KEY" in workflow
    assert "workflow_dispatch:" in workflow
    assert "cron:" not in workflow


def test_header_injection_company_name_is_blocked():
    from agents.sales_fleet.revenue_policy import company_suppression
    assert company_suppression("Example Company\r\nBcc: target@example.net") == "unsafe_company_header"
