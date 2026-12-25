"""SQLite order store. Customer data stays local to the deployment; no cloud sync."""
from __future__ import annotations
import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

STATES = ("intake", "paid", "review_ready", "delivered")

def now():
    return datetime.now(timezone.utc).isoformat()


def connect(path: str | Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("SQLite symlink refused")
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    if os.name == "posix":
        os.chmod(path, 0o600)
    db = sqlite3.connect(path, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        company TEXT NOT NULL,
        contact_name TEXT NOT NULL,
        contact_email TEXT NOT NULL,
        problem TEXT NOT NULL,
        consent INTEGER NOT NULL CHECK(consent=1),
        state TEXT NOT NULL CHECK(state IN ('intake','paid','review_ready','delivered')),
        created_at TEXT NOT NULL,
        paid_at TEXT,
        authorized_at TEXT,
        session_id TEXT UNIQUE,
        intent_id TEXT UNIQUE,
        charge_id TEXT UNIQUE,
        source_sha256 TEXT,
        result_sha256 TEXT,
        output_path TEXT,
        qa_at TEXT,
        delivered_at TEXT,
        delivery_reference TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS webhook_events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        session_id TEXT,
        received_at TEXT NOT NULL
    )""")
    return db


def create_order(db, *, company, contact_name, contact_email, problem):
    order_id = "GC-" + secrets.token_hex(12).upper()
    db.execute("INSERT INTO orders(order_id,company,contact_name,contact_email,problem,consent,state,created_at) VALUES (?,?,?,?,?,1,'intake',?)",
        (order_id, company, contact_name, contact_email, problem, now()))
    return order_id


def get_order(db, order_id):
    return db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()


def public_order(row):
    return {"order_id": row["order_id"], "state": row["state"], "created_at": row["created_at"]}


def mark_paid(db, order_id, receipt):
    db.execute("BEGIN IMMEDIATE")
    try:
        row = get_order(db, order_id)
        if row is None:
            raise ValueError("unknown_order")
        if row["session_id"] and row["session_id"] != receipt["session_id"]:
            raise ValueError("order_already_bound_to_other_payment")
        if row["intent_id"] and row["intent_id"] != receipt["intent_id"]:
            raise ValueError("order_already_bound_to_other_payment")
        if row["charge_id"] and row["charge_id"] != receipt["charge_id"]:
            raise ValueError("order_already_bound_to_other_charge")
        conflict = db.execute("SELECT order_id FROM orders WHERE (session_id=? OR intent_id=? OR charge_id=?) AND order_id<>?",
                              (receipt["session_id"],receipt["intent_id"],receipt["charge_id"],order_id)).fetchone()
        if conflict:
            raise ValueError("payment_already_claimed")
        if row["state"] == "intake":
            db.execute("UPDATE orders SET state='paid',paid_at=?,session_id=?,intent_id=?,charge_id=? WHERE order_id=?",
                    (now(), receipt["session_id"],receipt["intent_id"],receipt["charge_id"],order_id))
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return public_order(get_order(db, order_id))


def mark_authorized(db, order_id):
    with db:
        row = get_order(db, order_id)
        if not row or row["state"] != "paid":
            raise ValueError("paid_order_required")
        db.execute("UPDATE orders SET authorized_at=? WHERE order_id=? AND authorized_at IS NULL", (now(),order_id))


def mark_review_ready(db, order_id, source_sha256, result_sha256, output_path):
    cur = db.execute("UPDATE orders SET state='review_ready',source_sha256=?,result_sha256=?,output_path=? "
                     "WHERE order_id=? AND state='paid' AND authorized_at IS NOT NULL AND authorized_at<>''",
                     (source_sha256,result_sha256,str(output_path),order_id))
    if cur.rowcount != 1:
        raise ValueError("payment_and_buyer_authorization_required")


def mark_delivered(db, order_id, reference):
    if not reference or len(reference)>160:
        raise ValueError("delivery_reference_required")
    timestamp = now()
    cur = db.execute("UPDATE orders SET state='delivered',qa_at=?,delivered_at=?,delivery_reference=? "
                     "WHERE order_id=? AND state='review_ready' AND authorized_at IS NOT NULL AND authorized_at<>''",
                     (timestamp,timestamp,reference,order_id))
    if cur.rowcount != 1:
        raise ValueError("verified_review_required")


def list_orders(db):
    return [dict(x) for x in db.execute("SELECT order_id,company,contact_name,contact_email,problem,state,created_at,paid_at,authorized_at,qa_at,delivered_at,delivery_reference FROM orders ORDER BY created_at DESC LIMIT 250")]


def record_webhook(db, event_id, event_type, session_id):
    with db:
        cur = db.execute("INSERT OR IGNORE INTO webhook_events(event_id,event_type,session_id,received_at) VALUES (?,?,?,?)",
               (event_id,event_type,session_id,now()))
    return bool(cur.rowcount)
