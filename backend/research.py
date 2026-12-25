"""Parallel web research wired into the Garcar backend.

Mounts the shared ``garcar_parallel`` router at /api/research (admin only), stores
results in ``research_runs``, and enriches + fit-scores every new lead
(~$0.011 per lead: one Decisions call + one Task ``base`` run), bounded by the
daily budget in PARALLEL_DAILY_BUDGET_USD.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

try:
    import garcar_parallel  # noqa: F401  (installed: pip install -e services/parallel_intel)
except ImportError:  # running from a plain checkout: use the in-repo package
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "parallel_intel"))

from garcar_parallel import BudgetExceeded, NotConfigured, TaskPending, get_intel  # noqa: E402
from garcar_parallel import playbooks  # noqa: E402
from garcar_parallel.api import build_router  # noqa: E402

from auth import get_admin_user  # noqa: E402
from database import SessionLocal, get_db  # noqa: E402
from models import Lead, ResearchRun  # noqa: E402

logger = logging.getLogger("garcar.research")


# ---------------------------------------------------------------- persistence helpers
def _append_note(lead: Lead, line: str) -> None:
    existing = lead.notes or ""
    if line in existing:
        return
    lead.notes = f"{existing}\n{line}" if existing else line


def _upsert_run(db: Session, *, external_id: str | None, kind: str, **fields: Any) -> ResearchRun:
    run = db.query(ResearchRun).filter(ResearchRun.external_id == external_id).first() if external_id else None
    if run is None:
        run = ResearchRun(external_id=external_id, kind=kind)
        db.add(run)
    for key, value in fields.items():
        if key == "result":
            run.result_json = json.dumps(value, default=str)
        else:
            setattr(run, key, value)
    db.commit()
    db.refresh(run)
    return run


def _fit_summary(decision: dict) -> str:
    a = decision.get("answers") or {}
    parts = []
    dfw = a.get("serves_dfw") or {}
    if dfw.get("type") == "noul":
        parts.append(f"serves_dfw={dfw.get('noul', 0):.2f}")
    seg = a.get("segment") or {}
    if seg.get("type") == "choice":
        parts.append(f"segment={seg.get('choice')}")
    vol = a.get("inbound_lead_volume") or {}
    if vol.get("type") == "score":
        parts.append(f"inbound_volume={vol.get('score', 0):.1f}/3")
    if decision.get("refused"):
        parts.append("refused=" + ",".join(decision["refused"]))
    return "parallel_fit: " + (" ".join(parts) or "no answer")


def _enrichment_summary(content: Any) -> str:
    if not isinstance(content, dict):
        return "parallel_enrichment: completed (see research_runs)"
    keys = ("business_name", "website", "segment", "primary_market", "decision_maker", "crm_or_lead_tools")
    parts = [f"{k}={content[k]}" for k in keys if content.get(k) and str(content[k]).lower() != "unknown"]
    return "parallel_enrichment: " + (" | ".join(parts) or "nothing public found")


def _store_task_result(db: Session, result: dict, *, kind: str = "lead_enrichment", lead_id: int | None = None) -> ResearchRun:
    status = result.get("status") or "completed"
    run = _upsert_run(
        db, external_id=result.get("run_id"), kind=kind, status=status, processor=result.get("processor"),
        result={k: result.get(k) for k in ("output_type", "content", "basis", "warnings")},
        error=json.dumps(result["error"], default=str) if result.get("error") else None,
        **({"lead_id": lead_id} if lead_id else {}),
    )
    if run.kind == "lead_enrichment" and run.lead_id and status == "completed":
        lead = db.query(Lead).filter(Lead.id == run.lead_id).first()
        if lead:
            _append_note(lead, _enrichment_summary(result.get("content")))
            db.commit()
    return run


# ---------------------------------------------------------------- lead enrichment
def enrich_lead(lead_id: int, *, wait: bool = True) -> dict:
    """Fit-score (Decisions) and enrich (Task) one lead. Safe to call from a background thread."""
    intel = get_intel()
    db = SessionLocal()
    summary: dict[str, Any] = {"lead_id": lead_id}
    try:
        lead = db.query(Lead).filter(Lead.id == lead_id).first()
        if not lead:
            return summary | {"error": "lead not found"}
        data = playbooks.lead_input(email=lead.email, name=lead.name, notes=lead.notes)

        try:
            decision = intel.decide(playbooks.lead_state(data), playbooks.lead_fit_questions())
            _upsert_run(db, external_id=decision.get("decision_id"), kind="lead_fit", lead_id=lead_id,
                        status="completed", processor="decisions-fast", result=decision)
            _append_note(lead, _fit_summary(decision))
            db.commit()
            summary["fit"] = decision.get("answers")
        except (BudgetExceeded, NotConfigured) as exc:
            logger.warning("lead %s fit skipped: %s", lead_id, exc)
            return summary | {"skipped": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.exception("lead %s fit failed", lead_id)
            summary["fit_error"] = type(exc).__name__

        try:
            run = intel.create_task(data, playbooks.LEAD_ENRICHMENT_SCHEMA,
                                    metadata={"kind": "lead_enrichment", "lead_id": str(lead_id)})
        except (BudgetExceeded, NotConfigured) as exc:
            logger.warning("lead %s enrichment skipped: %s", lead_id, exc)
            return summary | {"skipped": str(exc)}
        _upsert_run(db, external_id=run["run_id"], kind="lead_enrichment", lead_id=lead_id,
                    status=run.get("status") or "queued", processor=run.get("processor"))
        summary["run_id"] = run["run_id"]

        if run.get("webhook") or not wait:
            return summary | {"status": "queued", "delivery": "webhook" if run.get("webhook") else "poll"}
        try:
            result = intel.task_result(run["run_id"], wait_seconds=600)
        except TaskPending:
            return summary | {"status": "running"}
        _store_task_result(db, result, lead_id=lead_id)
        return summary | {"status": result.get("status"), "content": result.get("content")}
    finally:
        db.close()


def schedule_lead_enrichment(background: BackgroundTasks, lead_id: int) -> bool:
    """Called from lead capture. No-op unless a key is set and auto-enrichment is on."""
    settings = get_intel().settings
    if not (settings.configured and settings.auto_enrich_leads):
        return False
    background.add_task(_safe_enrich, lead_id)
    return True


def _safe_enrich(lead_id: int) -> None:
    try:
        enrich_lead(lead_id)
    except Exception:  # noqa: BLE001 - never break lead capture
        logger.exception("lead %s enrichment crashed", lead_id)


# ---------------------------------------------------------------- webhook sinks
def _on_task_completed(record: dict) -> None:
    meta = record.get("metadata") or {}
    lead_id = int(meta["lead_id"]) if str(meta.get("lead_id", "")).isdigit() else None
    db = SessionLocal()
    try:
        _store_task_result(db, record, kind=meta.get("kind") or "task", lead_id=lead_id)
    finally:
        db.close()


def _on_monitor_event(record: dict) -> None:
    db = SessionLocal()
    try:
        for event in record.get("events") or []:
            _upsert_run(db, external_id=event.get("event_id"), kind="monitor_event", status="completed",
                        processor=(record.get("metadata") or {}).get("preset"),
                        result={"monitor_id": record.get("monitor_id"), **event})
    finally:
        db.close()


# ---------------------------------------------------------------- router
router = build_router(auth=get_admin_user, on_task_completed=_on_task_completed, on_monitor_event=_on_monitor_event)


def _run_view(run: ResearchRun) -> dict:
    return {
        "id": run.id, "kind": run.kind, "external_id": run.external_id, "lead_id": run.lead_id,
        "status": run.status, "processor": run.processor, "error": run.error,
        "result": json.loads(run.result_json) if run.result_json else None,
        "created_at": run.created_at, "updated_at": run.updated_at,
    }


@router.post("/leads/{lead_id}/enrich", status_code=202)
def enrich_lead_route(lead_id: int, background: BackgroundTasks, admin=Depends(get_admin_user), db: Session = Depends(get_db)):
    if not db.query(Lead).filter(Lead.id == lead_id).first():
        raise HTTPException(404, "Lead not found")
    if not get_intel().settings.configured:
        raise HTTPException(503, "PARALLEL_API_KEY is not set")
    background.add_task(_safe_enrich, lead_id)
    return {"lead_id": lead_id, "status": "queued", "estimated_cost_usd": 0.011}


@router.get("/leads/{lead_id}")
def lead_research(lead_id: int, admin=Depends(get_admin_user), db: Session = Depends(get_db)):
    runs = db.query(ResearchRun).filter(ResearchRun.lead_id == lead_id).order_by(ResearchRun.id.desc()).all()
    return [_run_view(r) for r in runs]


@router.get("/runs")
def recent_runs(kind: str | None = None, limit: int = 50, admin=Depends(get_admin_user), db: Session = Depends(get_db)):
    q = db.query(ResearchRun).order_by(ResearchRun.id.desc())
    if kind:
        q = q.filter(ResearchRun.kind == kind)
    return [_run_view(r) for r in q.limit(max(1, min(limit, 500))).all()]
