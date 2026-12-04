"""Internal test fixtures only. No network calls, buyer records, or real charges."""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request,urlopen
from unittest.mock import patch
from portal import store
from portal.server import make_server
from portal.stripe_live import (verify_paid_session,PaymentNotVerified,verify_stripe_signature,
                                live_charge_truth,PRICE_CENTS,PAYMENT_LINK_ID,stripe_get)

SESSION_ID="cs_live_"+"a"*30
INTENT_ID="pi_"+"b"*28
CHARGE_ID="ch_"+"c"*28
BUYER="buyer@example.org"


def provider(path,params=None):
    if path.endswith(SESSION_ID):return {"id":SESSION_ID,"livemode":True,"status":"complete","payment_status":"paid","mode":"payment","amount_total":49700,"currency":"usd","payment_link":PAYMENT_LINK_ID,"customer_details":{"email":BUYER},"payment_intent":INTENT_ID}
    if path.endswith(INTENT_ID):return {"id":INTENT_ID,"livemode":True,"status":"succeeded","amount_received":PRICE_CENTS,"currency":"usd","latest_charge":CHARGE_ID}
    if path.endswith(CHARGE_ID):return {"id":CHARGE_ID,"payment_intent":INTENT_ID,"livemode":True,"paid":True,"captured":True,"status":"succeeded","amount":PRICE_CENTS,"amount_captured":PRICE_CENTS,"currency":"usd","amount_refunded":0,"refunded":False,"disputed":False}
    raise AssertionError(path)

class PaymentContracts(unittest.TestCase):
    def test_verified_payment_requires_three_live_reads(self):
        receipt=verify_paid_session(SESSION_ID,BUYER,fetch=provider)
        self.assertEqual(receipt["charge_id"],CHARGE_ID)

    def test_unpaid_checkout_rejected(self):
        def fake(path,params=None):
            x=provider(path,params).copy()
            if path.endswith(SESSION_ID):x["payment_status"]="unpaid"
            return x
        with self.assertRaises(PaymentNotVerified):verify_paid_session(SESSION_ID,BUYER,fetch=fake)

    def test_wrong_payment_link_rejected(self):
        def fake(path,params=None):
            x=provider(path,params).copy()
            if path.endswith(SESSION_ID):x["payment_link"]="plink_other"
            return x
        with self.assertRaises(PaymentNotVerified):verify_paid_session(SESSION_ID,BUYER,fetch=fake)

    def test_refunded_charge_rejected(self):
        def fake(path,params=None):
            x=provider(path,params).copy()
            if path.endswith(CHARGE_ID):x["amount_refunded"]=49700;x["refunded"]=True
            return x
        with self.assertRaises(PaymentNotVerified):verify_paid_session(SESSION_ID,BUYER,fetch=fake)

    def test_email_mismatch_rejected(self):
        with self.assertRaises(PaymentNotVerified):verify_paid_session(SESSION_ID,"other@example.org",fetch=provider)

    def test_testmode_session_rejected(self):
        with self.assertRaises(PaymentNotVerified):verify_paid_session("cs_test_1234567890123456",BUYER,fetch=provider)

    def test_disputed_charge_rejected(self):
        def fake(path,params=None):
            x=provider(path,params).copy()
            if path.endswith(CHARGE_ID):x["disputed"]=True
            return x
        with self.assertRaises(PaymentNotVerified):verify_paid_session(SESSION_ID,BUYER,fetch=fake)

    def test_no_credentials_fails_closed(self):
        with patch.dict(os.environ,{"GARCAR_STRIPE_READ_KEY":""}):
            with self.assertRaises(PaymentNotVerified):stripe_get("/v1/charges")

    def test_signature_accepts_valid_and_rejects_tamper(self):
        secret="whsec_"+"d"*40
        t=1796000000
        payload=b'{"id":"evt_abcdefgh12345678"}'
        sig=hmac.new(secret.encode(),str(t).encode()+b"."+payload,hashlib.sha256).hexdigest()
        header=f"t={t},v1={sig}"
        self.assertTrue(verify_stripe_signature(payload,header,secret,now_unix=t))
        with self.assertRaises(PaymentNotVerified):verify_stripe_signature(payload+b"x",header,secret,now_unix=t)
        with self.assertRaises(PaymentNotVerified):verify_stripe_signature(payload,header,secret,now_unix=t+301)

    def test_truth_does_not_invent_unavailable_charges(self):
        def fake(path,params):return {"has_more":False,"data":[{"livemode":True,"currency":"usd","paid":False,"captured":False,"status":"failed","amount":49700,"amount_refunded":0}]}
        x=live_charge_truth(fetch=fake)
        self.assertEqual(x["captured_less_refunds_cents"],0)
        self.assertEqual(x["failed_or_uncaptured_charges"],1)

    def test_incomplete_pagination_fails_closed(self):
        def fake(path,params):return {"has_more":True,"data":[]}
        with self.assertRaises(PaymentNotVerified):live_charge_truth(fetch=fake)

