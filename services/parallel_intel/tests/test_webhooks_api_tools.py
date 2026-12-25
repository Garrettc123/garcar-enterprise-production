import json
import time

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from conftest import WEBHOOK_SECRET
from garcar_parallel import playbooks
from garcar_parallel.api import build_router
from garcar_parallel.tools import UNTRUSTED_NOTE, anthropic_tools, engine_adapters, openai_tools, run_tool
from garcar_parallel.webhooks import WebhookVerificationError, sign, verify


def _signed(body: dict, webhook_id="whevent_1", ts=None):
    raw = json.dumps(body).encode()
    ts = str(int(ts if ts is not None else time.time()))
    return raw, {"webhook-id": webhook_id, "webhook-timestamp": ts,
                 "webhook-signature": "v1,bogus v1," + sign(WEBHOOK_SECRET, webhook_id, ts, raw),
                 "content-type": "application/json"}


def test_verify_accepts_valid_and_rejects_tampering_and_replay():
    raw, headers = _signed({"type": "x"})
    assert verify(WEBHOOK_SECRET, headers, raw) == "whevent_1"
    with pytest.raises(WebhookVerificationError):
        verify(WEBHOOK_SECRET, headers, raw + b" ")
    old_raw, old_headers = _signed({"type": "x"}, ts=time.time() - 3600)
    with pytest.raises(WebhookVerificationError):
        verify(WEBHOOK_SECRET, old_headers, old_raw)
    with pytest.raises(WebhookVerificationError):
        verify(None, headers, raw)


def test_known_vector_matches_docs_algorithm():
    # Independent recomputation of the documented scheme.
    import base64, hashlib, hmac
    key = base64.b64decode(WEBHOOK_SECRET.removeprefix("whsec_"))
    expected = base64.b64encode(hmac.new(key, b"id.1.{}", hashlib.sha256).digest()).decode()
    assert sign(WEBHOOK_SECRET, "id", "1", b"{}") == expected


@pytest.fixture
def app(make_intel):
    intel = make_intel()
    tasks, monitors = [], []

    def admin(authorization: str | None = Header(default=None)):
        if authorization != "Bearer admin":
            raise HTTPException(401)

    app = FastAPI()
    app.include_router(build_router(get_client=lambda: intel, auth=admin,
                                    on_task_completed=tasks.append, on_monitor_event=monitors.append))
    app.state.tasks, app.state.monitors, app.state.intel = tasks, monitors, intel
    return app


def test_routes_require_auth_and_work(app, sdk):
    c = TestClient(app)
    assert c.post("/api/research/search", json={"objective": "abc", "search_queries": ["a b c"]}).status_code == 401
    h = {"Authorization": "Bearer admin"}
    r = c.post("/api/research/search", headers=h, json={"objective": "abc", "search_queries": ["a b c"]})
    assert r.status_code == 200 and len(r.json()["results"]) == 5
    assert c.post("/api/research/answer", headers=h, json={"question": "who?"}).json()["text"] == "Answer text."
    assert c.post("/api/research/tasks", headers=h, json={"input": "x", "output_schema": "y", "processor": "ultra"}).status_code == 403
    assert c.post("/api/research/tasks", headers=h, json={"input": "x", "output_schema": "y", "wait_seconds": 5}).json()["status"] == "completed"
    assert c.post("/api/research/monitors/presets/dfw_hail_storms", headers=h).json()["monitor_id"] == "monitor_1"
    assert c.post("/api/research/monitors/presets/nope", headers=h).status_code == 404
    st = c.get("/api/research/status", headers=h).json()
    assert st["settings"]["configured"] is True and "test-only-key" not in json.dumps(st)


def test_webhook_verifies_dedupes_and_dispatches(app):
    c = TestClient(app)
    raw, headers = _signed({"type": "task_run.status", "data": {"run_id": "trun_1", "status": "completed",
                                                                 "metadata": {"lead_id": "7"}}})
    assert c.post("/api/research/webhooks/parallel", content=raw, headers=headers).json() == {"ok": True}
    assert app.state.tasks[0]["content"]["business_name"] == "Acme Roofing"
    assert app.state.tasks[0]["metadata"] == {"lead_id": "7"}
    assert c.post("/api/research/webhooks/parallel", content=raw, headers=headers).json()["duplicate"] is True
    raw2, headers2 = _signed({"type": "monitor.event.detected", "data": {
        "monitor_id": "monitor_1", "event": {"event_group_id": "mevtgrp_1"}, "metadata": {"preset": "dfw_hail_storms"}}},
        webhook_id="whevent_2")
    assert c.post("/api/research/webhooks/parallel", content=raw2, headers=headers2).status_code == 200
    assert app.state.monitors[0]["events"][0]["event_group_id"] == "mevtgrp_1"
    bad = dict(headers2, **{"webhook-id": "whevent_3"})
    assert c.post("/api/research/webhooks/parallel", content=raw2, headers=bad).status_code == 401


def test_tools_wrap_untrusted_content(make_intel):
    intel = make_intel()
    assert {t["function"]["name"] for t in openai_tools()} == {"search_web", "read_pages", "web_answer"}
    assert anthropic_tools()[0]["input_schema"]["required"] == ["objective", "search_queries"]
    out = run_tool("search_web", {"objective": "o", "search_queries": ["a b c"]}, intel)
    assert out["note"] == UNTRUSTED_NOTE and out["results"]
    assert engine_adapters(intel)["web_answer"]({"question": "q?"})["sources"] == ["https://source.example"]


def test_lead_playbook_uses_business_domain_only():
    biz = playbooks.lead_input(email="Owner@AcmeRoofing.com", name="Sam", team_name="Acme", phone="817-555-0100")
    assert biz["business_domain"] == "acmeroofing.com" and biz["team_name"] == "Acme"
    assert "business_domain" not in playbooks.lead_input(email="sam@gmail.com")
    schema = playbooks.LEAD_ENRICHMENT_SCHEMA["json_schema"]
    assert set(schema["required"]) == set(schema["properties"]) and schema["additionalProperties"] is False
    assert len(json.dumps(playbooks.LEAD_ENRICHMENT_SCHEMA)) < 15000
    q = playbooks.lead_fit_questions()
    assert q["segment"]["type"] == "choice" and "unknown" in q["segment"]["criteria"]
    assert 2 <= len(q["inbound_lead_volume"]["criteria"]) <= 10
