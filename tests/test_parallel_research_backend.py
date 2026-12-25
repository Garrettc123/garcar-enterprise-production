"""Backend wiring for Parallel research: lead enrichment storage, notes, webhook sinks.

Uses an in-memory SQLite DB and a fake Parallel client; no network, no key.
"""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import research
from database import Base
from models import Lead, ResearchRun


class FakeIntel:
    def __init__(self, webhook=False):
        self.settings = SimpleNamespace(configured=True, auto_enrich_leads=True)
        self.webhook = webhook
        self.tasks = []

    def decide(self, state, questions):
        assert "intake_notes" not in state
        return {"decision_id": "decisions_1", "refused": [], "citations": [], "answers": {
            "serves_dfw": {"type": "noul", "noul": 0.91},
            "segment": {"type": "choice", "choice": "roofing_contractor", "probabilities": {}},
            "inbound_lead_volume": {"type": "score", "score": 2.0}}}

    def create_task(self, data, schema, metadata=None, **_):
        self.tasks.append((data, metadata))
        return {"run_id": "trun_9", "status": "queued", "processor": "base", "webhook": self.webhook}

    def task_result(self, run_id, wait_seconds=600):
        return {"run_id": run_id, "status": "completed", "processor": "base", "output_type": "json",
                "content": {"business_name": "Acme Roofing", "website": "https://acme.example",
                            "segment": "roofing_contractor", "decision_maker": "unknown"},
                "basis": [{"field": "website", "citations": [{"url": "https://acme.example"}]}]}


@pytest.fixture
def db_factory(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(research, "SessionLocal", factory)
    db = factory()
    db.add(Lead(email="owner@acmeroofing.com", name="Sam", notes="market=Cleburne, TX"))
    db.commit()
    db.close()
    return factory


def test_enrich_lead_polls_stores_runs_and_notes(db_factory, monkeypatch):
    fake = FakeIntel(webhook=False)
    monkeypatch.setattr(research, "get_intel", lambda: fake)
    out = research.enrich_lead(1)
    assert out["status"] == "completed" and out["run_id"] == "trun_9"
    assert fake.tasks[0][0]["business_domain"] == "acmeroofing.com"
    assert fake.tasks[0][1] == {"kind": "lead_enrichment", "lead_id": "1"}
    db = db_factory()
    runs = {r.kind: r for r in db.query(ResearchRun).all()}
    assert runs["lead_fit"].lead_id == 1 and runs["lead_enrichment"].status == "completed"
    assert json.loads(runs["lead_enrichment"].result_json)["basis"][0]["field"] == "website"
    notes = db.get(Lead, 1).notes
    assert "parallel_fit: serves_dfw=0.91 segment=roofing_contractor inbound_volume=2.0/3" in notes
    assert "business_name=Acme Roofing" in notes and "decision_maker" not in notes  # 'unknown' dropped
    research.enrich_lead(1)  # idempotent notes
    assert db_factory().get(Lead, 1).notes.count("parallel_fit:") == 1


def test_webhook_mode_defers_then_sink_completes(db_factory, monkeypatch):
    fake = FakeIntel(webhook=True)
    monkeypatch.setattr(research, "get_intel", lambda: fake)
    assert research.enrich_lead(1)["delivery"] == "webhook"
    assert db_factory().query(ResearchRun).filter_by(kind="lead_enrichment").one().status == "queued"
    research._on_task_completed(fake.task_result("trun_9") | {"metadata": {"kind": "lead_enrichment", "lead_id": "1"}})
    run = db_factory().query(ResearchRun).filter_by(external_id="trun_9").one()
    assert run.status == "completed" and run.lead_id == 1
    assert "website=https://acme.example" in db_factory().get(Lead, 1).notes


def test_monitor_events_are_stored_once(db_factory):
    rec = {"monitor_id": "monitor_1", "metadata": {"preset": "dfw_hail_storms"},
           "events": [{"event_id": "mevt_1", "content": "Hail in Cleburne", "basis": []}]}
    research._on_monitor_event(rec)
    research._on_monitor_event(rec)
    rows = db_factory().query(ResearchRun).filter_by(kind="monitor_event").all()
    assert len(rows) == 1 and rows[0].processor == "dfw_hail_storms"


def test_schedule_is_noop_without_key(monkeypatch):
    fake = FakeIntel()
    fake.settings.configured = False
    monkeypatch.setattr(research, "get_intel", lambda: fake)
    bg = SimpleNamespace(tasks=[], add_task=lambda *a: bg.tasks.append(a))
    assert research.schedule_lead_enrichment(bg, 1) is False and bg.tasks == []


def test_research_routes_are_admin_only():
    paths = {r.path: r for r in research.router.routes}
    assert "/api/research/webhooks/parallel" in paths and "/api/research/leads/{lead_id}/enrich" in paths
    for path, route in paths.items():
        if path.endswith("/webhooks/parallel"):
            continue
        deps = [d.call for d in route.dependant.dependencies]
        assert research.get_admin_user in deps, path
