"""Opt-in local advisory worker for a single approved Garcar Mission Control step.

No external requests, emails, provider mutations, billing or shell execution.
Only built-in deterministic functions run. Never prints source PII or auth tokens.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from .mission_control import MissionError, MissionDenied
from .mission_backend import cli_control

MAX_SOURCE_BYTES = 2_000_000


def _private_output(path: Path) -> None:
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise MissionDenied("absolute_unused_private_output_required")
    target=path.resolve(strict=False)
    if any((p/".git").exists() for p in target.parents):
        raise MissionDenied("output_inside_git_checkout")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name=="posix" and target.parent.stat().st_mode & 0o077:
        raise MissionDenied("private_output_directory_required")


def advisory(capability: str, source_bytes: bytes) -> dict:
    """Evaluate ONLY deterministic, side-effect-free operations."""
    try:
        payload=json.loads(source_bytes.decode("utf-8"))
    except (UnicodeError,ValueError) as exc:
        raise MissionError("invalid_advisory_json") from exc
    if capability=="ANALYZE_EVIDENCE":
        if not isinstance(payload,(list,dict)):
            raise MissionError("evidence_must_be_object_or_list")
        return {"kind":"evidence_inventory","source_sha256":hashlib.sha256(source_bytes).hexdigest(),
                "record_count":len(payload),"verified_buyer_count":None,
                "external_actions":[],"actual_business_outcome":"not_verified"}
    if capability=="CHECK_POLICY":
        if not isinstance(payload,dict):
            raise MissionError("policy_payload_must_be_object")
        # Import existing, source-controlled Garcar commercial policy. All
        # resulting decisions are advisory; nothing calls send_email.
        from agents.sales_fleet.revenue_policy import candidate_hold,require_offer
        offer=require_offer(payload.get("offer_key"))
        reason=candidate_hold(company=payload.get("company"),email=payload.get("email"),
            offer_key=offer.key,price=payload.get("price_usd"),payment_url=payload.get("payment_url"))
        return {"kind":"commercial_policy_review","state":"HOLD" if reason else "OWNER_REVIEW",
                "reason":reason,"offer_key":offer.key,"external_actions":[],
                "gar530_approval_required":True}
    if capability=="PREPARE_UNSENT_DRAFT":
        from agents.sales_fleet.revenue_mission import prepare
        report=prepare(payload)
        report["external_actions"]=[]
        return report
    if capability=="REVIEW_SCOPE":
        if not isinstance(payload,dict):
            raise MissionError("scope_payload_must_be_object")
        required={"buyer", "authorized_contact", "accepted_scope", "secure_transfer",
                  "retention_policy", "delivery_terms"}
        missing=sorted(field for field in required if not isinstance(payload.get(field),str)
                       or not payload[field].strip())
        return {"kind":"scope_completeness_review","state":"INCOMPLETE" if missing else "OWNER_REVIEW",
                "missing_fields":missing,"payment_status":"not_independently_verified",
                "buyer_signature_verified":False,"external_actions":[]}
    raise MissionDenied("external_or_unregistered_capability")


def run_once(*, control: object, tenant: str, step_id: str, worker_id: str,
             source: Path, output: Path) -> dict:
    """Make one privately persisted, digest-pinned advisory result."""
    _private_output(output)
    if not source.is_file() or source.is_symlink() or source.stat().st_size>MAX_SOURCE_BYTES:
        raise MissionDenied("missing_or_oversized_private_source")
    raw=source.read_bytes()
    digest=hashlib.sha256(raw).hexdigest()
    step=control.worker_step(tenant=tenant,step_id=step_id)
    if step["status"]!="READY" or digest!=step["input_sha256"]:
        raise MissionDenied("step_not_approved_or_source_digest_mismatch")
    # Compute bounded internal result before leasing. No external side effects.
    result=advisory(step["capability"],raw)
    result_raw=(json.dumps(result,sort_keys=True,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    lease=control.lease(tenant=tenant,step_id=step_id,worker_id=worker_id,seconds=120)
    if lease["status"]!="RUNNING":
        raise MissionDenied("step_not_leaseable")
    fd=os.open(output,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(result_raw)
            f.flush()
            os.fsync(f.fileno())
        done=control.complete(tenant=tenant,step_id=step_id,lease_token=lease["lease_token"],
                     result_sha256=hashlib.sha256(result_raw).hexdigest(),success=True)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {"step_id":step_id,"status":done["status"],"result_sha256":hashlib.sha256(result_raw).hexdigest(),
            "human_review_required":True,"external_actions":0}


def main() -> int:
    p=argparse.ArgumentParser(description="Local, zero-network Garcar advisory agent worker")
    p.add_argument("--db",type=Path,help="Required only for default SQLite; omit for explicit PostgreSQL staging")
    p.add_argument("--tenant",required=True)
    p.add_argument("--step",required=True)
    p.add_argument("--worker-id",required=True)
    p.add_argument("--input",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    try:
        with cli_control(args.db) as control:
            result=run_once(control=control,tenant=args.tenant,step_id=args.step,
                            worker_id=args.worker_id,source=args.input,output=args.output)
    except (MissionError,OSError,ValueError):
        print(json.dumps({"status":"blocked","reason":"advisory_worker_could_not_verify_input_or_state"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
