"""Fail-closed container role routing for Garcar Mission Control staging.

One image serves a private API or a finite advisory worker. No shell,
provider adapter, outbound action, tenant provisioning, or automatic resume.
Operators must deliberately select a worker role and approve each task.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Mapping

from .mission_autonomy import ACK, AUTONOMY_MODE
from .mission_backend import POSTGRES_ACK
from .mission_control import TENANT

_ROLE = "GARCAR_MISSION_SERVICE_ROLE"
_WORKER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{3,127}$")


class InvalidEntrypoint(ValueError):
    """Missing, unsafe or contradictory service configuration."""


def _bounded_int(env: Mapping[str, str], key: str, *, default: int,
                 minimum: int, maximum: int) -> str:
    raw = env.get(key, str(default))
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5:
        raise InvalidEntrypoint("invalid_worker_bound")
    value = int(raw)
    if not minimum <= value <= maximum:
        raise InvalidEntrypoint("invalid_worker_bound")
    return str(value)


def _private_path(env: Mapping[str, str], name: str) -> str:
    raw = env.get(name, "")
    if not raw or len(raw) > 512 or "\x00" in raw or not Path(raw).is_absolute():
        raise InvalidEntrypoint("private_worker_path_missing_or_invalid")
    if ".." in Path(raw).parts:
        raise InvalidEntrypoint("private_worker_path_parent_traversal")
    if not (raw == "/private" or raw.startswith("/private/")):
        raise InvalidEntrypoint("worker_path_must_use_private_volume")
    return raw


def api_port(env: Mapping[str, str]) -> int:
    """Use the explicit runtime port; preserve the legacy non-staging default."""
    staging = env.get("GARCAR_ENV", "").strip().lower() == "staging"
    raw = env.get("PORT", "8090" if staging else "8000")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5:
        raise InvalidEntrypoint("invalid_api_port")
    port = int(raw)
    if not 1024 <= port <= 65535 or (staging and port == 8000):
        raise InvalidEntrypoint("invalid_api_port")
    return port


def command(env: Mapping[str, str]) -> list[str]:
    """Build an argv list, never a shell string; no secret values included."""
    role = env.get(_ROLE, "api")
    if role == "api":
        if env.get("GARCAR_MISSION_WORKER_ACK"):
            raise InvalidEntrypoint("conflicting_api_worker_settings")
        return ["uvicorn", "enterprise.api:app", "--host", "0.0.0.0",
                "--port", str(api_port(env)), "--no-access-log", "--no-server-header",
                "--no-proxy-headers"]
    if role != "worker":
        raise InvalidEntrypoint("unknown_service_role")
    if (env.get("GARCAR_MISSION_AUTONOMY_MODE") != AUTONOMY_MODE or
            env.get("GARCAR_MISSION_WORKER_ACK") != ACK):
        raise InvalidEntrypoint("worker_autonomy_not_explicitly_authorized")
    if (env.get("GARCAR_MISSION_BACKEND") != "postgres" or
            env.get("GARCAR_MISSION_POSTGRES_ACK") != POSTGRES_ACK or
            not env.get("GARCAR_MISSION_PG_DSN")):
        raise InvalidEntrypoint("worker_postgres_staging_not_configured")
    tenants = env.get("GARCAR_MISSION_TENANTS", "")
    if not TENANT.fullmatch(tenants):
        raise InvalidEntrypoint("exactly_one_valid_tenant_required")
    wid = env.get("GARCAR_MISSION_WORKER_ID", "")
    if not _WORKER.fullmatch(wid):
        raise InvalidEntrypoint("valid_worker_id_required")
    source = _private_path(env, "GARCAR_MISSION_WORKER_INPUT_DIR")
    target = _private_path(env, "GARCAR_MISSION_WORKER_OUTPUT_DIR")
    if source.rstrip("/") == target.rstrip("/"):
        raise InvalidEntrypoint("worker_input_output_must_differ")
    cycles = _bounded_int(env, "GARCAR_MISSION_WORKER_MAX_CYCLES",
                          default=1, minimum=1, maximum=12)
    interval = _bounded_int(env, "GARCAR_MISSION_WORKER_INTERVAL_SECONDS",
                            default=60, minimum=60, maximum=3600)
    limit = _bounded_int(env, "GARCAR_MISSION_WORKER_LIMIT",
                         default=10, minimum=1, maximum=20)
    return [sys.executable, "-m", "enterprise.mission_autonomy", "--tenant", tenants,
            "--worker-id", wid, "--input-dir", source, "--output-dir", target,
            "--max-cycles", cycles, "--interval-seconds", interval,
            "--limit", limit, "--ack", ACK]


def main() -> int:
    try:
        argv = command(os.environ)
    except (InvalidEntrypoint, TypeError, ValueError):
        print(json.dumps({"status": "blocked", "reason": "service_role_configuration_invalid",
                          "message": "mission entrypoint blocked: service_role_configuration_invalid"}))
        return 2
    os.execvp(argv[0], argv)
    return 0  # pragma: no cover - exec replaces this process


if __name__ == "__main__":
    raise SystemExit(main())
