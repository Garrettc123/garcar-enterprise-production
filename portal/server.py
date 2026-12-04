"""Loopback-only customer intake and explicitly operator-gated fulfillment."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections import deque
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import store
from .stripe_live import (
    PAYMENT_LINK_URL, PaymentNotVerified, live_charge_truth,
    verify_paid_session, verify_stripe_signature,
)

MAX_REQUEST = 8192
MAX_EVENT = 65536
MAX_ARTIFACT = 8 * 1024 * 1024
RATE_LIMIT = 10
MAX_BUCKETS = 4096
WINDOW = 3600
BUCKETS = {}
BUCKET_LOCK = threading.Lock()

INTAKE_SCRIPT = """
const form = document.getElementById('intake');
const result = document.getElementById('result');
form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  try {
    const data = Object.fromEntries(new FormData(form));
    data.consent = form.elements.consent.checked;
    const reply = await fetch('/api/intake', {method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    const body = await reply.json();
    if (!reply.ok) throw new Error(body.error || 'Intake unavailable');
    result.textContent = body.order_id ? 'Intake ID: ' + body.order_id +
      '. Keep this ID and use your checkout email.' : 'Request received.';
    form.reset();
  } catch (error) { result.textContent = error.message; }
  finally { button.disabled = false; }
});
""".strip()
ADMIN_SCRIPT = """
const el = id => document.getElementById(id);
async function call(path, data) {
  const result = el('out');
  result.textContent = 'Checking...';
  try {
    const headers = {Authorization:'Bearer ' + el('token').value};
    if (data !== undefined) headers['Content-Type'] = 'application/json';
    const reply = await fetch(path, {method:data === undefined ? 'GET' : 'POST',
      headers, ...(data === undefined ? {} : {body:JSON.stringify(data)})});
    result.textContent = JSON.stringify(await reply.json(), null, 2);
  } catch (error) { result.textContent = error.message; }
}
el('orders').onclick = () => call('/api/admin/orders');
el('truth').onclick = () => call('/api/admin/truth');
el('verify').onclick = () => call('/api/admin/verify',
  {order_id:el('order').value,session_id:el('session').value});
