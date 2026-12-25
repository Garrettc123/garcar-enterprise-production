"""Local, operator-only Mission Control backup and audit verification commands."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from .mission_control import MissionControl, MissionError
from .mission_ops import backup, checkpoint, verify_checkpoint, rehearse_restore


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
    a=cmd.add_parser("rehearse-restore",help="Verify a backup SHA256 and restore privately without overwriting")
    a.add_argument("--input",type=Path,required=True)
    a.add_argument("--output",type=Path,required=True)
    a.add_argument("--sha256",required=True)
    a=cmd.add_parser("upgrade-runtime",help="Migrate v1 state to v2 with all existing tenants SUSPENDED")
    a.add_argument("--acknowledge-verified-backup",action="store_true",help="Required: existing backup verified offline")
    args=p.parse_args()
    try:
        control=MissionControl(args.db)
        if args.command=="backup": outcome=backup(control,args.output)
        elif args.command=="checkpoint":outcome=checkpoint(control=control,tenant=args.tenant,mission_id=args.mission,destination=args.output)
        elif args.command=="rehearse-restore":
            outcome=rehearse_restore(backup_file=args.input,destination=args.output,expected_sha256=args.sha256)
        elif args.command=="upgrade-runtime":
            if not args.acknowledge_verified_backup:
                raise MissionError("verified_backup_acknowledgement_required")
            outcome=control.migrate_runtime_schema()
        else:outcome=verify_checkpoint(control=control,source=args.checkpoint)
    except (MissionError, OSError, ValueError):
        print(json.dumps({"status":"blocked","reason":"private_backup_or_audit_validation_failed"}))
        return 1
    print(json.dumps({"status":"ok", **outcome},sort_keys=True))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
