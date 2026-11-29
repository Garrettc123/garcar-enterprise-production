"""Independent, offline release evidence for the $497 buyer-owned callback review.

Checks output byte-for-byte against the original source and deterministic rules.
Does not verify Stripe, buyer consent, human QA, delivery, or production approval.
Never uploads files or contacts anyone. Only --attest creates an output file.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import csv
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import stat
import sys

from .callback_review import (
    MAX_INPUT_BYTES, MAX_ROWS, OPTIONAL_COLUMNS, OUTPUT_COLUMNS, REQUIRED_COLUMNS,
    RULES_VERSION, review_row, spreadsheet_safe, parse_aware,
)

OUTPUT_LIMIT = 2_000_000
MANIFEST_LIMIT = 65_536
ATTESTATION_LIMIT = 65_536
ATTESTATION_VERSION = "garcar-review-integrity-v1"
KEY_ENV = "GARCAR_REVIEW_ATTESTATION_KEY"


class ReleaseGateError(ValueError):
    """File integrity, source contract or attestation could not be established."""


def _private_read(path: Path, limit: int) -> bytes:
    """Open without following symlinks and read a stable private regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ReleaseGateError("source must be a regular file")
            if os.name == "posix" and (before.st_mode & 0o077):
                raise ReleaseGateError("source permissions must restrict group and other users")
            if before.st_size > limit:
                raise ReleaseGateError("source exceeds size limit")
            raw = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
            if (len(raw) > limit or len(raw) != before.st_size
                    or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns):
                raise ReleaseGateError("source changed during verification or exceeds size limit")
            return raw
    except OSError as exc:
        raise ReleaseGateError("file cannot be read safely") from exc


def _csv_rows(raw: bytes, *, output: bool) -> tuple[list[str], list[dict[str, str]]]:
    try:
        stream = io.StringIO(raw.decode("utf-8" if output else "utf-8-sig"), newline="")
        reader = csv.DictReader(stream, strict=True)
        columns = reader.fieldnames or []
        if not columns or any(not c for c in columns) or len(columns) != len(set(columns)):
            raise ReleaseGateError("duplicate or blank CSV headers")
        if output:
            if columns != OUTPUT_COLUMNS:
                raise ReleaseGateError("review CSV columns differ from the approved contract")
        elif not REQUIRED_COLUMNS.issubset(columns):
            raise ReleaseGateError("source CSV missing required headers")
        records = list(reader)
        if not 1 <= len(records) <= MAX_ROWS or any(None in row for row in records):
            raise ReleaseGateError("source or result row count/shape invalid")
        ids = [str(row.get("lead_id") or "").strip() for row in records] if not output else []
        if not output and (not all(ids) or len(ids) != len(set(ids))):
            raise ReleaseGateError("source lead IDs missing or duplicated")
        return columns, records
    except (UnicodeError, csv.Error) as exc:
        raise ReleaseGateError("CSV decoding or structure invalid") from exc


def _strict_json(raw: bytes) -> dict:
    """Reject ambiguous duplicate keys and non-standard JSON constants."""
    def pairs_unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ReleaseGateError("duplicate JSON key")
            value[key] = item
        return value

    def reject_constant(value):
        raise ReleaseGateError("nonstandard JSON numeric constant")

    try:
        return json.loads(raw, object_pairs_hook=pairs_unique,
                          parse_constant=reject_constant)
    except ReleaseGateError:
        raise
    except (UnicodeError, ValueError) as exc:
        raise ReleaseGateError("invalid JSON document") from exc