class StripeAccountingContracts(unittest.TestCase):
    def charge(self, **updates):
        result = provider('/v1/charges/' + CHARGE_ID)
        result.update(updates)
        return result

    def truth(self, *charges):
        return live_charge_truth(fetch=lambda path, params: {"data": list(charges), "has_more": False})

    def verify_charge(self, charge):
        return verify_paid_session(SESSION_ID, BUYER, fetch=lambda path, params: charge if path.endswith(CHARGE_ID) else provider(path, params))

    def test_partial_capture_report_uses_actual_cents(self):
        result = self.truth(self.charge(amount_captured=20000, amount_refunded=1500))
        self.assertEqual(result["gross_captured_cents"], 20000)
        self.assertEqual(result["refunds_cents"], 1500)
        self.assertEqual(result["captured_less_refunds_cents"], 18500)

    def test_full_capture_report(self):
        result = self.truth(self.charge())
        self.assertEqual(result["gross_captured_cents"], PRICE_CENTS)
        self.assertEqual(result["captured_less_refunds_cents"], PRICE_CENTS)

    def test_full_refund_of_partial_capture(self):
        result = self.truth(self.charge(amount_captured=10000, amount_refunded=10000, refunded=True))
        self.assertEqual(result["captured_less_refunds_cents"], 0)

    def test_sums_multiple_captures(self):
        result = self.truth(self.charge(), self.charge(id='ch_'+'d'*28, amount_captured=10000, amount_refunded=2000))
        self.assertEqual(result["gross_captured_cents"], PRICE_CENTS+10000)
        self.assertEqual(result["captured_less_refunds_cents"], PRICE_CENTS+8000)

    def test_missing_amount_fields_fail_closed(self):
        for field in ("amount", "amount_captured", "amount_refunded"):
            with self.subTest(field=field):
                charge = self.charge(); del charge[field]
                with self.assertRaises(PaymentNotVerified): self.truth(charge)
                with self.assertRaises(PaymentNotVerified): self.verify_charge(charge)

    def test_non_integer_amounts_fail_closed(self):
        for field in ("amount", "amount_captured", "amount_refunded"):
            for invalid in (True, False, 100.0, "100", None, [], {}):
                with self.subTest(field=field, invalid=invalid):
                    charge = self.charge(**{field: invalid})
                    with self.assertRaises(PaymentNotVerified): self.truth(charge)
                    with self.assertRaises(PaymentNotVerified): self.verify_charge(charge)

    def test_inconsistent_amount_bounds_fail_closed(self):
        for changes in ({"amount":-1}, {"amount_captured":-1}, {"amount_refunded":-1}, {"amount_captured":PRICE_CENTS+1}, {"amount_captured":100, "amount_refunded":101}):
            with self.subTest(changes=changes):
                with self.assertRaises(PaymentNotVerified): self.truth(self.charge(**changes))
                with self.assertRaises(PaymentNotVerified): self.verify_charge(self.charge(**changes))

    def test_zero_successful_capture_rejected(self):
        with self.assertRaises(PaymentNotVerified): self.truth(self.charge(amount_captured=0))

    def test_partial_capture_cannot_authorize_fulfillment(self):
        with self.assertRaises(PaymentNotVerified): self.verify_charge(self.charge(amount_captured=20000))

    def test_full_capture_can_authorize_fulfillment(self):
        self.assertEqual(self.verify_charge(self.charge())["amount_cents"], PRICE_CENTS)

    def test_non_integer_checkout_and_intent_amounts_rejected(self):
        for suffix, field in ((SESSION_ID,"amount_total"),(INTENT_ID,"amount_received")):
            with self.subTest(field=field):
                def fake(path, params):
                    value=provider(path, params)
                    if path.endswith(suffix): value[field]=float(PRICE_CENTS)
                    return value
                with self.assertRaises(PaymentNotVerified): verify_paid_session(SESSION_ID,BUYER,fetch=fake)

    def test_invalid_keys_rejected_before_transport(self):
        for key in ("", "sk_live_"+"x"*32, "rk_test_"+"x"*32, "sk_test_"+"x"*32, "rk_live_short", "rk_live_"+"x"*32+"\n", "rk_live_"+"x"*32+" ", "rk_live_"+"é"*32, "rk_live_"+"x"*513):
            with self.subTest(kind=key[:8]), patch.dict(os.environ,{"GARCAR_STRIPE_READ_KEY":key}), patch("portal.stripe_live.build_opener") as opener:
                with self.assertRaises(PaymentNotVerified): stripe_get("/v1/charges")
                opener.assert_not_called()

    def test_restricted_key_uses_get_only_no_redirects(self):
        from portal.stripe_live import NoRedirects
        with patch.dict(os.environ,{"GARCAR_STRIPE_READ_KEY":"rk_live_"+"x"*32}), patch("portal.stripe_live.build_opener") as opener:
            response=opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value=b'{"data":[],"has_more":false}'
            self.assertEqual(stripe_get("/v1/charges"), {"data":[],"has_more":False})
            req=opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            self.assertEqual(req.full_url,"https://api.stripe.com/v1/charges")
            self.assertIsInstance(opener.call_args.args[0],NoRedirects)
            with self.assertRaises(PaymentNotVerified): opener.call_args.args[0].redirect_request(None,None,302,"",{},"https://example.org")


