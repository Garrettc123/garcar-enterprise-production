"""Bounded batch processing for approved, digest-named internal advisory jobs.

No network, no cron installation, no unattended process launch, no outbound,
charges, deployments or trading. This module runs only when called explicitly.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .mission_control import MissionControl, MissionDenied, MissionError
from .mission_backend import cli_control
from .mission_worker import run_once


def _private_directory(path: Path) -> Path:
    if not path.is_absolute() or path.is_symlink():
        raise MissionDenied("absolute_private_directory_required")
    resolved=path.resolve(strict=False)
    if any((x/".git").exists() for x in resolved.parents):
        raise MissionDenied("private_directory_inside_git")
    resolved.mkdir(parents=True,exist_ok=True,mode=0o700)
    if not resolved.is_dir() or (os.name=="posix" and resolved.stat().st_mode & 0o077):
        raise MissionDenied("private_directory_permissions_required")
    return resolved


def sweep(*, control: object, tenant: str, worker_id: str,
          input_dir: Path, output_dir: Path, limit: int = 20) -> dict:
    """Process at most 20 approved READY steps, skipping unknown inputs.

    Files are named <source_sha256>.json and must contain exact byte-matching
    operator-approved evidence. A missing file never triggers data synthesis.
    """
    if type(limit) is not int or not 1<=limit<=20:
        raise MissionError("sweep_limit_out_of_range")
    source_root=_private_directory(input_dir)
    target_root=_private_directory(output_dir)
    if source_root==target_root:
        raise MissionDenied("input_output_directories_must_differ")
    items=control.list_steps(tenant=tenant,status="READY",limit=limit)["steps"]
    summary={"inspected":len(items),"succeeded":0,"skipped":0,
             "failed":0,"external_actions":0,"status":"bounded_advisory_only"}
    for row in items:
        meta=control.worker_step(tenant=tenant,step_id=row["id"])
        source=source_root/(meta["input_sha256"]+".json")
        output=target_root/(row["id"]+".json")
        if not source.is_file() or source.is_symlink() or output.exists():
            summary["skipped"]+=1
            continue
        try:
            run_once(control=control,tenant=tenant,step_id=row["id"],worker_id=worker_id,
                     source=source,output=output)
            summary["succeeded"]+=1
        except (MissionError,OSError,ValueError):
            summary["failed"]+=1
    return summary


def main() -> int:
    p=argparse.ArgumentParser(description="Run a single bounded authorized advisory queue sweep")
    p.add_argument("--db",type=Path,help="Required only for default SQLite; omit for explicit PostgreSQL staging")
    p.add_argument("--tenant",required=True)
    p.add_argument("--worker-id",required=True)
    p.add_argument("--input-dir",type=Path,required=True)
    p.add_argument("--output-dir",type=Path,required=True)
    p.add_argument("--limit",type=int,default=20)
    args=p.parse_args()
    try:
        with cli_control(args.db) as control:
            result=sweep(control=control,tenant=args.tenant,
                worker_id=args.worker_id,input_dir=args.input_dir,output_dir=args.output_dir,limit=args.limit)
    except (MissionError,OSError,ValueError):
        print(json.dumps({"status":"blocked","reason":"advisory_queue_preflight_failed"}))
        return 1
    print(json.dumps(result,sort_keys=True))
    return 0 if result["failed"]==0 else 1

if __name__=="__main__":
    raise SystemExit(main())
