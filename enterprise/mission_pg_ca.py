"""Pin-verified bootstrap of the staging PostgreSQL CA certificate.

Mission PostgreSQL connections require ``sslmode=verify-full`` with an explicit
``sslrootcert`` file (see mission_pg.py). Railway's postgres-ssl image keeps
the database's own CA at a fixed path on the database volume and documents
reading it with ``pg_read_file``. This launcher fetches that CA over an
encrypted connection, accepts it **only** if its SHA-256 fingerprint equals the
operator-pinned value copied from the database's boot log (an independent
channel), writes it where ``GARCAR_MISSION_PG_DSN`` expects it, then execs the
real command. Any mismatch, missing setting or fetch failure stops the
container before the worker runs: it fails closed.

Settings (all required):
- GARCAR_MISSION_PG_CA_SHA256: pinned fingerprint, hex with or without colons.
- GARCAR_MISSION_PG_CA_SOURCE_DSN: same server and database, sslmode=require.
  Used for this one read only; never for mission data.
- GARCAR_MISSION_PG_DSN: the verify-full DSN; its sslrootcert is the output path.

Usage: python -m enterprise.mission_pg_ca [command ...]
With no command, starts ``python -m enterprise.mission_entrypoint``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import tempfile
from pathlib import Path
from typing import Callable, Mapping, Sequence

CA_PATH_ON_SERVER = "/var/lib/postgresql/data/certs/root.crt"
DEFAULT_COMMAND = (sys.executable, "-m", "enterprise.mission_entrypoint")
_PEM_BLOCK = re.compile(
    r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


class CaBootstrapError(Exception):
    """Fail-closed refusal. The message is a fixed code, never a secret."""


def normalize_fingerprint(raw: str) -> str:
    value = raw.strip().replace(":", "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise CaBootstrapError("pinned_fingerprint_must_be_sha256_hex")
    return value


def fingerprint_of_pem(pem: str) -> str:
    blocks = _PEM_BLOCK.findall(pem or "")
    if len(blocks) != 1:
        raise CaBootstrapError("expected_exactly_one_ca_certificate")
    try:
        der = ssl.PEM_cert_to_DER_cert(blocks[0])
    except ValueError as exc:
        raise CaBootstrapError("ca_certificate_not_parseable") from exc
    return hashlib.sha256(der).hexdigest()


def _conninfo(dsn: str) -> dict:
    try:
        from psycopg.conninfo import conninfo_to_dict
        return conninfo_to_dict(dsn)
    except ImportError as exc:
        raise CaBootstrapError("postgres_driver_not_installed") from exc
    except (ValueError, TypeError) as exc:
        raise CaBootstrapError("invalid_postgres_dsn") from exc


def plan(env: Mapping[str, str]) -> tuple[str, str, Path]:
    """Validate settings and return (pinned fingerprint, source DSN, output path)."""
    pinned = normalize_fingerprint(env.get("GARCAR_MISSION_PG_CA_SHA256", ""))
    target = env.get("GARCAR_MISSION_PG_DSN", "")
    source = env.get("GARCAR_MISSION_PG_CA_SOURCE_DSN", "")
    if not target or not source:
        raise CaBootstrapError("ca_source_and_target_dsn_required")
    t, s = _conninfo(target), _conninfo(source)
    if t.get("sslmode") != "verify-full" or not t.get("sslrootcert"):
        raise CaBootstrapError("target_dsn_must_be_verify_full_with_sslrootcert")
    if s.get("sslmode") not in ("require", "verify-ca", "verify-full"):
        raise CaBootstrapError("source_dsn_must_be_encrypted")
    for key in ("host", "dbname"):
        if not t.get(key) or t.get(key) != s.get(key):
            raise CaBootstrapError("source_and_target_must_be_same_database")
    # Bind the same single TCP endpoint, not just the same hostname.
    # Reject libpq endpoint indirection and multi-host fallback.
    for parsed in (t, s):
        if parsed.get("hostaddr") or parsed.get("service") or "," in parsed["host"]:
            raise CaBootstrapError("ca_endpoint_indirection_not_allowed")
        port = parsed.get("port") or "5432"
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise CaBootstrapError("ca_endpoint_port_invalid")
    if int(t.get("port") or "5432") != int(s.get("port") or "5432"):
        raise CaBootstrapError("source_and_target_must_be_same_port")
    out = Path(t["sslrootcert"])
    if not out.is_absolute() or ".." in out.parts:
        raise CaBootstrapError("sslrootcert_must_be_absolute")
    return pinned, source, out


def fetch_ca_pem(source_dsn: str) -> str:
    import psycopg
    with psycopg.connect(source_dsn, connect_timeout=5) as conn:
        row = conn.execute("SELECT pg_read_file(%s)", (CA_PATH_ON_SERVER,)).fetchone()
    return row[0] if row else ""


def _matches(path: Path, pinned: str) -> bool:
    try:
        return hmac.compare_digest(fingerprint_of_pem(path.read_text()), pinned)
    except (OSError, CaBootstrapError):
        return False


def ensure_ca(env: Mapping[str, str], fetch: Callable[[str], str] = fetch_ca_pem) -> Path:
    pinned, source, out = plan(env)
    if _matches(out, pinned):
        return out  # Already in place from an earlier start in this container.
    try:
        pem = fetch(source)
    except CaBootstrapError:
        raise
    except Exception as exc:  # libpq messages can contain credentials; drop them.
        raise CaBootstrapError("ca_fetch_failed") from exc
    if not hmac.compare_digest(fingerprint_of_pem(pem), pinned):
        raise CaBootstrapError("ca_fingerprint_mismatch")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".ca-", suffix=".crt")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(pem if pem.endswith("\n") else pem + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return out


def main(argv: Sequence[str] | None = None) -> int:
    command = list(argv if argv is not None else sys.argv[1:]) or list(DEFAULT_COMMAND)
    try:
        ensure_ca(os.environ)
    except CaBootstrapError as exc:
        reason = str(exc)
        # "message" makes Railway show the line instead of a blank entry.
        print(json.dumps({"status": "blocked", "reason": reason,
                          "message": f"mission postgres CA bootstrap blocked: {reason}"}), flush=True)
        return 2
    print(json.dumps({"status": "ok", "message": "mission postgres CA verified against pinned fingerprint"}),
          flush=True)
    os.execvp(command[0], command)
    return 0  # pragma: no cover - exec replaces this process


if __name__ == "__main__":
    raise SystemExit(main())
