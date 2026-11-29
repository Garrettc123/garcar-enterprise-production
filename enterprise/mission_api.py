"""Operator/worker-authenticated HTTP adapter for advisory Mission Control.

Does NOT call provider APIs, issue GAR-530 send/charge approvals, or execute
outbound adapters. Tokens must be different, >=32 chars and set explicitly.
"""
from __future__ import annotations

import hmac
import os
from pathlib import Path
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .mission_control import MissionControl, MissionConflict, MissionDenied, MissionError, TENANT

router = APIRouter(prefix="/v1/mission-control", tags=["mission-control"])


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MissionInput(StrictModel):
    idempotency_key: str = Field(min_length=4, max_length=128)
    objective: str = Field(min_length=8, max_length=500)
    evidence_sha256: str = Field(min_length=64, max_length=64)


class ActionInput(StrictModel):
    action_key: str = Field(min_length=4, max_length=128)
    capability: str = Field(min_length=5, max_length=60)
    input_sha256: str = Field(min_length=64, max_length=64)


class DecisionInput(StrictModel):
    approve: bool
    reason: str = Field(min_length=8, max_length=240)


class LeaseInput(StrictModel):
    worker_id: str = Field(min_length=4, max_length=128)
    seconds: int = Field(default=60, ge=10, le=300)


class CompletionInput(StrictModel):
    lease_token: str = Field(min_length=24, max_length=256)
    result_sha256: str = Field(min_length=64, max_length=64)
    success: bool


def _auth(request: Request, tenant: str, *, worker: bool = False):
    if not TENANT.fullmatch(tenant):
        return JSONResponse(status_code=404, content={"error": "tenant_not_found"})
    allowed = set(filter(None,(x.strip() for x in os.getenv("GARCAR_MISSION_TENANTS", "").split(","))))
    if tenant not in allowed or request.headers.get("x-garcar-tenant") != tenant:
        return JSONResponse(status_code=404, content={"error": "tenant_not_found"})
    operator_token = os.getenv("GARCAR_MISSION_OPERATOR_TOKEN", "")
    worker_token = os.getenv("GARCAR_MISSION_WORKER_TOKEN", "")
    db_path = os.getenv("GARCAR_MISSION_DB_PATH", "")
    if (len(operator_token) < 32 or len(worker_token) < 32 or
        hmac.compare_digest(operator_token,worker_token) or
        not Path(db_path).is_absolute()):
        return JSONResponse(status_code=503, content={"error": "mission_control_not_configured"})
    token = worker_token if worker else operator_token
    actual = request.headers.get("authorization", "")
    if not hmac.compare_digest(actual, "Bearer " + token):
        return JSONResponse(status_code=401, content={"error": "unauthorized"})
    return None


def _dispatch(request: Request, tenant: str, fn, *, worker: bool = False):
    error = _auth(request, tenant, worker=worker)
    if error is not None:
        return error
    try:
        control = MissionControl(os.environ["GARCAR_MISSION_DB_PATH"])
        return fn(control)
    except MissionConflict:
        return JSONResponse(status_code=409, content={"error": "state_or_idempotency_conflict"})
    except MissionDenied:
        return JSONResponse(status_code=403, content={"error": "action_not_authorized_or_unknown"})
    except MissionError:
        return JSONResponse(status_code=422, content={"error": "invalid_mission_input"})
    except (OSError,sqlite3.Error):
        return JSONResponse(status_code=503, content={"error": "mission_database_unavailable"})


@router.get("/readyz")
def control_ready():
    allowed = os.getenv("GARCAR_MISSION_TENANTS", "")
    if not allowed:
        return JSONResponse(status_code=503,content={"status":"blocked"})
    # A health check must not reveal tenant names, tokens, or DB details.
    op = os.getenv("GARCAR_MISSION_OPERATOR_TOKEN", "")
    wk = os.getenv("GARCAR_MISSION_WORKER_TOKEN", "")
    path = os.getenv("GARCAR_MISSION_DB_PATH", "")
    if len(op)<32 or len(wk)<32 or hmac.compare_digest(op,wk) or not Path(path).is_absolute():
        return JSONResponse(status_code=503,content={"status":"blocked"})
    try:
        if MissionControl(path).ready():
            return {"status":"ready","live_execution_enabled":False}
    except (OSError, sqlite3.Error, MissionError):
        # Fail closed, without exposing private path/connection details.
        return JSONResponse(status_code=503, content={"status": "blocked"})
    return JSONResponse(status_code=503, content={"status": "blocked"})


@router.post("/tenants/{tenant}/missions",status_code=201)
def create_mission(tenant: str, body: MissionInput, request: Request):
    return _dispatch(request, tenant, lambda c: c.create_mission(tenant=tenant,**body.model_dump()))


@router.get("/tenants/{tenant}/missions/{mission_id}")
def get_mission(tenant: str, mission_id: str, request: Request):
    return _dispatch(request, tenant, lambda c: c.snapshot(tenant=tenant,mission_id=mission_id))


@router.get("/tenants/{tenant}/missions/{mission_id}/timeline")
def get_timeline(tenant: str, mission_id: str, request: Request):
    return _dispatch(request, tenant, lambda c: c.timeline(tenant=tenant,mission_id=mission_id))


@router.post("/tenants/{tenant}/missions/{mission_id}/steps",status_code=201)
def propose_step(tenant: str, mission_id: str, body: ActionInput, request: Request):
    return _dispatch(request, tenant, lambda c: c.propose(tenant=tenant,mission_id=mission_id,**body.model_dump()))


@router.post("/tenants/{tenant}/steps/{step_id}/decision")
def decide_step(tenant: str, step_id: str, body: DecisionInput, request: Request):
    return _dispatch(request,tenant, lambda c: c.decide(tenant=tenant,step_id=step_id,approve=body.approve,decision_note=body.reason))


@router.post("/tenants/{tenant}/steps/{step_id}/lease")
def lease_step(tenant: str, step_id: str, body: LeaseInput, request: Request):
    return _dispatch(request,tenant, lambda c: c.lease(tenant=tenant,step_id=step_id,**body.model_dump()),worker=True)


@router.post("/tenants/{tenant}/steps/{step_id}/complete")
def complete_step(tenant: str, step_id: str, body: CompletionInput, request: Request):
    return _dispatch(request,tenant, lambda c: c.complete(tenant=tenant,step_id=step_id,**body.model_dump()),worker=True)
