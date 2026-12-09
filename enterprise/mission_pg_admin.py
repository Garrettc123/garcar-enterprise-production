"""Offline operator-only staging PostgreSQL administration.

Requires the same explicitly acknowledged PostgreSQL selection as the API.
No automatic database switch, credential minting, or production deployment.
"""
from __future__ import annotations

import argparse
import json
from .mission_backend import cli_control, backend_name
from .mission_control import MissionError, MissionDenied


def main() -> int:
    parser = argparse.ArgumentParser(description="Explicit Mission Control PostgreSQL staging administration")
    parser.add_argument("command", choices=("bootstrap", "ready", "provision", "status", "suspend", "resume"))
    parser.add_argument("--tenant", help="Required for tenant-scoped commands")
    parser.add_argument("--reason", help="Human operator's reason, at least 8 characters")
    args = parser.parse_args()
    try:
        if backend_name() != "postgres":
            raise MissionDenied("postgres_explicit_selection_required")
        if args.command in ("provision", "status", "suspend", "resume") and not args.tenant:
            raise MissionError("tenant_required")
        if args.command in ("provision", "suspend", "resume") and not args.reason:
            raise MissionError("reason_required")
        with cli_control() as db:
            if args.command == "bootstrap":
                result = db.bootstrap()
            elif args.command == "ready":
                result = {"ready": db.ready()}
            elif args.command == "provision":
                result = db.provision_tenant(tenant=args.tenant, reason=args.reason)
            elif args.command == "status":
                result = db.tenant_status(tenant=args.tenant)
            else:
                result = db.set_tenant_suspension(tenant=args.tenant,
                         suspended=args.command == "suspend", reason=args.reason)
        print(json.dumps({"status": "ok", **result, "message": f"mission pg admin {args.command} ok"}, sort_keys=True))
        return 0
    except Exception:
        # Do not print exception messages: libpq errors may contain credentials.
        print(json.dumps({"status": "blocked", "reason": "staging_database_or_operator_gate_failed",
                          "message": "mission pg admin blocked: staging_database_or_operator_gate_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