def verify_review(source_csv: Path, review_csv: Path, manifest_json: Path) -> dict:
    """Recompute every row; validate original manifest and every output byte."""
    raw_input = _private_read(Path(source_csv), MAX_INPUT_BYTES)
    raw_output = _private_read(Path(review_csv), OUTPUT_LIMIT)
    raw_manifest = _private_read(Path(manifest_json), MANIFEST_LIMIT)
    manifest = _strict_json(raw_manifest)
    if not isinstance(manifest, dict) or manifest.get("rules_version") != RULES_VERSION:
        raise ReleaseGateError("review rules version mismatch")
    if not isinstance(manifest.get("as_of_utc"), str):
        raise ReleaseGateError("review timestamp missing or invalid")
    as_of = parse_aware(manifest["as_of_utc"], "as_of_utc")
    if as_of is None or as_of.astimezone(timezone.utc).isoformat() != manifest["as_of_utc"]:
        raise ReleaseGateError("review timestamp must be canonical UTC")
    source_columns, source_rows = _csv_rows(raw_input, output=False)
    _csv_rows(raw_output, output=True)
    reviewed = [review_row(row, set(source_columns), as_of) for row in source_rows]
    priority = {"P1": 0, "P2": 1, "P3": 2, "VERIFY_DATA": 3, "NONE": 4}
    reviewed.sort(key=lambda row: priority[row["review_priority"]])
    expected_buf = io.StringIO(newline="")
    writer = csv.DictWriter(expected_buf, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in reviewed:
        writer.writerow({col: spreadsheet_safe(row[col]) for col in OUTPUT_COLUMNS})
    expected_output = expected_buf.getvalue().encode("utf-8")
    if not hmac.compare_digest(hashlib.sha256(expected_output).digest(), hashlib.sha256(raw_output).digest()):
        raise ReleaseGateError("output differs from independently recomputed review")
    # A digest alone is insufficient: verify exact bytes after hash comparison.
    if expected_output != raw_output:
        raise ReleaseGateError("review output content changed")
    expected_manifest = {
        "rules_version": RULES_VERSION,
        "as_of_utc": as_of.isoformat(),
        "input_sha256": hashlib.sha256(raw_input).hexdigest(),
        "output_sha256": hashlib.sha256(raw_output).hexdigest(),
        "source_row_count": len(source_rows),
        "output_row_count": len(reviewed),
        "status_counts": dict(Counter(row["verification_status"] for row in reviewed)),
        "no_external_actions": True,
        "interpretation": "Record gaps are not proof a person was never contacted or revenue was lost",
    }
    if manifest != expected_manifest:
        raise ReleaseGateError("source/output manifest mismatch")
    has_unverified = any(row["verification_status"] == "UNVERIFIED" for row in reviewed)
    return {
        "integrity_verified": True,
        "review_rules": RULES_VERSION,
        "row_count": len(reviewed),
        "status_counts": expected_manifest["status_counts"],
        "input_sha256": expected_manifest["input_sha256"],
        "output_sha256": expected_manifest["output_sha256"],
        "manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
        "release_state": "HOLD_FOR_SOURCE_CORRECTION" if has_unverified else "PENDING_HUMAN_QA",
        "payment_verified": False,
        "buyer_authorization_verified": False,
        "delivery_performed": False,
        "production_certified": False,
    }


def _secret() -> bytes:
    secret = os.environ.get(KEY_ENV, "")
    if len(secret.encode("utf-8")) < 32:
        raise ReleaseGateError("review attestation signing key is not configured securely")
    return secret.encode("utf-8")


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def create_attestation(report: dict, filename: Path) -> dict:
    """Sign only integrity evidence; do not sign customer acceptance or payment."""
    key = _secret()
    evidence = {
        "schema": ATTESTATION_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "integrity_verified": report["integrity_verified"],
        "review_rules": report["review_rules"],
        "input_sha256": report["input_sha256"],
        "output_sha256": report["output_sha256"],
        "manifest_sha256": report["manifest_sha256"],
        "row_count": report["row_count"],
        "status_counts": report["status_counts"],
        "release_state": report["release_state"],
        "payment_verified": False,
        "buyer_authorization_verified": False,
        "delivery_performed": False,
        "production_certified": False,
    }
    receipt = {"evidence": evidence, "algorithm": "HMAC-SHA256",
               "signature": hmac.new(key, _canonical(evidence), hashlib.sha256).hexdigest()}
    body = json.dumps(receipt, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    if len(body) > ATTESTATION_LIMIT:
        raise ReleaseGateError("integrity receipt exceeds safe size")
    try:
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise ReleaseGateError("cannot create new private receipt") from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
    except BaseException:
        Path(filename).unlink(missing_ok=True)
        raise
    return receipt


def verify_attestation(report: dict, filename: Path) -> bool:
    receipt_bytes = _private_read(Path(filename), ATTESTATION_LIMIT)
    receipt = _strict_json(receipt_bytes)
    if not isinstance(receipt, dict) or set(receipt) != {"evidence", "algorithm", "signature"}:
        raise ReleaseGateError("attestation document invalid")
    proof = receipt["evidence"]
    if (not isinstance(proof, dict) or proof.get("schema") != ATTESTATION_VERSION
            or receipt["algorithm"] != "HMAC-SHA256" or not isinstance(receipt["signature"], str)):
        raise ReleaseGateError("attestation format invalid")
    expected = hmac.new(_secret(), _canonical(proof), hashlib.sha256).hexdigest()
    if (len(receipt["signature"]) != 64 or any(c not in "0123456789abcdef" for c in receipt["signature"])
            or not hmac.compare_digest(receipt["signature"], expected)):
        raise ReleaseGateError("attestation signature invalid")
    for name in ("integrity_verified", "review_rules", "input_sha256",
                 "output_sha256", "manifest_sha256", "row_count",
                 "status_counts", "release_state", "payment_verified",
                 "buyer_authorization_verified", "delivery_performed", "production_certified"):
        if name not in report or proof.get(name) != report[name]:
            raise ReleaseGateError("attestation disagrees with verified source and output")
    if set(proof) != {"schema", "created_at", "integrity_verified", "review_rules",
                      "input_sha256", "output_sha256", "manifest_sha256", "row_count",
                      "status_counts", "release_state", "payment_verified",
                      "buyer_authorization_verified", "delivery_performed", "production_certified"}:
        raise ReleaseGateError("unexpected attestation fields")
    if not isinstance(proof.get("created_at"), str) or parse_aware(proof["created_at"], "created_at") is None:
        raise ReleaseGateError("missing attestation creation time")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent read-only callback review integrity check")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    option = parser.add_mutually_exclusive_group()
    option.add_argument("--attest", type=Path, help="Create a new private HMAC integrity-only receipt")
    option.add_argument("--check-attestation", type=Path, help="Verify a prior receipt against current files")
    args = parser.parse_args(argv)
    try:
        report = verify_review(args.input, args.output, args.manifest)
        if args.attest:
            create_attestation(report, args.attest)
            report["integrity_receipt_created"] = True
        if args.check_attestation:
            report["integrity_receipt_verified"] = verify_attestation(report, args.check_attestation)
        print(json.dumps(report, sort_keys=True))
        return 0
    except (ReleaseGateError, ValueError, TypeError, AttributeError, OSError) as exc:
        # Do not print filesystem paths, customer fields or file contents.
        msg = str(exc) if isinstance(exc, ReleaseGateError) else "review release check rejected invalid data"
        print(json.dumps({"integrity_verified": False, "delivery_performed": False,
                          "production_certified": False, "error": msg}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
