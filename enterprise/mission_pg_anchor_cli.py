"""Operator-only, no-network signed checkpoint utility for PostgreSQL staging."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .mission_backend import backend_name, cli_control
from .mission_control import MissionDenied
from .mission_pg_anchor import capture, sign, verify, verify_database_prefix, private_write, private_read


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only PostgreSQL mission audit checkpoint")
    cmd = parser.add_subparsers(dest="action", required=True)
    issue = cmd.add_parser("capture", help="Sign a consistent audit checkpoint in a new private file")
    issue.add_argument("--tenant", required=True)
    issue.add_argument("--output", type=Path, required=True)
    check = cmd.add_parser("verify", help="Verify a signed private checkpoint")
    check.add_argument("--file", type=Path, required=True)
    check.add_argument("--against-db", action="store_true")
    args = parser.parse_args()
    try:
        kid = os.environ.get("GARCAR_MISSION_ANCHOR_KEY_ID", "")
        key = os.environ.get("GARCAR_MISSION_ANCHOR_HMAC_KEY", "").encode("utf-8")
        if args.action == "capture":
            if backend_name() != "postgres":
                raise MissionDenied("postgres_backend_required")
            with cli_control() as control:
                document = sign(capture(control, tenant=args.tenant), key=key, kid=kid)
            private_write(document, output=args.output)
            report = {"status": "private_checkpoint_created", "independently_retained": False,
                      "checkpoint_sha256": __import__("hashlib").sha256(args.output.read_bytes()).hexdigest()}
        else:
            document = private_read(args.file)
            if args.against_db:
                if backend_name() != "postgres":
                    raise MissionDenied("postgres_backend_required")
                with cli_control() as control:
                    report = verify_database_prefix(control, document=document, key=key, kid=kid)
            else:
                report = verify(document, key=key, expected_kid=kid)
            report["status"] = "signed_checkpoint_verified"
        print(json.dumps(report, sort_keys=True))
        return 0
    except Exception:
        # Never leak connection DSNs, signing keys, PII or customer identifiers.
        print(json.dumps({"status": "blocked", "reason": "audit_checkpoint_validation_or_configuration_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
