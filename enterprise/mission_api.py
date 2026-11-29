"""Operator/worker-authenticated HTTP adapter for advisory Mission Control.

Does NOT call provider APIs, issue GAR-530 send/charge approvals, or execute
outbound adapters. Tokens must be different, >=32 chars and set explicitly.
"""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import sqlite3

from fastapi import APIRouter, Request, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .mission_control import MissionConflict, MissionDenied, MissionError, TENANT
from .mission_backend import api_control, backend_configured, backend_name
from .mission_oidc import InvalidIdentityConfiguration, load_oidc_config, verify_operator_access_token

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


class ClaimInput(StrictModel):
    worker_id: str = Field(min_length=4, max_length=128)
    seconds: int = Field(default=60, ge=10, le=300)
    capability: str | None = Field(default=None, max_length=60)


class CancelInput(StrictModel):
    reason: str = Field(min_length=8, max_length=240)


class TenantControlInput(StrictModel):
    reason: str = Field(min_length=8, max_length=240)


def _configuration():
    """Resolve isolated tenant credentials; reject shared multi-tenant tokens.

    Legacy env credentials are accepted only for exactly one tenant.
    Nothing in this module creates, exports or logs secrets.
    """
    tenants = {v.strip() for v in os.getenv("GARCAR_MISSION_TENANTS", "").split(",") if v.strip()}
    if not tenants or any(not TENANT.fullmatch(t) for t in tenants):
        return None
    if not backend_configured():
        return None
    auth_mode = os.getenv("GARCAR_MISSION_AUTH_MODE", "static")
    if auth_mode not in {"static", "oidc"}:
        return None
    if auth_mode == "oidc":
        try:
            load_oidc_config(tenants)
        except InvalidIdentityConfiguration:
            return None
    raw = os.getenv("GARCAR_MISSION_TENANT_TOKENS_JSON", "")
    if raw:
        try:
            mapping = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(mapping, dict) or set(mapping) != tenants:
            return None
        credentials = {}
        all_tokens = []
        for tenant in tenants:
            entry = mapping.get(tenant)
            expected_fields = {"worker"} if auth_mode == "oidc" else {"operator", "worker"}
            if not isinstance(entry, dict) or set(entry) != expected_fields:
                return None
            wk = entry["worker"]
            op = entry.get("operator", "")
            if (not isinstance(wk, str) or len(wk) < 32 or
                (auth_mode == "static" and (not isinstance(op, str) or len(op)<32 or op == wk))):
                return None
            credentials[tenant] = (op, wk)
            all_tokens.extend((wk,) if auth_mode == "oidc" else (op,wk))
        if len(set(all_tokens)) != len(all_tokens):
            return None
        return tenants, credentials
    if len(tenants) != 1:
        return None
    op = os.getenv("GARCAR_MISSION_OPERATOR_TOKEN", "")
    wk = os.getenv("GARCAR_MISSION_WORKER_TOKEN", "")
    if len(wk)<32 or (auth_mode == "static" and (len(op)<32 or hmac.compare_digest(op,wk))):
        return None
    return tenants, {next(iter(tenants)): (op if auth_mode == "static" else "",wk)}


def _auth(request: Request, tenant: str, *, worker: bool = False,
          required_scope: str = "mission-control:operator"):
    if not TENANT.fullmatch(tenant) or request.headers.get("x-garcar-tenant") != tenant:
        return JSONResponse(status_code=404, content={"error": "tenant_not_found"})
    configured = _configuration()
    if configured is None:
        return JSONResponse(status_code=503, content={"error": "mission_control_not_configured"})
    allowed, credentials = configured
    if tenant not in allowed:
        return JSONResponse(status_code=404, content={"error": "tenant_not_found"})
    operator_token, worker_token = credentials[tenant]
    authorization = request.headers.get("authorization", "")
    if worker or os.getenv("GARCAR_MISSION_AUTH_MODE", "static") == "static":
        token = worker_token if worker else operator_token
        if not hmac.compare_digest(authorization, "Bearer " + token):
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        return None
    # OIDC operator access never falls back to a reusable shared bearer token.
    if not authorization.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"error": "unauthorized"})
    try:
        identity = load_oidc_config(allowed)
    except InvalidIdentityConfiguration:
        return JSONResponse(status_code=503, content={"error": "mission_control_not_configured"})
    if not verify_operator_access_token(authorization[7:], tenant=tenant, config=identity,
                                        required_scope=required_scope):
        return JSONResponse(status_code=401, content={"error": "unauthorized"})
    return None


