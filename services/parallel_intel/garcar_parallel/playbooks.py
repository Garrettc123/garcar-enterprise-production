"""Garcar-specific research recipes: lead enrichment, fit scoring, DFW monitors, property briefs.

Every schema asks for public, sourced facts and allows "unknown". Nothing here
invents contact details; Parallel's per-field basis carries the citations.
"""
from __future__ import annotations

from typing import Any

FREE_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "me.com",
    "aol.com", "msn.com", "proton.me", "protonmail.com", "att.net", "sbcglobal.net", "comcast.net",
    "ymail.com", "mail.com", "gmx.com",
}
DFW_COUNTIES = ["Dallas", "Tarrant", "Collin", "Denton", "Johnson", "Ellis", "Kaufman", "Rockwall", "Parker", "Hood"]


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


LEAD_ENRICHMENT_SCHEMA: dict[str, Any] = {
    "type": "json",
    "json_schema": {
        "type": "object",
        "properties": {
            "business_name": _s("Legal or trade name of the business this lead belongs to, or 'unknown'."),
            "website": _s("Official website URL, or 'unknown'."),
            "segment": _s("One of: real_estate_team, brokerage, roofing_contractor, other_home_service, other, unknown."),
            "primary_market": _s("City/metro and state the business mainly serves, e.g. 'Fort Worth, TX', or 'unknown'."),
            "size_signal": _s("Public size signal: agent count, crew size, employee range, or 'unknown'. Cite the source."),
            "public_phone": _s("Business phone number published on the official site or listing, or 'unknown'. Never a personal number."),
            "lead_intake_channels": _s("How the business takes new leads per its site/listings: form, phone, chat, booking link; or 'unknown'."),
            "crm_or_lead_tools": _s("CRM or lead-routing tools publicly visible (e.g. Follow Up Boss, kvCORE, JobNimbus, AccuLynx), or 'unknown'."),
            "response_time_signals": _s("Public evidence about how fast they answer new leads (review quotes, stated hours), or 'unknown'."),
            "decision_maker": _s("Owner, team lead or principal broker name and title from a public source, or 'unknown'."),
            "recent_activity": _s("Most recent notable public activity (new office, hiring, awards, storm work) with month/year, or 'unknown'."),
        },
        "required": [
            "business_name", "website", "segment", "primary_market", "size_signal", "public_phone",
            "lead_intake_channels", "crm_or_lead_tools", "response_time_signals", "decision_maker", "recent_activity",
        ],
        "additionalProperties": False,
    },
}


def lead_input(*, email: str, name: str | None = None, notes: str | None = None, **fields: Any) -> dict:
    """Identifying detail for one lead. The email domain anchors the right business."""
    domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
    data: dict[str, Any] = {"contact_name": name or "unknown"}
    if domain and domain not in FREE_EMAIL_DOMAINS:
        data["business_domain"] = domain
    for key in ("team_name", "market", "crm", "phone"):
        val = fields.get(key)
        if val:
            data[key] = str(val)[:200]
    if notes:
        data["intake_notes"] = notes[:1500]
    data["context"] = "Prospect for Garcar lead-response services in the Dallas-Fort Worth area."
    return data


def lead_fit_questions() -> dict[str, dict]:
    return {
        "serves_dfw": {
            "type": "noul",
            "instructions": "Does this business actively serve the Dallas-Fort Worth, Texas area?",
        },
        "segment": {
            "type": "choice",
            "instructions": "Which category best describes this business? Select unknown when evidence is insufficient.",
            "criteria": {
                "real_estate_team": "A residential real estate team or brokerage.",
                "roofing_contractor": "A roofing or storm-restoration contractor.",
                "other_home_service": "Another home-service trade (HVAC, plumbing, remodeling, etc.).",
                "other": "A business outside these categories.",
                "unknown": "The evidence does not establish what the business does.",
            },
        },
        "inbound_lead_volume": {
            "type": "score",
            "instructions": "How much inbound lead flow does this business show publicly (ads, listing volume, review count, multiple lead channels)?",
            "criteria": [
                "No visible inbound marketing or lead channels.",
                "One basic channel (a contact form or phone number) and little review activity.",
                "Several channels or steady review activity suggesting regular inbound leads.",
                "Heavy inbound marketing: ads, many listings or reviews, multiple intake channels.",
            ],
        },
    }


def lead_state(lead_input_data: dict) -> dict:
    return {k: v for k, v in lead_input_data.items() if k != "intake_notes"}


MONITOR_PRESETS: dict[str, dict[str, Any]] = {
    "dfw_hail_storms": {
        "query": (
            "Hail and severe wind storm damage reports affecting Dallas-Fort Worth counties "
            f"({', '.join(DFW_COUNTIES)}), Texas"
        ),
        "processor": "lite",
        "frequency": "1d",
        "location": "US",
        "why": "Storm days drive roofing lead spikes; the call-back gap is the Garcar offer.",
    },
    "dfw_re_team_moves": {
        "query": "Dallas-Fort Worth real estate teams launching, expanding, or switching brokerages",
        "processor": "lite",
        "frequency": "1d",
        "location": "US",
        "why": "New or growing teams are the buyers of the $497 review and $2,500 install.",
    },
    "johnson_county_roofing": {
        "query": "Roofing contractor news, storm repair activity, and permit changes in Johnson County, Texas (Cleburne, Burleson, Grandview, Alvarado)",
        "processor": "lite",
        "frequency": "1w",
        "location": "US",
        "why": "Home-base market for South DFW trades outreach.",
    },
}

PROPERTY_SOURCE_DOMAINS = [
    "johnsoncad.com", "johnsoncountytx.org", "johnson.tx.publicsearch.us",
    "dallascad.org", "tad.org", "collincad.org", "dentoncad.com",
]


def property_brief_input(address: str, county: str | None = None) -> dict:
    return {"address": address.strip(), "county": county or "unknown", "state": "TX"}


PROPERTY_BRIEF_SCHEMA = {
    "type": "text",
    "description": (
        "A short, cited brief on this Texas property from public records: appraisal district account and "
        "assessed values with tax year, owner of record as listed by the appraisal district, recent recorded "
        "deeds or liens if public, lot/building facts, and any active listing. Mark every fact with its source "
        "and say 'not found' rather than estimating. This is research, not an appraisal or title opinion."
    ),
}
