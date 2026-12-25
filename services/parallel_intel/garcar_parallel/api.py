"""FastAPI router exposing every Parallel capability behind the caller's auth.

Mount with ``app.include_router(build_router(auth=<admin dependency>))``. Every
route except the signed webhook requires that dependency, because each call spends money.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import playbooks
from .budget import BudgetExceeded
from .client import CostGuardError, NotConfigured, ParallelIntel, TaskPending, get_intel
from .webhooks import SeenIds, WebhookVerificationError, verify

logger = logging.getLogger("garcar.parallel.api")

Handler = Callable[[dict], None]


# ---------------------------------------------------------------- request models
class SearchIn(BaseModel):
    objective: str = Field(..., min_length=3, max_length=2000)
    search_queries: list[str] = Field(..., min_length=1, max_length=5)
    mode: Literal["turbo", "fast", "basic", "advanced"] | None = None
    max_results: int | None = Field(default=None, ge=1, le=40)
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None
    after_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class ExtractIn(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=20)
    objective: str | None = Field(default=None, max_length=2000)
    full_content: bool = False


class ResearchIn(BaseModel):
    objective: str = Field(..., min_length=3, max_length=2000)
    search_queries: list[str] = Field(..., min_length=1, max_length=5)
    read_top: int = Field(default=3, ge=0, le=10)


class AnswerIn(BaseModel):
    question: str = Field(..., min_length=3, max_length=4000)
    effort: Literal["low", "medium", "high"] | None = None
    previous_response_id: str | None = None


class TaskIn(BaseModel):
    input: str | dict[str, Any]
    output_schema: str | dict[str, Any]
    processor: str | None = None
    metadata: dict[str, str | float | bool] | None = None
    wait_seconds: int = Field(default=0, ge=0, le=600, description="0 = return the run_id immediately")


class DecideIn(BaseModel):
    state: Any
    questions: dict[str, dict[str, Any]] = Field(..., min_length=1, max_length=100)


class MonitorIn(BaseModel):
    query: str = Field(..., min_length=3, max_length=2000)
    frequency: str | None = Field(default=None, pattern=r"^\d+[hdw]$")
    processor: Literal["lite", "base"] | None = None
    include_domains: list[str] | None = None
    location: str | None = Field(default=None, min_length=2, max_length=2)
    metadata: dict[str, str] | None = None


class PropertyBriefIn(BaseModel):
    address: str = Field(..., min_length=5, max_length=300)
    county: str | None = Field(default=None, max_length=60)


# ---------------------------------------------------------------- error mapping
def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotConfigured):
        return HTTPException(503, str(exc))
    if isinstance(exc, BudgetExceeded):
        return HTTPException(429, str(exc))
    if isinstance(exc, CostGuardError):
        return HTTPException(403, str(exc))
    if isinstance(exc, TaskPending):
        return HTTPException(202, str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(422, str(exc))
    code = getattr(exc, "status_code", None)
    if code == 401:
        return HTTPException(502, "Parallel rejected the API key (401). Check PARALLEL_API_KEY at https://platform.parallel.ai.")
    if code == 402:
        return HTTPException(402, "Parallel balance is too low. Add funds at https://platform.parallel.ai.")
    if code in (422, 400):
        body = getattr(exc, "body", None)
        return HTTPException(422, {"parallel_error": body if body is not None else str(exc)})
    if code == 429:
        return HTTPException(429, "Parallel rate limit hit; retry shortly.")
    logger.exception("Parallel call failed", exc_info=exc)
    return HTTPException(502, f"Parallel request failed: {type(exc).__name__}")


def _guard(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to a clean HTTP error
        raise _http_error(exc) from exc


# ---------------------------------------------------------------- default sinks
def _jsonl_sink(kind: str) -> Handler:
    def _write(record: dict) -> None:
        path = os.getenv("PARALLEL_EVENTS_FILE")
        line = {"kind": kind, "received_at": datetime.now(timezone.utc).isoformat(), **record}
        logger.info("parallel %s: %s", kind, {k: line.get(k) for k in ("run_id", "monitor_id", "status")})
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, default=str) + "\n")
    return _write


# ---------------------------------------------------------------- router
def build_router(
    *,
    get_client: Callable[[], ParallelIntel] = get_intel,
    auth: Callable[..., Any] | None = None,
    on_task_completed: Handler | None = None,
    on_monitor_event: Handler | None = None,
    prefix: str = "/api/research",
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["research"])
    deps = [Depends(auth)] if auth else []
    task_sink = on_task_completed or _jsonl_sink("task")
    monitor_sink = on_monitor_event or _jsonl_sink("monitor")
    seen = SeenIds()

    @router.get("/status", dependencies=deps)
    def status():
        return get_client().status()

    @router.post("/search", dependencies=deps)
    def search(body: SearchIn):
        return _guard(lambda: get_client().search(
            body.objective, body.search_queries, mode=body.mode, max_results=body.max_results,
            include_domains=body.include_domains, exclude_domains=body.exclude_domains, after_date=body.after_date))

    @router.post("/extract", dependencies=deps)
    def extract(body: ExtractIn):
        return _guard(lambda: get_client().extract(body.urls, body.objective, full_content=body.full_content))

    @router.post("/research", dependencies=deps)
    def research(body: ResearchIn):
        return _guard(lambda: get_client().research(body.objective, body.search_queries, read_top=body.read_top))

    @router.post("/answer", dependencies=deps)
    def answer(body: AnswerIn):
        return _guard(lambda: get_client().answer(
            body.question, effort=body.effort, previous_response_id=body.previous_response_id))

    @router.post("/decide", dependencies=deps)
    def decide(body: DecideIn):
        return _guard(lambda: get_client().decide(body.state, body.questions))

    @router.post("/tasks", dependencies=deps)
    def create_task(body: TaskIn):
        def _run():
            intel = get_client()
            run = intel.create_task(body.input, body.output_schema, processor=body.processor, metadata=body.metadata)
            if body.wait_seconds:
                try:
                    return intel.task_result(run["run_id"], wait_seconds=body.wait_seconds)
                except TaskPending:
                    return run | {"note": "still running; GET /tasks/{run_id} later or wait for the webhook"}
            return run
        return _guard(_run)

    @router.get("/tasks/{run_id}", dependencies=deps)
    def task(run_id: str, wait_seconds: int = 0):
        def _run():
            intel = get_client()
            if wait_seconds <= 0:
                st = intel.task_status(run_id)
                if st.get("status") != "completed":
                    return st
            try:
                return intel.task_result(run_id, wait_seconds=max(1, min(wait_seconds, 600)) if wait_seconds else 5)
            except TaskPending:
                return intel.task_status(run_id)
        return _guard(_run)

    @router.post("/property-brief", dependencies=deps)
    def property_brief(body: PropertyBriefIn):
        return _guard(lambda: get_client().create_task(
            playbooks.property_brief_input(body.address, body.county), playbooks.PROPERTY_BRIEF_SCHEMA,
            metadata={"kind": "property_brief"}))

    @router.get("/monitors", dependencies=deps)
    def list_monitors():
        return _guard(lambda: get_client().list_monitors())

    @router.get("/monitors/presets", dependencies=deps)
    def monitor_presets():
        return playbooks.MONITOR_PRESETS

    @router.post("/monitors", dependencies=deps)
    def create_monitor(body: MonitorIn):
        return _guard(lambda: get_client().create_monitor(
            body.query, frequency=body.frequency, processor=body.processor,
            include_domains=body.include_domains, location=body.location, metadata=body.metadata))

    @router.post("/monitors/presets/{name}", dependencies=deps)
    def create_preset_monitor(name: str):
        preset = playbooks.MONITOR_PRESETS.get(name)
        if not preset:
            raise HTTPException(404, f"unknown preset; choose from {sorted(playbooks.MONITOR_PRESETS)}")
        return _guard(lambda: get_client().create_monitor(
            preset["query"], frequency=preset["frequency"], processor=preset["processor"],
            location=preset.get("location"), metadata={"preset": name}))

    @router.delete("/monitors/{monitor_id}", dependencies=deps)
    def cancel_monitor(monitor_id: str):
        return _guard(lambda: get_client().cancel_monitor(monitor_id))

    @router.get("/monitors/{monitor_id}/events", dependencies=deps)
    def monitor_events(monitor_id: str, event_group_id: str | None = None, limit: int | None = None):
        return _guard(lambda: get_client().monitor_events(monitor_id, event_group_id=event_group_id, limit=limit))

    # Signed by Parallel, so no user auth: the HMAC is the authentication.
    @router.post("/webhooks/parallel")
    async def webhook(request: Request, background: BackgroundTasks):
        raw = await request.body()
        intel = get_client()
        try:
            webhook_id = verify(intel.settings.webhook_secret, request.headers, raw)
        except WebhookVerificationError as exc:
            raise HTTPException(401, f"invalid webhook: {exc}") from exc
        if not seen.first_time(webhook_id):
            return {"ok": True, "duplicate": True}
        try:
            event = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        background.add_task(_process_event, intel, event, task_sink, monitor_sink)
        return {"ok": True}

    return router


def _process_event(intel: ParallelIntel, event: dict, task_sink: Handler, monitor_sink: Handler) -> None:
    etype = event.get("type")
    data = event.get("data") or {}
    try:
        if etype == "task_run.status":
            run_id = data.get("run_id")
            record: dict[str, Any] = {"run_id": run_id, "status": data.get("status"), "metadata": data.get("metadata") or {}}
            if data.get("status") == "completed" and run_id:
                record |= intel.task_result(run_id, wait_seconds=30)
            else:
                record["error"] = data.get("error")
            task_sink(record)
        elif etype == "monitor.event.detected":
            monitor_id = data.get("monitor_id")
            group = (data.get("event") or {}).get("event_group_id")
            events = intel.monitor_events(monitor_id, event_group_id=group) if monitor_id and group else {"events": []}
            monitor_sink({"monitor_id": monitor_id, "event_group_id": group,
                          "metadata": data.get("metadata") or {}, "events": events.get("events", [])})
        else:
            logger.info("ignoring Parallel webhook type %s", etype)
    except Exception:  # noqa: BLE001 - background work must never crash the worker
        logger.exception("failed to process Parallel webhook %s", etype)