class StoreContracts(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"db.sqlite3"
        self.db=store.connect(self.path)
        self.addCleanup(self.db.close)
        self.order=store.create_order(self.db,company="ABC",contact_name="Buyer",contact_email=BUYER,problem="Callback review")
        self.receipt={"session_id":SESSION_ID,"intent_id":INTENT_ID,"charge_id":CHARGE_ID}

    def test_cannot_review_before_verified_payment_and_buyer_permission(self):
        with self.assertRaises(ValueError):store.mark_authorized(self.db,self.order)
        with self.assertRaises(ValueError):store.mark_review_ready(self.db,self.order,"a"*64,"b"*64,"/safe/report")
        store.mark_paid(self.db,self.order,self.receipt)
        with self.assertRaises(ValueError):store.mark_review_ready(self.db,self.order,"a"*64,"b"*64,"/safe/report")
        store.mark_authorized(self.db,self.order)
        store.mark_review_ready(self.db,self.order,"a"*64,"b"*64,"/safe/report")
        self.assertEqual(store.get_order(self.db,self.order)["state"],"review_ready")

    def test_cannot_double_claim_one_charge(self):
        store.mark_paid(self.db,self.order,self.receipt)
        other=store.create_order(self.db,company="XYZ",contact_name="Buyer",contact_email=BUYER,problem="Callback review")
        with self.assertRaises(ValueError):store.mark_paid(self.db,other,self.receipt)

    def test_idempotent_repeat_for_same_order(self):
        first=store.mark_paid(self.db,self.order,self.receipt)
        again=store.mark_paid(self.db,self.order,self.receipt)
        self.assertEqual(first,again)
        with self.assertRaises(ValueError):store.mark_paid(self.db,self.order,{"session_id":SESSION_ID,"intent_id":INTENT_ID,"charge_id":"ch_"+"d"*28})

    def test_cannot_deliver_early(self):
        with self.assertRaises(ValueError):store.mark_delivered(self.db,self.order,"secure-receipt")

    def test_webhook_event_dedupe(self):
        self.assertTrue(store.record_webhook(self.db,"evt_abcdefgh12345678","checkout.session.completed",SESSION_ID))
        self.assertFalse(store.record_webhook(self.db,"evt_abcdefgh12345678","checkout.session.completed",SESSION_ID))

class WebContracts(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.secret=secrets.token_hex(32)
        self.server=make_server(str(Path(temp.name)/"db.sqlite3"),self.secret,"127.0.0.1",0)
        thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(lambda:(self.server.shutdown(),self.server.server_close(),thread.join(3)))
        self.base=f"http://127.0.0.1:{self.server.server_port}"

    def call(self,path,method="GET",payload=None,token=None):
        headers={}
        if token:headers["Authorization"]="Bearer "+token
        if payload is not None:headers["Content-Type"]="application/json"
        req=Request(self.base+path,method=method,headers=headers,data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with urlopen(req,timeout=3) as response:return response.status,json.loads(response.read())
        except HTTPError as exc:return exc.code,json.loads(exc.read())

    def test_public_health_not_payment_proof(self):
        status,r=self.call("/health")
        self.assertEqual(status,200)
        self.assertFalse(r["payment_verified"])

    def test_admin_requires_token(self):
        self.assertEqual(self.call("/api/admin/orders")[0],401)
        self.assertEqual(self.call("/api/admin/orders",token="A"*32)[0],401)
        self.assertEqual(self.call("/api/admin/orders",token=self.secret)[0],200)

    def test_intake_and_denied_early_authorization(self):
        body={"company":"Acme LLC","contact_name":"Buyer Test","contact_email":BUYER,"problem":"Follow-up is unclear","consent":True,"website":""}
        status,r=self.call("/api/intake",method="POST",payload=body)
        self.assertEqual(status,201)
        self.assertRegex(r["order_id"],r"^GC-[A-F0-9]{24}$")
        status,r=self.call("/api/admin/authorize",method="POST",token=self.secret,payload={"order_id":r["order_id"],"confirm":True})
        self.assertEqual(status,409)

    def test_intake_rejects_no_consent(self):
        body={"company":"Acme LLC","contact_name":"Buyer Test","contact_email":BUYER,"problem":"Follow-up is unclear","consent":False,"website":""}
        self.assertEqual(self.call("/api/intake",method="POST",payload=body)[0],400)

    def test_forged_webhook_not_recorded(self):
        req=Request(self.base+"/api/stripe/webhook",data=b"{}",method="POST",headers={"Stripe-Signature":"t=123,v1=bad"})
        with self.assertRaises(HTTPError) as exc:urlopen(req,timeout=3)
        self.assertEqual(exc.exception.code,400)
        with store.connect(self.server.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0],0)

    def test_operator_lifecycle_payment_authorization_and_delivery(self):
        body={"company":"Acme LLC","contact_name":"Buyer Test","contact_email":BUYER,"problem":"Follow-up is unclear","consent":True,"website":""}
        order=self.call("/api/intake",method="POST",payload=body)[1]["order_id"]
        receipt={"session_id":SESSION_ID,"intent_id":INTENT_ID,"charge_id":CHARGE_ID,"amount_cents":PRICE_CENTS,"livemode":True}
        with patch("portal.server.verify_paid_session",return_value=receipt) as provider_verify:
            status,result=self.call("/api/admin/verify",method="POST",token=self.secret,payload={"order_id":order,"session_id":SESSION_ID})
            self.assertEqual(status,200)
            self.assertTrue(result["verified"])
            self.assertEqual(provider_verify.call_count,1)
            status,_=self.call("/api/admin/authorize",method="POST",token=self.secret,payload={"order_id":order,"confirm":True})
            self.assertEqual(status,200)
            output=Path(self.server.db_path).parent / "review.csv"
            output.write_bytes(b"lead_id,review_priority\ninternal-1,UNVERIFIED\n")
            source_hash="a"*64
            result_hash=hashlib.sha256(output.read_bytes()).hexdigest()
            Path(str(output)+".manifest.json").write_text(json.dumps({"input_sha256":source_hash,"output_sha256":result_hash}))
            with store.connect(self.server.db_path) as db:
                store.mark_review_ready(db,order,source_hash,result_hash,output)
            status,result=self.call("/api/admin/deliver",method="POST",token=self.secret,payload={"order_id":order,"reference":"buyer-ack-123","confirm_qa_and_delivery":True})
            self.assertEqual(status,200)
            self.assertTrue(result["delivery_recorded"])
            self.assertFalse(result["external_message_sent"])
            self.assertEqual(provider_verify.call_count,2)
            with store.connect(self.server.db_path) as db:
                self.assertEqual(store.get_order(db,order)["state"],"delivered")

    def test_tampered_review_blocks_delivery(self):
        body={"company":"Acme LLC","contact_name":"Buyer Test","contact_email":BUYER,"problem":"Follow-up is unclear","consent":True,"website":""}
        order=self.call("/api/intake",method="POST",payload=body)[1]["order_id"]
        output=Path(self.server.db_path).parent / "review.csv"
        output.write_bytes(b"before")
        good_hash=hashlib.sha256(output.read_bytes()).hexdigest()
        with store.connect(self.server.db_path) as db:
            store.mark_paid(db,order,{"session_id":SESSION_ID,"intent_id":INTENT_ID,"charge_id":CHARGE_ID})
            store.mark_authorized(db,order)
            store.mark_review_ready(db,order,"a"*64,good_hash,output)
        output.write_bytes(b"tampered")
        status,result=self.call("/api/admin/deliver",method="POST",token=self.secret,payload={"order_id":order,"reference":"buyer-ack-123","confirm_qa_and_delivery":True})
        self.assertEqual(status,409)
        self.assertEqual(result["error"],"operation_requirements_not_met")

    def test_public_bind_requires_explicit_flags(self):
        with patch.dict(os.environ, {"GARCAR_ALLOW_PUBLIC_BIND":"0","GARCAR_TLS_EDGE_CONFIRMED":"0"}):
            with self.assertRaises(ValueError):make_server(self.server.db_path,self.secret,"0.0.0.0",0)

if __name__=="__main__":unittest.main()