def _dispatch(request: Request, tenant: str, fn, *, worker: bool = False,
              required_scope: str = "mission-control:operator"):
    error = _auth(request, tenant, worker=worker, required_scope=required_scope)
    if error is not None:
        return error
    try:
        control = api_control()
        return fn(control)
    except MissionConflict:
        return JSONResponse(status_code=409, content={"error": "state_or_idempotency_conflict"})
    except MissionDenied:
        return JSONResponse(status_code=403, content={"error": "action_not_authorized_or_unknown"})
    except MissionError:
        return JSONResponse(status_code=422, content={"error": "invalid_mission_input"})
    except Exception:
        # Database and driver errors can embed credentials; never return the
        # underlying exception or connection string to remote callers.
        return JSONResponse(status_code=503, content={"error": "mission_database_unavailable"})


@router.get("/readyz")
def control_ready():
    if _configuration() is None:
        return JSONResponse(status_code=503,content={"status":"blocked"})
    try:
        if api_control().ready():
            return {"status":"ready","live_execution_enabled":False,
                    "operator_identity_mode":os.getenv("GARCAR_MISSION_AUTH_MODE", "static"),
                    "storage_backend":backend_name()}
    except Exception:
        # Do not disclose database paths or authorization details on readiness failure.
        return JSONResponse(status_code=503, content={"status":"blocked"})
    return JSONResponse(status_code=503, content={"status":"blocked"})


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


@router.get("/tenants/{tenant}/steps")
def list_steps(tenant: str, request: Request, status: str | None = None,
               limit: int = Query(25, ge=1, le=100),
               offset: int = Query(0, ge=0, le=10000)):
    return _dispatch(request, tenant, lambda c: c.list_steps(
        tenant=tenant,status=status,limit=limit,offset=offset))


@router.get("/tenants/{tenant}/metrics")
def mission_metrics(tenant: str, request: Request):
    return _dispatch(request, tenant, lambda c: c.metrics(tenant=tenant))


@router.post("/tenants/{tenant}/steps/claim-next")
def claim_next_step(tenant: str, body: ClaimInput, request: Request):
    return _dispatch(request, tenant, lambda c: c.claim_next(
        tenant=tenant, **body.model_dump()), worker=True)


@router.post("/tenants/{tenant}/steps/{step_id}/cancel")
def cancel_step(tenant: str, step_id: str, body: CancelInput, request: Request):
    return _dispatch(request, tenant, lambda c: c.cancel(
        tenant=tenant, step_id=step_id, reason=body.reason))


@router.get("/tenants/{tenant}/runtime")
def tenant_runtime(tenant: str, request: Request):
    """Private operator-only operational state, without credentials or buyer data."""
    return _dispatch(request, tenant, lambda c: c.tenant_status(tenant=tenant))


@router.get("/tenants/{tenant}/runtime/audit")
def tenant_runtime_audit(tenant: str, request: Request):
    return _dispatch(request, tenant, lambda c: c.tenant_timeline(tenant=tenant))


@router.post("/tenants/{tenant}/runtime/suspend")
def tenant_suspend(tenant: str, request: Request, body: TenantControlInput):
    return _dispatch(request,tenant,lambda c: c.set_tenant_suspension(
        tenant=tenant,suspended=True,reason=body.reason),
        required_scope="mission-control:tenant-admin")


@router.post("/tenants/{tenant}/runtime/resume")
def tenant_resume(tenant: str, request: Request, body: TenantControlInput):
    # Explicit operator-only resume; no API route can mint operator credentials.
    return _dispatch(request,tenant,lambda c: c.set_tenant_suspension(
        tenant=tenant,suspended=False,reason=body.reason),
        required_scope="mission-control:tenant-admin")
