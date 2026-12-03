"""A safe container healthcheck that never probes external services or logs secrets.

API reports liveness, not database readiness; the worker has no HTTP server.
For workers, process existence is the container liveness signal and database
safety is enforced by the advisory executable itself. Always require external
readiness/tenant-audit checks before declaring a functional worker healthy.
"""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

from .mission_entrypoint import api_port


def main() -> int:
    if os.environ.get("GARCAR_MISSION_SERVICE_ROLE", "api") == "worker":
        return 0  # Docker daemon checks process existence separately.
    if os.environ.get("GARCAR_MISSION_SERVICE_ROLE", "api") != "api":
        return 1
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{api_port(os.environ)}/health", timeout=2) as response:
            return 0 if response.status == 200 else 1
    except (OSError, urllib.error.URLError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
