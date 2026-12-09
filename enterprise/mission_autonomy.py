"""Opt-in bounded autonomous execution of APPROVED INTERNAL advisory steps only.

No workflow proposals, approvals, provider API calls, email, money movement,
trading, deployments, recurring jobs, or secret provisioning. Each sweep uses
real operator-approved, digest-pinned local inputs. The central Mission
Control stop state remains authoritative across all worker processes.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
from typing import Callable

from .mission_backend import cli_control
from .mission_control import MissionDenied, MissionError
from .mission_supervisor import sweep, _private_directory

AUTONOMY_MODE = "bounded_advisory"
ACK = "APPROVED_INTERNAL_ADVISORY_ONLY"


def run_bounded(*, control: object, tenant: str, worker_id: str,
                input_dir: Path, output_dir: Path, max_cycles: int = 1,
                interval_seconds: int = 60, limit: int = 10,
                sleeper: Callable[[float], None] = time.sleep,
                stopped: Callable[[], bool] = lambda: False) -> dict:
    """Run up to 12 controlled sweeps, checking the tenant stop before each.

    Caller must pass both explicit environment mode and CLI acknowledgement.
    No unbounded loop exists; retries are governed by the underlying ledger.
    """
    if os.environ.get("GARCAR_MISSION_AUTONOMY_MODE") != AUTONOMY_MODE:
        raise MissionDenied("bounded_autonomy_not_enabled")
    if type(max_cycles) is not int or not 1 <= max_cycles <= 12:
        raise MissionError("invalid_cycle_limit")
    if type(interval_seconds) is not int or not 60 <= interval_seconds <= 3600:
        raise MissionError("invalid_cycle_interval")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise MissionError("invalid_step_limit")
    source = _private_directory(input_dir)
    target = _private_directory(output_dir)
    if source == target:
        raise MissionDenied("input_output_directories_must_differ")
    totals = {"status": "bounded_advisory_only", "cycles": 0, "succeeded": 0,
              "skipped": 0, "failed": 0, "external_actions": 0,
              "requires_human_review": True, "halt_reason": None}
    for tick in range(max_cycles):
        if stopped():
            totals["halt_reason"] = "operator_stop_requested"
            break
        runtime = control.tenant_status(tenant=tenant)
        if runtime.get("execution_suspended") is not False:
            totals["halt_reason"] = "tenant_execution_suspended"
            break
        timeline = control.tenant_timeline(tenant=tenant)
        if timeline.get("verified") is not True:
            raise MissionDenied("tenant_audit_integrity_unverified")
        result = sweep(control=control, tenant=tenant, worker_id=worker_id,
                       input_dir=source, output_dir=target, limit=limit)
        if result.get("external_actions") != 0:
            raise MissionDenied("unexpected_external_action")
        totals["cycles"] += 1
        for field in ("succeeded", "skipped", "failed"):
            value = result.get(field)
            if type(value) is not int or value < 0:
                raise MissionDenied("unverified_sweep_result")
            totals[field] += value
        if totals["failed"]:
            totals["halt_reason"] = "sweep_failed_requires_operator_review"
            break
        if result.get("inspected") == 0:
            # A cron-invoked worker must not idle for hours (and incur
            # unnecessary cloud charges) when no approved jobs exist.
            totals["halt_reason"] = "no_approved_steps"
            break
        if result["succeeded"] == 0 and result["skipped"] > 0:
            # Avoid retrying missing/unusable private evidence repeatedly.
            totals["halt_reason"] = "approved_evidence_requires_operator_review"
            break
        if tick + 1 < max_cycles:
            sleeper(interval_seconds)
    if totals["halt_reason"] and totals["halt_reason"] != "no_approved_steps":
        totals["status"] = "stopped_for_review"
    return totals


def main() -> int:
    parser = argparse.ArgumentParser(description="Run finite, operator-approved private advisory sweeps")
    parser.add_argument("--db", type=Path, help="SQLite only; omit for explicitly configured PostgreSQL")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--max-cycles", type=int, default=1)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--ack", required=True)
    args = parser.parse_args()
    if args.ack != ACK:
        print(json.dumps({"status": "blocked", "reason": "explicit_internal_advisory_ack_required",
                          "message": "mission worker blocked: explicit_internal_advisory_ack_required"}))
        return 2
    try:
        with cli_control(args.db) as control:
            result = run_bounded(control=control, tenant=args.tenant, worker_id=args.worker_id,
                                 input_dir=args.input_dir, output_dir=args.output_dir,
                                 max_cycles=args.max_cycles, interval_seconds=args.interval_seconds,
                                 limit=args.limit)
    except (MissionError, OSError, ValueError):
        # Never log paths, tokens, buyer evidence or connection-string errors.
        print(json.dumps({"status": "blocked", "reason": "mission_autonomy_preflight_or_execution_failed",
                          "message": "mission worker blocked: mission_autonomy_preflight_or_execution_failed"}))
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "stopped_for_review", "reason": "operator_interrupted",
                          "message": "mission worker stopped_for_review: operator_interrupted"}))
        return 130
    # "message" is what Railway displays; status and halt_reason are fixed codes.
    summary = f"mission worker {result['status']}"
    if result.get("halt_reason"):
        summary += f": {result['halt_reason']}"
    print(json.dumps({**result, "message": summary}, sort_keys=True))
    return 0 if result["status"] == "bounded_advisory_only" else 1


if __name__ == "__main__":
    raise SystemExit(main())
