"""Explicit Mission Control storage backend selection.

SQLite remains the default. PostgreSQL requires a staging-only acknowledgement,
individually provisioned schema/tenants, and a validated TLS connection. This
module does not bootstrap, migrate, resume, or deploy a database.

A per-process bounded pool is reused across HTTP requests. A changed DSN or a
forked inherited pool always fails closed, requiring an explicit process restart.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import threading
from typing import Iterator

from .mission_control import MissionControl, MissionDenied, MissionError

POSTGRES_ACK = "I_UNDERSTAND_STAGING_ONLY_NO_MIGRATION"
_EPHEMERAL_CI_ACK = "EPHEMERAL_LOCAL_PG16_CI_ONLY"
_POOL_LOCK = threading.RLock()
_POOL = None
_POOL_FINGERPRINT: str | None = None
_POOL_PID: int | None = None


def backend_name() -> str:
    value = os.environ.get("GARCAR_MISSION_BACKEND", "sqlite")
    if value not in ("sqlite", "postgres"):
        raise MissionDenied("unknown_mission_backend")
    return value


def backend_configured() -> bool:
    try:
        selected = backend_name()
    except MissionDenied:
        return False
    if selected == "sqlite":
        path = os.environ.get("GARCAR_MISSION_DB_PATH", "")
        return bool(path and Path(path).is_absolute())
    return (os.environ.get("GARCAR_MISSION_POSTGRES_ACK") == POSTGRES_ACK and
            bool(os.environ.get("GARCAR_MISSION_PG_DSN")))


def _new_pg():
    if backend_name() != "postgres" or not backend_configured():
        raise MissionDenied("postgres_not_explicitly_configured")
    # Importing and opening a connection must be delayed until explicitly opted in.
    from .mission_pg import MissionPgControl
    dsn = os.environ["GARCAR_MISSION_PG_DSN"]
    allow_loopback = False
    if os.getenv("GARCAR_MISSION_PG_LOOPBACK_CI_ACK") == _EPHEMERAL_CI_ACK:
        # This exception is restricted to the exact ephemeral CI database.
        # It cannot disable TLS for a real managed PostgreSQL target.
        try:
            from psycopg.conninfo import conninfo_to_dict
            parsed = conninfo_to_dict(dsn)
        except (ImportError, ValueError, TypeError) as exc:
            raise MissionDenied("invalid_ephemeral_postgres_test_target") from exc
        if parsed.get("host") != "127.0.0.1" or parsed.get("dbname") != "garcar_mission_pg_test":
            raise MissionDenied("ephemeral_postgres_test_target_mismatch")
        allow_loopback = True
    return MissionPgControl(dsn=dsn, allow_insecure_loopback=allow_loopback)


def _fingerprint() -> str:
    return hashlib.sha256(os.environ["GARCAR_MISSION_PG_DSN"].encode()).hexdigest()


def api_control():
    """Get a process-safe backend. Never change a live pool's connection target."""
    if backend_name() == "sqlite":
        if not backend_configured():
            raise MissionDenied("sqlite_database_path_missing")
        return MissionControl(os.environ["GARCAR_MISSION_DB_PATH"])
    if not backend_configured():
        raise MissionDenied("postgres_not_explicitly_configured")
    global _POOL, _POOL_FINGERPRINT, _POOL_PID
    with _POOL_LOCK:
        pid = os.getpid()
        fingerprint = _fingerprint()
        if _POOL is not None:
            if _POOL_PID != pid:
                raise MissionDenied("postgres_pool_inherited_after_fork_restart_required")
            if _POOL_FINGERPRINT != fingerprint:
                raise MissionDenied("postgres_configuration_changed_restart_required")
            return _POOL
        pool = _new_pg()
        _POOL, _POOL_FINGERPRINT, _POOL_PID = pool, fingerprint, pid
        return pool


def close_api_pool() -> None:
    """Close only pools belonging to this process; never reuse after a fork."""
    global _POOL, _POOL_FINGERPRINT, _POOL_PID
    with _POOL_LOCK:
        instance = _POOL
        owner = _POOL_PID
        _POOL, _POOL_FINGERPRINT, _POOL_PID = None, None, None
        if instance is not None and owner == os.getpid():
            instance.close()


@contextmanager
def cli_control(sqlite_path: Path | None = None) -> Iterator[object]:
    """Open an explicit one-shot worker backend, always closing PG resources."""
    selected = backend_name()
    if selected == "sqlite":
        if sqlite_path is None:
            raise MissionError("sqlite_worker_db_required")
        yield MissionControl(sqlite_path)
        return
    if sqlite_path is not None:
        raise MissionDenied("sqlite_path_for_postgres_worker_forbidden")
    control = _new_pg()
    try:
        yield control
    finally:
        control.close()


atexit.register(close_api_pool)
