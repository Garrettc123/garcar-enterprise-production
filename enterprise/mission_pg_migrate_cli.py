"""Operator-only, fully explicit offline snapshot export and PostgreSQL import."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .mission_backend import backend_name, cli_control
from .mission_pg_migrate import export_backup, import_bundle, IMPORT_ACK


def main() -> int:
    p=argparse.ArgumentParser(description="Garcar private and audited SQLite -> isolated PostgreSQL migration")
    cmd=p.add_subparsers(dest="command", required=True)
    out=cmd.add_parser("export", help="Export only an independently hashed, suspended SQLite backup")
    out.add_argument("--backup", type=Path, required=True)
    out.add_argument("--backup-sha256", required=True)
    out.add_argument("--output", type=Path, required=True)
    imp=cmd.add_parser("import", help="Import to an EMPTY, pre-bootstrapped PostgreSQL staging schema")
    imp.add_argument("--bundle", type=Path, required=True)
    imp.add_argument("--bundle-sha256", required=True)
    imp.add_argument("--ack", required=True, help="Full isolated import acknowledgment")
    args=p.parse_args()
    try:
        if args.command == "export":
            outcome=export_backup(source=args.backup, expected_source_sha256=args.backup_sha256,
                                  output=args.output)
        else:
            if backend_name() != "postgres":
                raise ValueError("explicit_postgres_backend_required")
            if args.ack != IMPORT_ACK:
                raise ValueError("isolation_ack_required")
            with cli_control() as control:
                outcome=import_bundle(control=control,source=args.bundle,
                        expected_bundle_sha256=args.bundle_sha256,operator_ack=args.ack)
        print(json.dumps({"status":"ok",**outcome},sort_keys=True))
        return 0
    except Exception:
        # Driver errors may contain DSNs; never print paths, credentials or PII.
        print(json.dumps({"status":"blocked","reason":"migration_integrity_or_operator_gate_failed"}))
        return 1


if __name__=="__main__":
    raise SystemExit(main())
