"""Isolated deterministic contract tests. No Stripe network, customer PII, or money movement."""
from contextlib import redirect_stderr
import io
import json
import unittest
from unittest.mock import patch
from fulfillment.stripe_paid_gate import GateError, fetch_stripe, retrieve_and_verify, verify_order, post_to_staging, main


def fixture():
    session = {"id": "cs_live_ONLYFIXTURE00000", "livemode": True, "mode": "payment", "status": "complete",
               "payment_status": "paid", "payment_link": "plink_1UEcv4FKGbk21LK57hRic0dR",
               "amount_total": 49700, "currency": "usd", "payment_intent": "pi_FAKE00000000",
               "created": 1795900000, "customer_details": {"email": "buyer@example.invalid"}}
    intent = {"id": "pi_FAKE00000000", "livemode": True, "status": "succeeded",
              "currency": "usd", "amount_received": 49700, "latest_charge": "ch_FIXTURE0000"}
    items = {"has_more": False, "data": [{"price": {"id": "price_1UEcuyFKGbk21LK5mqhbKQWZ"},
                                            "quantity": 1, "amount_total": 49700}]}
    refunds = {"has_more": False, "data": []}
    charge = {"id": "ch_FIXTURE0000", "payment_intent": intent["id"], "object": "charge", "livemode": True,
              "status": "succeeded", "paid": True, "captured": True, "amount_captured": 49700,
              "amount": 49700, "currency": "usd", "disputed": False, "refunded": False, "amount_refunded": 0}
    return session, intent, items, refunds, charge


class VerifyOrderTests(unittest.TestCase):
    def test_accepts_only_matching_paid_review(self):
        msg = verify_order(*fixture())
        self.assertEqual(msg["amount_minor"], 49700)
        self.assertEqual(msg["sku"], "MLS-497")
        self.assertEqual(msg["payment_reference"], "pi_FAKE00000000")
        self.assertIsNone(msg["fulfill_hours"])

    def test_rejects_pending_checkout(self):
        a = list(fixture()); a[0]["payment_status"] = "unpaid"
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_fake_link_even_if_price_matches(self):
        a = list(fixture()); a[0]["payment_link"] = "plink_not_approved"
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_wrong_amount(self):
        a = list(fixture()); a[1]["amount_received"] = 45000
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_refunded_orders(self):
        a = list(fixture()); a[3]["data"] = [{"id": "re_fake"}]
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_wrong_line_item(self):
        a = list(fixture()); a[2]["data"][0]["price"]["id"] = "price_other"
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_uncertain_paging(self):
        a = list(fixture()); a[3]["has_more"] = True
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_no_buyer_receipt_email(self):
        a = list(fixture()); a[0]["customer_details"]["email"] = ""
        with self.assertRaises(GateError): verify_order(*a)

    def test_rejects_test_mode(self):
        a = list(fixture()); a[0]["livemode"] = False
        with self.assertRaises(GateError): verify_order(*a)

    @patch("fulfillment.stripe_paid_gate._json_http")
    def test_post_is_one_staging_request_with_idempotency(self, http):
        msg = verify_order(*fixture())
        http.return_value = {"accepted": True, "payment_reference": msg["payment_reference"],
                             "processing_status": "RECEIVED_UNFULFILLED", "duplicate": False}
        result = post_to_staging(msg, "a" * 40)
        self.assertTrue(result["accepted"])
        args, kwargs = http.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(args[1], "https://garcar-sales-fulfillment-api-staging.up.railway.app/v1/fulfillment")
        self.assertEqual(args[2]["Idempotency-Key"], "pi_FAKE00000000")

    @patch("fulfillment.stripe_paid_gate.retrieve_and_verify")
    @patch("fulfillment.stripe_paid_gate.post_to_staging")
    def test_default_is_read_only(self, send, verify):
        verify.return_value = verify_order(*fixture())
        with patch("builtins.print"):
            rc = main(["--session", "cs_live_ONLYFIXTURE00000"])
        self.assertEqual(rc, 0)
        send.assert_not_called()

    @patch("fulfillment.stripe_paid_gate._json_http")
    def test_receiver_rejects_missing_payment_confirmation(self, http):
        msg = verify_order(*fixture())
        http.return_value = {"accepted": True, "payment_reference": "pi_other",
                             "processing_status": "RECEIVED_UNFULFILLED"}
        with self.assertRaises(GateError): post_to_staging(msg, "a" * 40)

    def test_requires_matching_captured_unreversed_charge(self):
        for field, bad in (("id", "ch_OTHER00000"), ("payment_intent", "pi_OTHER00000"),
                           ("object", "refund"), ("livemode", False), ("status", "pending"),
                           ("paid", False), ("captured", False), ("amount_captured", 49000),
                           ("amount", 49999), ("currency", "cad"), ("disputed", True),
                           ("refunded", None), ("amount_refunded", 200), ("amount_refunded", False)):
            with self.subTest(field=field, value=bad):
                order = fixture()
                order[-1][field] = bad
                with self.assertRaises(GateError):
                    verify_order(*order)
        for field in fixture()[-1]:
            with self.subTest(missing=field):
                order = fixture()
                del order[-1][field]
                with self.assertRaises(GateError):
                    verify_order(*order)

    @patch("fulfillment.stripe_paid_gate.fetch_stripe")
    def test_reads_charge_from_matching_session(self, fetch):
        records = fixture()
        fetch.side_effect = records
        self.assertEqual(retrieve_and_verify(records[0]["id"], "unused")["sku"], "MLS-497")
        self.assertEqual(fetch.call_args.args[0], "/charges/" + records[1]["latest_charge"])

    @patch("fulfillment.stripe_paid_gate.fetch_stripe")
    def test_rejects_wrong_session_before_following_references(self, fetch):
        fetch.return_value = fixture()[0]
        with self.assertRaises(GateError):
            retrieve_and_verify("cs_live_DIFFERENT00000", "unused")
        fetch.assert_called_once()

    @patch("fulfillment.stripe_paid_gate._json_http")
    def test_restricted_live_key_works_and_test_key_is_rejected(self, http):
        fetch_stripe("/charges/ch_FIXTURE0000", "rk_live_" + "A" * 24)
        self.assertEqual(http.call_args.args[0], "GET")
        with self.assertRaises(GateError):
            fetch_stripe("/charges/ch_FIXTURE0000", "rk_test_" + "A" * 24)
        http.assert_called_once()

    @patch("fulfillment.stripe_paid_gate.retrieve_and_verify")
    @patch("fulfillment.stripe_paid_gate._json_http")
    def test_uncertain_post_preserves_payment_verdict(self, http, verify):
        verify.return_value = verify_order(*fixture())
        for reply in (GateError("upstream request failed"), {"accepted": True}):
            with self.subTest(reply=reply), redirect_stderr(io.StringIO()) as err, patch.dict(
                    "os.environ", {"FULFILLMENT_WEBHOOK_TOKEN": "A" * 32}):
                http.side_effect = reply if isinstance(reply, Exception) else None
                http.return_value = reply
                self.assertEqual(main(["--session", fixture()[0]["id"], "--post"]), 1)
                report = json.loads(err.getvalue())
                self.assertTrue(report["verified_paid"])
                self.assertIsNone(report["recorded_in_staging"])
                self.assertFalse(report["delivery_performed"])


if __name__ == "__main__":
    unittest.main()
