"""Contract and tamper tests for independent callback-review release evidence.

Uses only internal fixtures. No real customer information, network or payment.
"""
from __future__ import annotations

from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fulfillment.callback_review import review_csv
from fulfillment.review_release_gate import (
    ReleaseGateError, create_attestation, main, verify_attestation, verify_review,
)

WHEN = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
KEY = "test-key-for-isolated-internal-fixtures-only-123"


class ReviewReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        folder = Path(self.sandbox.name)
        self.src = folder / "buyer.csv"
        self.review = folder / "review.csv"
        self.manifest = folder / "review.csv.manifest.json"
        self.receipt = folder / "integrity-receipt.json"
        self.make_source()
        review_csv(self.src, self.review, WHEN)

    def make_source(self, *, lead_id="fixture-1", activity=True):
        fields = ["lead_id", "inquiry_at"]
        if activity:
            fields += ["first_contact_at", "followup_due_at", "followup_completed_at", "assigned_owner"]
        with self.src.open("w", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=fields)
            writer.writeheader()
            row = {"lead_id": lead_id, "inquiry_at": "2026-11-20T10:00:00Z"}
            if activity:
                row.update({"first_contact_at": "2026-11-20T11:00:00Z",
                            "followup_due_at": "2026-11-21T09:00:00Z",
                            "followup_completed_at": "",
                            "assigned_owner": "Internal Fixture"})
            writer.writerow(row)
        os.chmod(self.src, 0o600)

    def test_independent_integrity_recompute_passes_without_claiming_payment(self):
        report = verify_review(self.src, self.review, self.manifest)
        self.assertTrue(report["integrity_verified"])
        self.assertEqual(report["row_count"], 1)
        self.assertEqual(report["status_counts"], {"RECORD_GAP": 1})
        self.assertEqual(report["release_state"], "PENDING_HUMAN_QA")
        self.assertFalse(report["payment_verified"])
        self.assertFalse(report["buyer_authorization_verified"])
        self.assertFalse(report["delivery_performed"])
        self.assertFalse(report["production_certified"])
        self.assertNotIn("Internal Fixture", json.dumps(report))
        self.assertNotIn("fixture-1", json.dumps(report))

    def test_changes_to_output_are_detected(self):
        raw = self.review.read_bytes()
        self.review.write_bytes(raw.replace(b"OVERDUE_FOLLOWUP_RECORDED", b"NO_RULE_TRIGGERED"))
        with self.assertRaisesRegex(ReleaseGateError, "output"):
            verify_review(self.src, self.review, self.manifest)

    def test_changes_to_source_are_detected(self):
        self.src.write_bytes(self.src.read_bytes().replace(b"fixture-1", b"fixture-2"))
        with self.assertRaises(ReleaseGateError):
            verify_review(self.src, self.review, self.manifest)

    def test_forged_manifest_rejected(self):
        data = json.loads(self.manifest.read_text())
        data["output_sha256"] = "0" * 64
        self.manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ReleaseGateError, "manifest"):
            verify_review(self.src, self.review, self.manifest)

    def test_duplicate_manifest_keys_are_rejected(self):
        data = self.manifest.read_text()
        self.manifest.write_text(data.replace('"rules_version":', '"rules_version": "callback-review-v1", "rules_version":', 1))
        with self.assertRaisesRegex(ReleaseGateError, "duplicate JSON key"):
            verify_review(self.src, self.review, self.manifest)

    def test_invalid_manifest_timestamp_type_fails_closed(self):
        data = json.loads(self.manifest.read_text())
        data["as_of_utc"] = None
        self.manifest.write_text(json.dumps(data))
        with self.assertRaises(ReleaseGateError):
            verify_review(self.src, self.review, self.manifest)

    def test_nonstandard_manifest_number_is_rejected(self):
        data = self.manifest.read_text()
        self.manifest.write_text(data.replace('"source_row_count": 1', '"source_row_count": NaN', 1))
        with self.assertRaisesRegex(ReleaseGateError, "nonstandard"):
            verify_review(self.src, self.review, self.manifest)

    def test_unverified_activity_is_held_not_called_ready(self):
        self.review.unlink()
        self.manifest.unlink()
        self.make_source(activity=False)
        review_csv(self.src, self.review, WHEN)
        report = verify_review(self.src, self.review, self.manifest)
        self.assertEqual(report["release_state"], "HOLD_FOR_SOURCE_CORRECTION")
        self.assertEqual(report["status_counts"], {"UNVERIFIED": 1})

    def test_spreadsheet_formula_escaping_survives_review(self):
        self.review.unlink()
        self.manifest.unlink()
        self.make_source(lead_id="=1+2")
        review_csv(self.src, self.review, WHEN)
        self.assertTrue(verify_review(self.src, self.review, self.manifest)["integrity_verified"])
        self.assertIn("'=1+2", self.review.read_text())

    @unittest.skipUnless(os.name == "posix", "POSIX file mode checks")
    def test_insecure_output_permissions_rejected(self):
        os.chmod(self.review, 0o644)
        with self.assertRaisesRegex(ReleaseGateError, "permissions"):
            verify_review(self.src, self.review, self.manifest)

    @unittest.skipUnless(os.name == "posix", "POSIX symlink protection")
    def test_symlink_output_rejected(self):
        linked = self.review.with_suffix(".linked.csv")
        linked.symlink_to(self.review)
        with self.assertRaises(ReleaseGateError):
            verify_review(self.src, linked, self.manifest)

    def test_signed_receipt_round_trip_and_wrong_key(self):
        report = verify_review(self.src, self.review, self.manifest)
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": KEY}):
            receipt = create_attestation(report, self.receipt)
            self.assertEqual(receipt["algorithm"], "HMAC-SHA256")
            self.assertTrue(verify_attestation(report, self.receipt))
            with self.assertRaisesRegex(ReleaseGateError, "cannot create"):
                create_attestation(report, self.receipt)
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": "different-" + KEY}):
            with self.assertRaisesRegex(ReleaseGateError, "signature"):
                verify_attestation(report, self.receipt)

    def test_receipt_cannot_claim_payment_or_delivery(self):
        report = verify_review(self.src, self.review, self.manifest)
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": KEY}):
            create_attestation(report, self.receipt)
            tamper = json.loads(self.receipt.read_text())
            tamper["evidence"]["payment_verified"] = True
            self.receipt.write_text(json.dumps(tamper))
            with self.assertRaisesRegex(ReleaseGateError, "signature"):
                verify_attestation(report, self.receipt)

    def test_receipt_rejected_after_valid_output_changes(self):
        report = verify_review(self.src, self.review, self.manifest)
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": KEY}):
            create_attestation(report, self.receipt)
            self.manifest.write_text(self.manifest.read_text() + "\n")
            changed = verify_review(self.src, self.review, self.manifest)
            with self.assertRaisesRegex(ReleaseGateError, "disagrees"):
                verify_attestation(changed, self.receipt)

    def test_cli_does_not_expose_customer_identifiers(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--input", str(self.src), "--output", str(self.review),
                         "--manifest", str(self.manifest)])
        self.assertEqual(code, 0)
        self.assertNotIn("fixture-1", buf.getvalue())
        self.assertNotIn(str(self.src), buf.getvalue())
        self.assertFalse(self.receipt.exists())

    def test_cli_fails_closed_without_signing_secret(self):
        err = io.StringIO()
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": ""}):
            with redirect_stderr(err):
                code = main(["--input", str(self.src), "--output", str(self.review),
                             "--manifest", str(self.manifest), "--attest", str(self.receipt)])
        self.assertEqual(code, 1)
        self.assertFalse(self.receipt.exists())
        self.assertNotIn(str(self.src), err.getvalue())

    def test_cli_sign_and_check_attestation(self):
        with patch.dict(os.environ, {"GARCAR_REVIEW_ATTESTATION_KEY": KEY}):
            with redirect_stdout(io.StringIO()) as first:
                code = main(["--input", str(self.src), "--output", str(self.review),
                             "--manifest", str(self.manifest), "--attest", str(self.receipt)])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(first.getvalue())["integrity_receipt_created"])
            with redirect_stdout(io.StringIO()) as second:
                code = main(["--input", str(self.src), "--output", str(self.review),
                             "--manifest", str(self.manifest),
                             "--check-attestation", str(self.receipt)])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(second.getvalue())["integrity_receipt_verified"])


if __name__ == "__main__":
    unittest.main()
