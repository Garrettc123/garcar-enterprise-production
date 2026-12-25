"""Explicit, no-network provisioner for the Garcar Mission Control ledger."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from .mission_control import MissionControl, MissionError


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision and inspect an advisory-only mission ledger")
    parser.add_argument("action", choices=("bootstrap", "ready"))
    parser.add_argument("--db", type=Path, required=True, help="Private absolute SQLite file outside any Git checkout")
    args = parser.parse_args()
    try:
        control = MissionControl(args.db)
        if args.action == "bootstrap":
            control.bootstrap()
        result = control.ready()
        print(json.dumps({"ready": result, "external_execution_enabled": False}))
        return 0 if result else 1
    except (OSError, MissionError):
        print(json.dumps({"ready": False, "error": "provisioning_or_readiness_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
