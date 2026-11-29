"""Local, operator-only Mission Control backup and audit verification commands."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from .mission_control import MissionControl, MissionError
from .mission_ops import backup, checkpoint, verify_checkpoint


def main() -> int:
    p=argparse.ArgumentParser(description="Garcar Mission Control private backup and audit tool")
    p.add_argument("--db",type=Path,required=True,help="Existing private Mission Control SQLite file")
    cmd=p.add_subparsers(dest="command",required=True)
    a=cmd.add_parser("backup",help="Create new, verified, private SQLite backup")
    a.add_argument("--output",type=Path,required=True)
    a=cmd.add_parser("checkpoint",help="Create HMAC signed per-mission checkpoint")
    a.add_argument("--tenant",required=True)
    a.add_argument("--mission",required=True)
    a.add_argument("--output",type=Path,required=True)
    a=cmd.add_parser("verify",help="Verify checkpoint signature and database timeline")
    a.add_argument("--checkpoint",type=Path,required=True)
    args=p.parse_args()
    try:
        control=MissionControl(args.db)
        if args.command=="backup": outcome=backup(control,args.output)
        elif args.command=="checkpoint":outcome=checkpoint(control=control,tenant=args.tenant,mission_id=args.mission,destination=args.output)
        else:outcome=verify_checkpoint(control=control,source=args.checkpoint)
    except (MissionError, OSError, ValueError):
        print(json.dumps({"status":"blocked","reason":"private_backup_or_audit_validation_failed"}))
        return 1
    print(json.dumps({"status":"ok", **outcome},sort_keys=True))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
