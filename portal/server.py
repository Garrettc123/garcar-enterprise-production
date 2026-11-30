"""Small stdlib HTTP application. Never stores card data or sends leads messages."""
from __future__ import annotations
import json
import hashlib
import hmac
import os
import re
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from . import store
from .stripe_live import (PAYMENT_LINK_URL,PRICE_CENTS,PaymentNotVerified,
                          verify_paid_session,verify_stripe_signature,live_charge_truth)

MAX_REQUEST=8192
RATE_LIMIT=10  # per source address, per hour; reverse proxies should add stronger limits
BUCKETS=defaultdict(deque)
BUCKET_LOCK=threading.Lock()

HTML=r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Garcar | Callback Review</title><style>
:root{font-family:system-ui,-apple-system,sans-serif;color-scheme:dark;background:#0b1220;color:#eaf0fa}*{box-sizing:border-box}body{margin:0}main{max-width:830px;margin:auto;padding:36px 20px 70px}.tag{color:#78d7df;letter-spacing:.12em;text-transform:uppercase;font-size:.8rem}h1{font-size:clamp(2.2rem,6vw,3.8rem);line-height:1.08;letter-spacing:-.04em;margin:15px 0 20px}p{line-height:1.65;color:#bac9dd}section{border:1px solid #2e4059;background:#111d2f;border-radius:16px;padding:24px;margin:26px 0}h2{font-size:1.4rem;margin:0 0 14px}label{display:block;font-weight:600;margin:16px 0 7px}input,textarea{font:inherit;color:#f2f5ff;background:#0c1421;border:1px solid #526480;border-radius:9px;width:100%;padding:13px}textarea{min-height:95px}button,.cta{font:inherit;display:inline-block;color:#061018;background:#72d6ce;padding:14px 18px;border:0;border-radius:10px;font-weight:750;text-decoration:none;cursor:pointer;margin-top:16px}.cta{margin:0 0 12px}button:disabled{opacity:.65}small{color:#b1c1d3}#result{white-space:pre-wrap;overflow-wrap:anywhere}footer{font-size:.85rem;color:#8195af;margin-top:30px}.price{font-size:2.1rem;font-weight:800;color:#fff}
</style></head><body><main><div class="tag">GARCAR ENTERPRISE LLC · LEAD RESPONSE</div><h1>Find the leads that need a real follow-up.</h1><p>We inspect one export you already own and return an evidence-based callback priority sheet. No CRM migration, bulk texting, or invented conversion claims.</p><section><h2>$497 · One-time Lead Follow-Up Review</h2><div class="price">$497</div><p>Up to 50 source rows on the current verified production review engine. 48-hour target after payment <strong>and</strong> receipt of a usable authorized export. You control all customer contact.</p><a class="cta" href="''' + PAYMENT_LINK_URL + r'''" rel="noopener noreferrer">Pay securely with Stripe</a><p><small>Payment is handled by Stripe. Paying alone does not upload your CRM data. Complete the intake below using the same email as checkout so the operator can match your purchase.</small></p></section><section><h2>Request your review</h2><form id="intake"><label for="company">Company or team</label><input id="company" required minlength="2" maxlength="160" autocomplete="organization"><label for="name">Your name</label><input id="name" required minlength="2" maxlength="160" autocomplete="name"><label for="email">Email used at Stripe checkout</label><input id="email" required type="email" maxlength="254" autocomplete="email"><label for="problem">What follow-up problem are you trying to solve?</label><textarea id="problem" required maxlength="1000"></textarea><input id="website" tabindex="-1" autocomplete="off" style="position:absolute;left:-10000px" aria-hidden="true"><label><input type="checkbox" id="consent" required style="width:auto"> I am authorized to request this service for the business and agree that Garcar may use the supplied contact details to respond to my request.</label><button type="submit">Create my intake record</button></form><p id="result" role="status" aria-live="polite"></p><p><small>Do not paste customer names, phone numbers, or full lead lists into this form. We arrange a separate secure transfer after payment and explicit data-processing authorization. No automatic lead outreach.</small></p></section><footer>Findings describe documented export records only; we do not promise appointments or revenue. Contact and data retention requirements are confirmed during onboarding.</footer></main><script>
const f=document.querySelector('#intake'),r=document.querySelector('#result');f.addEventListener('submit',async(e)=>{e.preventDefault();const b=f.querySelector('button');b.disabled=true;r.textContent='Submitting...';try{const resp=await fetch('/api/intake',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({company:document.querySelector('#company').value,contact_name:document.querySelector('#name').value,contact_email:document.querySelector('#email').value,problem:document.querySelector('#problem').value,consent:document.querySelector('#consent').checked,website:document.querySelector('#website').value})});const out=await resp.json();if(!resp.ok)throw new Error(out.error||'Could not save intake.');r.textContent='Intake created: '+out.order_id+'\nKeep this ID. If you have already paid, use the same email and contact Garcar to match your Stripe payment.';f.reset();}catch(e){r.textContent=e.message;}finally{b.disabled=false;}});
</script></body></html>'''

ADMIN_HTML=r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Garcar Operator</title><style>body{font:16px system-ui;margin:0;background:#091322;color:#edf6ff}main{max-width:900px;margin:auto;padding:22px}label{display:block;margin:13px 0}input,button{font:inherit;padding:12px;border-radius:8px}input{background:#122339;color:white;border:1px solid #506783;width:95%;max-width:610px}button{background:#8ddacb;border:0;cursor:pointer;margin:6px 6px 6px 0}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#102136;padding:14px;min-height:80px;border:1px solid #31445b}small{color:#bac4d8}</style></head><body><main><h1>Garcar · Operator console</h1><p>Read-only by default. Token remains in this browser tab and is not written to storage.</p><label for="token">Operator bearer token</label><input id="token" type="password" autocomplete="off"><div><button id="orders">Orders</button><button id="truth">Live Stripe revenue (30 days)</button></div><h2>Confirm Stripe purchase</h2><label>Intake order ID<input id="order"></label><label>Stripe live Checkout Session ID<input id="session"></label><button id="verify">Verify payment</button><h2>Record buyer authorization</h2><p><small>Only after checking the buyer's documented authorization to use and share the export.</small></p><button id="authorize">Record authorization for above order</button><h2>Record completed secure delivery</h2><label>Delivery confirmation reference (no customer PII)<input id="reference"></label><button id="deliver">Mark QA passed and delivery confirmed (rechecks live payment)</button><h2>Results</h2><pre id="out" role="status"></pre><p><small>Never mark delivery before sending the finished review through an approved secure channel. No messages are sent by this dashboard.</small></p></main><script>
const $=s=>document.getElementById(s);async function call(url,method='GET',data){let r=await fetch(url,{method,headers:{Authorization:'Bearer '+$('token').value,...(data?{'Content-Type':'application/json'}:{})},...(data?{body:JSON.stringify(data)}:{})});let j=await r.json();if(!r.ok)throw new Error(j.error||'Request denied');return j}async function run(fn){$('out').textContent='Checking...';try{$('out').textContent=JSON.stringify(await fn(),null,2)}catch(e){$('out').textContent=e.message}}$('orders').onclick=()=>run(()=>call('/api/admin/orders'));$('truth').onclick=()=>run(()=>call('/api/admin/truth'));$('verify').onclick=()=>run(()=>call('/api/admin/verify','POST',{order_id:$('order').value,session_id:$('session').value}));$('authorize').onclick=()=>run(()=>call('/api/admin/authorize','POST',{order_id:$('order').value,confirm:true}));$('deliver').onclick=()=>run(()=>call('/api/admin/deliver','POST',{order_id:$('order').value,reference:$('reference').value,confirm_qa_and_delivery:true}));
</script></body></html>'''