el('authorize').onclick = () => {
  if (el('consent').checked) call('/api/admin/authorize',
    {order_id:el('order').value,confirm:true});
};
el('deliver').onclick = () => {
  if (el('qa').checked) call('/api/admin/deliver',
    {order_id:el('order').value,reference:el('reference').value,confirm_qa_and_delivery:true});
};
""".strip()


def page(title, body, script):
    return ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + title + '</title><main>' + body + '</main><script>'
            + script + '</script></html>')


HTML = page('Garcar | Callback Review', '''
<h1>Garcar Enterprise LLC — Lead Follow-Up Review</h1>
<p>$497 one-time review of up to 50 source rows. Target: 48 hours after verified payment and authorized usable export. No appointments or revenue guaranteed.</p>
<p><a href="''' + html.escape(PAYMENT_LINK_URL, quote=True) + '''" rel="noopener noreferrer">Pay securely with Stripe</a></p>
<p>Use the same email at checkout and intake. Do not submit customer lead records here; arrange secure transfer after payment and documented authorization.</p>
<form id="intake" method="post" action="/api/intake">
<p><label>Company <input name="company" required minlength="2" maxlength="160"></label></p>
<p><label>Name <input name="contact_name" required minlength="2" maxlength="160"></label></p>
<p><label>Checkout email <input name="contact_email" type="email" required maxlength="254"></label></p>
<p><label>Follow-up problem <textarea name="problem" required minlength="8" maxlength="1000"></textarea></label></p>
<input name="website" hidden tabindex="-1" autocomplete="off">
<p><label><input name="consent" type="checkbox" required> I may request this service and consent to use of my contact details to respond.</label></p>
<button type="submit">Create intake</button></form><p id="result" role="status"></p>
<p>No automatic outreach. Contact and retention requirements are confirmed during onboarding.</p>
''', INTAKE_SCRIPT)
ADMIN_HTML = page('Garcar Operator', '''
<h1>Garcar Operator Console</h1><p>Local operator access only. No automatic delivery or messages.</p>
<p><label>Bearer token <input id="token" type="password" autocomplete="off"></label></p>
<button id="orders">List orders</button> <button id="truth">Live charge report</button>
<p><label>Order ID <input id="order"></label></p>
<p><label>Checkout Session ID <input id="session"></label></p>
<button id="verify">Verify live payment</button>
<p><label><input id="consent" type="checkbox"> I reviewed documented buyer authorization.</label></p>
<button id="authorize">Record buyer authorization</button>
<p><label>Secure delivery reference <input id="reference" maxlength="160"></label></p>
<p><label><input id="qa" type="checkbox"> I completed QA and confirmed secure delivery.</label></p>
<button id="deliver">Record delivery (recheck payment)</button><pre id="out" role="status"></pre>
''', ADMIN_SCRIPT)


def script_policy(script):
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode('ascii')
    return "'sha256-" + digest + "'"


def valid_str(value, limit, minimum=1):
    return isinstance(value, str) and minimum <= len(value.strip()) <= limit and len(value) <= limit and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def valid_email(value):
    if not valid_str(value, 254, 5) or not value.isascii() or value.count('@') != 1 or any(c.isspace() for c in value):
        return False
    local, domain = value.split('@')
    return bool(local and '.' in domain and all(domain.split('.')))


def throttle(ip):
    with BUCKET_LOCK:
        now = time.monotonic()
        if ip not in BUCKETS:
            if len(BUCKETS) >= MAX_BUCKETS:
                for key in tuple(BUCKETS):
                    if not BUCKETS[key] or now - BUCKETS[key][-1] >= WINDOW:
                        del BUCKETS[key]
                if len(BUCKETS) >= MAX_BUCKETS:
                    return False
            BUCKETS[ip] = deque()
        bucket = BUCKETS[ip]
        while bucket and now - bucket[0] >= WINDOW:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT:
            return False
        bucket.append(now)
        return True


def read_artifact(path, limit):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('review_artifacts_symlink_denied')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('review_artifact_invalid')
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('review_artifact_too_large')
    return raw


class Handler(BaseHTTPRequestHandler):
    server_version = 'GarcarPortal/2'
    sys_version = ''
    timeout = 10

    def log_message(self, fmt, *args):
        # Never log contact records, URLs containing identifiers, or tokens.
        return

    def reply(self, status, body, typ='application/json; charset=utf-8', script=None):
        raw = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=True, sort_keys=True)).encode('utf-8')
        csp = "default-src 'none'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        if script is not None:
            csp += '; script-src ' + script_policy(script)
        self.close_connection = True
        self.send_response(status)
        for key, value in (
            ('Content-Type', typ), ('Content-Length', str(len(raw))),
            ('Cache-Control', 'no-store'), ('Connection', 'close'),
            ('X-Content-Type-Options', 'nosniff'), ('X-Frame-Options', 'DENY'),
            ('Referrer-Policy', 'no-referrer'), ('Content-Security-Policy', csp),
        ):
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def admin(self):
        headers = self.headers.get_all('Authorization', [])
        value = headers[0] if len(headers) == 1 else ''
        if (not value.startswith('Bearer ') or not value.isascii() or len(value) > 300
                or not hmac.compare_digest(value[7:], self.server.operator_token)):
            self.reply(401, {'error':'operator_authorization_required'})
            return False
        return True

    def body(self, limit, require_json=True):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get_all('Transfer-Encoding') or len(lengths) != 1:
            raise ValueError('invalid_body')
        value = lengths[0]
        if not value.isascii() or not value.isdecimal() or len(value) > 8 or not 0 < int(value) <= limit:
            raise ValueError('invalid_body')
        if require_json:
            types = self.headers.get_all('Content-Type', [])
            if len(types) != 1 or types[0].split(';')[0].strip().lower() != 'application/json':
                raise ValueError('invalid_body')
        raw = self.rfile.read(int(value))
        if len(raw) != int(value):
            raise ValueError('truncated_body')
        return raw

    def json_body(self, fields):
        value = json.loads(self.body(MAX_REQUEST))
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError('unknown_or_missing_fields')
        return value

    def route(self):
        if not self.path.startswith('/') or self.path.startswith('//'):
            return ''
        try:
            return urlsplit(self.path).path
        except ValueError:
            return ''

    def do_GET(self):
        route = self.route()
        if route == '/health':
            return self.reply(200, {'status':'ok','scope':'intake_and_manual_fulfillment','payment_verified':False})
        if route == '/':
            return self.reply(200, HTML, 'text/html; charset=utf-8', INTAKE_SCRIPT)
        if route == '/operator':
            return self.reply(200, ADMIN_HTML, 'text/html; charset=utf-8', ADMIN_SCRIPT)
        if not route.startswith('/api/admin/'):
            return self.reply(404, {'error':'not_found'})
        if not self.admin():
            return None
        try:
            if route == '/api/admin/orders':
                with closing(store.connect(self.server.db_path)) as db:
                    return self.reply(200, {'orders':store.list_orders(db)})
            if route == '/api/admin/truth':
                return self.reply(200, live_charge_truth(30))
        except PaymentNotVerified:
            return self.reply(503, {'error':'stripe_live_read_unavailable'})
        except (OSError, ValueError, sqlite3.Error, TypeError, AttributeError):
            return self.reply(503, {'error':'data_unavailable'})
        return self.reply(404, {'error':'not_found'})

    def intake(self):
        if not throttle(self.client_address[0]):
            return self.reply(429, {'error':'rate_limited'})
        try:
            data = self.json_body({'company','contact_name','contact_email','problem','consent','website'})
            if data['website']:
                return self.reply(202, {'status':'received'})
            if (data['website'] != '' or data['consent'] is not True
                    or not valid_str(data['company'],160,2)
                    or not valid_str(data['contact_name'],160,2)
                    or not valid_str(data['problem'],1000,8)
                    or not valid_email(data['contact_email'])):
                raise ValueError('invalid_intake')
            with closing(store.connect(self.server.db_path)) as db:
                order = store.create_order(db, company=data['company'].strip(),
                    contact_name=data['contact_name'].strip(), contact_email=data['contact_email'].strip().casefold(),
                    problem=data['problem'].strip())
            return self.reply(201, {'order_id':order,'status':'intake_saved','payment_link':PAYMENT_LINK_URL,
                'note':'Payment requires independent live Stripe verification; no messages sent.'})
        except (ValueError, TypeError, KeyError, RecursionError):
            return self.reply(400, {'error':'invalid_intake'})
        except (OSError, sqlite3.Error):
            return self.reply(503, {'error':'intake_unavailable'})

    def webhook(self):
        try:
            raw = self.body(MAX_EVENT, require_json=False)
            signatures = self.headers.get_all('Stripe-Signature', [])
            if len(signatures) != 1 or not signatures[0].isascii():
                raise PaymentNotVerified('invalid_signature')
            verify_stripe_signature(raw, signatures[0], os.getenv('GARCAR_STRIPE_WEBHOOK_SECRET',''))
            event = json.loads(raw)
            if (not isinstance(event, dict) or event.get('livemode') is not True
                    or not isinstance(event.get('id'), str)
                    or not re.fullmatch(r'evt_[A-Za-z0-9]{8,120}', event['id'])):
                raise PaymentNotVerified('invalid_event')
            kind = event.get('type')
            if kind not in ('checkout.session.completed','checkout.session.async_payment_succeeded','charge.refunded','charge.dispute.created'):
                return self.reply(200, {'received':True,'processed':False})
            data = event.get('data')
            if not isinstance(data, dict) or not isinstance(data.get('object'), dict):
                raise PaymentNotVerified('invalid_event_object')
            session = data['object'].get('id') if kind.startswith('checkout.') else None
            if kind.startswith('checkout.') and (not isinstance(session,str) or not re.fullmatch(r'cs_live_[A-Za-z0-9]{8,120}',session)):
                raise PaymentNotVerified('invalid_event_session')
            with closing(store.connect(self.server.db_path)) as db:
                inserted = store.record_webhook(db,event['id'],kind,session)
            return self.reply(200, {'received':True,'processed':inserted,'payment_authorized':False})
        except (PaymentNotVerified, ValueError, TypeError, KeyError, RecursionError):
            return self.reply(400, {'error':'invalid_stripe_event'})
        except (OSError, sqlite3.Error):
            return self.reply(503, {'error':'event_store_unavailable'})

    def operator_post(self, route):
        try:
            if route == '/api/admin/verify':
                data = self.json_body({'order_id','session_id'})
                with closing(store.connect(self.server.db_path)) as db:
                    row = store.get_order(db,data['order_id'])
                    if row is None:
                        raise ValueError('unknown_order')
                    receipt = verify_paid_session(data['session_id'],row['contact_email'])
                    result = store.mark_paid(db,data['order_id'],receipt)
                return self.reply(200, {'verified':True,'order':result,'charge_id':receipt['charge_id']})
            if route == '/api/admin/authorize':
                data = self.json_body({'order_id','confirm'})
                if data['confirm'] is not True:
                    raise ValueError('explicit_confirmation_required')
                with closing(store.connect(self.server.db_path)) as db:
                    store.mark_authorized(db,data['order_id'])
                return self.reply(200, {'authorization_recorded':True,'data_approval_is_operator_attestation':True})
            if route == '/api/admin/deliver':
                data = self.json_body({'order_id','reference','confirm_qa_and_delivery'})
                if data['confirm_qa_and_delivery'] is not True or not valid_str(data['reference'],160):
                    raise ValueError('explicit_confirmation_required')
                with closing(store.connect(self.server.db_path)) as db:
                    row = store.get_order(db,data['order_id'])
                    if not row or row['state'] != 'review_ready' or not row['authorized_at']:
                        raise ValueError('review_not_ready')
                    if not all(row[key] for key in ('source_sha256','result_sha256','output_path','session_id','intent_id','charge_id')):
                        raise ValueError('review_artifacts_unverified')
                    output = Path(row['output_path'])
                    if hashlib.sha256(read_artifact(output, MAX_ARTIFACT)).hexdigest() != row['result_sha256']:
                        raise ValueError('review_output_modified')
                    manifest = json.loads(read_artifact(Path(str(output)+'.manifest.json'), MAX_EVENT))
                    if (not isinstance(manifest,dict) or manifest.get('input_sha256') != row['source_sha256']
                            or manifest.get('output_sha256') != row['result_sha256']):
                        raise ValueError('review_manifest_modified')
                    receipt = verify_paid_session(row['session_id'],row['contact_email'])
                    if any(receipt.get(key) != row[key] for key in ('session_id','intent_id','charge_id')):
                        raise PaymentNotVerified('payment_binding_changed')
                    store.mark_delivered(db,data['order_id'],data['reference'].strip())
                return self.reply(200, {'delivery_recorded':True,'external_message_sent':False})
        except PaymentNotVerified:
            return self.reply(409, {'error':'live_payment_not_verified'})
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return self.reply(409, {'error':'operation_requirements_not_met'})
        except (OSError, sqlite3.Error):
            return self.reply(503, {'error':'backend_unavailable'})
        return self.reply(404, {'error':'not_found'})

    def do_POST(self):
        route = self.route()
        if route == '/api/intake':
            return self.intake()
        if route == '/api/stripe/webhook':
            return self.webhook()
        if not route.startswith('/api/admin/'):
            return self.reply(404, {'error':'not_found'})
        if not self.admin():
            return None
        return self.operator_post(route)


class PortalServer(ThreadingHTTPServer):
    # Bound worker count; no forwarded IP headers are trusted.
    request_queue_size = 32
    daemon_threads = True

    def __init__(self, address, handler):
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Do not expose raw request or traceback containing contact data.
        return


def make_server(db_path, admin_token, host='127.0.0.1', port=8091):
    if (not isinstance(admin_token,str) or not 32 <= len(admin_token) <= 256
            or not admin_token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in admin_token)):
        raise ValueError('GARCAR_OPERATOR_TOKEN must be 32-256 printable ASCII characters')
    # No public plaintext listener, even if legacy opt-in flags are present.
    if host not in ('127.0.0.1','localhost'):
        raise ValueError('loopback only; public TLS deployment requires separate qualification')
    with closing(store.connect(db_path)):
        pass
    app = PortalServer(('127.0.0.1',port),Handler)
    app.db_path = db_path
    app.operator_token = admin_token
    return app


def main():
    with make_server(os.getenv('GARCAR_PORTAL_DB','./data/garcar-orders.sqlite3'),
                     os.getenv('GARCAR_OPERATOR_TOKEN',''), os.getenv('GARCAR_HOST','127.0.0.1'),
                     int(os.getenv('PORT','8091'))) as server:
        print(json.dumps({'service':'Garcar Cashflow Portal','host':'127.0.0.1',
              'port':server.server_port,'mode':'manual_payment_verification','outbound_actions':False}),flush=True)
        server.serve_forever(poll_interval=.3)


if __name__ == '__main__':
    main()