def valid_str(value, limit, min_len=1):
    return isinstance(value,str) and min_len<=len(value.strip())<=limit and "\x00" not in value


def throttle(ip):
    with BUCKET_LOCK:
        t=time.monotonic()
        d=BUCKETS[ip]
        while d and t-d[0]>3600: d.popleft()
        if len(d)>=RATE_LIMIT:return False
        d.append(t);return True

class Handler(BaseHTTPRequestHandler):
    server_version="GarcarPortal/1"
    sys_version=""
    def log_message(self, fmt, *args):
        return  # do not log customer data or bearer tokens

    def reply(self, status, body, typ="application/json; charset=utf-8"):
        payload=(body if isinstance(body,str) else json.dumps(body,ensure_ascii=False,sort_keys=True)).encode()
        self.send_response(status)
        for k,v in (("Content-Type",typ),("Content-Length",str(len(payload))),
                    ("Cache-Control","no-store"),("X-Content-Type-Options","nosniff"),
                    ("X-Frame-Options","DENY"),("Referrer-Policy","no-referrer"),
                    ("Content-Security-Policy","default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")):
            self.send_header(k,v)
        self.end_headers();self.wfile.write(payload)

    def admin(self):
        token=self.server.operator_token
        header=self.headers.get("Authorization","")
        if not token or len(header)>300 or not header.startswith("Bearer ") or not hmac.compare_digest(header[7:],token):
            self.reply(401,{"error":"operator_authorization_required"})
            return False
        return True

    def json_body(self,fields):
        n=self.headers.get("Content-Length","")
        if not n.isdecimal() or not 0<int(n)<=MAX_REQUEST or self.headers.get("Content-Type","").split(";")[0].strip()!="application/json":
            raise ValueError("invalid_body")
        x=json.loads(self.rfile.read(int(n)))
        if not isinstance(x,dict) or set(x)!=fields:
            raise ValueError("unknown_or_missing_fields")
        return x

    def do_GET(self):
        route=urlsplit(self.path).path
        if route=="/health":
            return self.reply(200,{"status":"ok","scope":"intake_and_manual_fulfillment","payment_verified":False})
        if route=="/":return self.reply(200,HTML,"text/html; charset=utf-8")
        if route=="/operator":return self.reply(200,ADMIN_HTML,"text/html; charset=utf-8")
        if not route.startswith("/api/admin/") or not self.admin():return self.reply(404,{"error":"not_found"}) if not route.startswith("/api/admin/") else None
        try:
            with store.connect(self.server.db_path) as db:
                if route=="/api/admin/orders":return self.reply(200,{"orders":store.list_orders(db)})
            if route=="/api/admin/truth":
                return self.reply(200,live_charge_truth(30))
        except PaymentNotVerified:
            return self.reply(503,{"error":"stripe_live_read_unavailable"})
        except (OSError,ValueError):
            return self.reply(503,{"error":"data_unavailable"})
        return self.reply(404,{"error":"not_found"})

    def do_POST(self):
        route=urlsplit(self.path).path
        if route=="/api/intake":
            if not throttle(self.client_address[0]):return self.reply(429,{"error":"rate_limited"})
            try:
                x=self.json_body({"company","contact_name","contact_email","problem","consent","website"})
                if x["website"]:return self.reply(202,{"status":"received"})  # discard bot submissions
                if x["consent"] is not True or not all((valid_str(x["company"],160,2),valid_str(x["contact_name"],160,2),valid_str(x["problem"],1000,8),
                     valid_str(x["contact_email"],254,5),re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",x["contact_email"]) is not None)):
                    raise ValueError("invalid_intake")
                with store.connect(self.server.db_path) as db:
                    order=store.create_order(db, company=x["company"].strip(), contact_name=x["contact_name"].strip(), contact_email=x["contact_email"].strip().casefold(), problem=x["problem"].strip())
                return self.reply(201,{"order_id":order,"status":"intake_saved","payment_link":PAYMENT_LINK_URL,"note":"Payment only becomes verified after a server-side live Stripe read; no automatic messages sent."})
            except (ValueError,TypeError,KeyError,UnicodeDecodeError,json.JSONDecodeError):
                return self.reply(400,{"error":"invalid_intake"})
            except OSError:
                return self.reply(503,{"error":"intake_unavailable"})
        if route=="/api/stripe/webhook":
            length=self.headers.get("Content-Length","")
            if not length.isdecimal() or not 0<int(length)<=65536:return self.reply(413,{"error":"invalid_event_size"})
            payload=self.rfile.read(int(length))
            try:
                verify_stripe_signature(payload,self.headers.get("Stripe-Signature",""),os.getenv("GARCAR_STRIPE_WEBHOOK_SECRET",""))
                event=json.loads(payload)
                if not isinstance(event,dict) or not isinstance(event.get("id"),str) or not re.fullmatch(r"evt_[a-zA-Z0-9]{8,120}",event["id"]) or event.get("livemode") is not True:
                    raise PaymentNotVerified("invalid_event")
                etype=event.get("type","")
                if etype not in ("checkout.session.completed","checkout.session.async_payment_succeeded","charge.refunded","charge.dispute.created"):
                    return self.reply(200,{"received":True,"processed":False})
                obj=(event.get("data") or {}).get("object") or {}
                session_id=obj.get("id") if str(etype).startswith("checkout.") else None
                with store.connect(self.server.db_path) as db:
                    inserted=store.record_webhook(db,event["id"],etype,session_id)
                # Never mark as paid using webhook payload alone; live read is mandatory.
                return self.reply(200,{"received":True,"processed":inserted,"payment_authorized":False})
            except (PaymentNotVerified,KeyError,TypeError,ValueError,json.JSONDecodeError):
                return self.reply(400,{"error":"invalid_stripe_event"})
            except OSError:
                return self.reply(503,{"error":"event_store_unavailable"})
        if not route.startswith("/api/admin/"):
            return self.reply(404,{"error":"not_found"})
        if not self.admin():return
        try:
            if route=="/api/admin/verify":
                x=self.json_body({"order_id","session_id"})
                with store.connect(self.server.db_path) as db:
                    row=store.get_order(db,x["order_id"])
                    if row is None:raise ValueError("unknown_order")
                    receipt=verify_paid_session(x["session_id"],row["contact_email"])
                    result=store.mark_paid(db,x["order_id"],receipt)
                    return self.reply(200,{"verified":True,"order":result,"charge_id":receipt["charge_id"]})
            if route=="/api/admin/authorize":
                x=self.json_body({"order_id","confirm"})
                if x["confirm"] is not True:raise ValueError("explicit_confirmation_required")
                with store.connect(self.server.db_path) as db:store.mark_authorized(db,x["order_id"])
                return self.reply(200,{"authorization_recorded":True,"data_approval_is_operator_attestation":True})
            if route=="/api/admin/deliver":
                x=self.json_body({"order_id","reference","confirm_qa_and_delivery"})
                if x["confirm_qa_and_delivery"] is not True or not valid_str(x["reference"],160):raise ValueError("explicit_confirmation_required")
                with store.connect(self.server.db_path) as db:
                    row=store.get_order(db,x["order_id"])
                    if not row or row["state"]!="review_ready":raise ValueError("review_not_ready")
                    if not row["source_sha256"] or not row["result_sha256"] or not row["output_path"]:
                        raise ValueError("review_artifacts_unverified")
                    output = Path(row["output_path"])
                    manifest_path = Path(str(output) + ".manifest.json")
                    if output.is_symlink() or manifest_path.is_symlink():
                        raise ValueError("review_artifacts_symlink_denied")
                    if hashlib.sha256(output.read_bytes()).hexdigest() != row["result_sha256"]:
                        raise ValueError("review_output_modified")
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if (not isinstance(manifest,dict) or manifest.get("input_sha256") != row["source_sha256"]
                            or manifest.get("output_sha256") != row["result_sha256"]):
                        raise ValueError("review_manifest_modified")
                    # Payment may have been refunded since initial check.
                    verify_paid_session(row["session_id"],row["contact_email"])
                    store.mark_delivered(db,x["order_id"],x["reference"])
                return self.reply(200,{"delivery_recorded":True,"external_message_sent":False})
        except PaymentNotVerified:
            return self.reply(409,{"error":"live_payment_not_verified"})
        except (ValueError,KeyError,TypeError,UnicodeDecodeError,json.JSONDecodeError):
            return self.reply(409,{"error":"operation_requirements_not_met"})
        except OSError:
            return self.reply(503,{"error":"backend_unavailable"})
        return self.reply(404,{"error":"not_found"})


def make_server(db_path,admin_token,host="127.0.0.1",port=8091):
    if not isinstance(admin_token,str) or len(admin_token)<32 or not admin_token.isascii():
        raise ValueError("GARCAR_OPERATOR_TOKEN must be ASCII, at least 32 characters")
    if host not in ("127.0.0.1","localhost","::1") and not (os.getenv("GARCAR_ALLOW_PUBLIC_BIND")=="1" and os.getenv("GARCAR_TLS_EDGE_CONFIRMED")=="1"):
        raise ValueError("public binding requires explicit TLS edge acceptance")
    app=ThreadingHTTPServer((host,port),Handler)
    app.db_path=db_path
    app.operator_token=admin_token
    with store.connect(db_path):pass
    return app


def main():
    token=os.getenv("GARCAR_OPERATOR_TOKEN","")
    host=os.getenv("GARCAR_HOST","127.0.0.1")
    port=int(os.getenv("PORT","8091"))
    db_path=os.getenv("GARCAR_PORTAL_DB","./data/garcar-orders.sqlite3")
    with make_server(db_path,token,host,port) as server:
        print(json.dumps({"service":"Garcar Cashflow Portal","host":host,"port":port,"mode":"manual_payment_verification","outbound_actions":False}),flush=True)
        server.serve_forever(poll_interval=.3)

if __name__=="__main__":main()
