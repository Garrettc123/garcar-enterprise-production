"""Operator-only CLI; review engine is imported from the existing Garcar repository."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone
from . import store
from .stripe_live import verify_paid_session,live_charge_truth,PaymentNotVerified


def run_review(db_path, order_id, source, output_dir):
    # This is an *integration* with the canonical existing implementation.
    try:
        from fulfillment.callback_review import review_csv
    except ImportError as exc:
        raise RuntimeError("Run from garcar-enterprise-production root; fulfillment.callback_review is required") from exc
    if not isinstance(order_id, str) or not re.fullmatch(r"GC-[0-9A-F]{24}", order_id):
        raise ValueError("invalid_order_id")
    out=Path(output_dir)
    if out.is_symlink():raise ValueError("output_directory_symlink_denied")
    out.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name=="posix" and out.stat().st_mode & 0o077:
        raise ValueError("output_directory_must_be_private_chmod_700")
    input_file=Path(source)
    if input_file.is_symlink():raise ValueError("source_symlink_denied")
    if os.name=="posix" and input_file.stat().st_mode & 0o077:
        raise ValueError("source_file_must_be_private_chmod_600")
    # Each attempt owns new private paths; a crash cannot occupy a retry's paths.
    # Preserve uncertain-commit artifacts for operator reconciliation, never delete
    # a report that might already be referenced by the order store.
    with closing(store.connect(db_path)) as db:
        row=store.get_order(db,order_id)
        if not row or row["state"]!="paid" or not row["authorized_at"]:
            raise ValueError("verified_payment_and_authorization_required")
        receipt=verify_paid_session(row["session_id"],row["contact_email"])
        if any(receipt.get(key)!=row[key] for key in ("session_id","intent_id","charge_id")):
            raise ValueError("verified_payment_binding_mismatch")
        attempt=Path(tempfile.mkdtemp(prefix=order_id+"-",dir=out.resolve()))
        output=attempt / (order_id+"-review.csv")
        manifest_path=Path(str(output)+".manifest.json")
        commit_attempted=False
        try:
            manifest=review_csv(input_file,output,datetime.now(timezone.utc))
            actual_input=hashlib.sha256(input_file.read_bytes()).hexdigest()
            actual_output=hashlib.sha256(output.read_bytes()).hexdigest()
            if (manifest.get("input_sha256")!=actual_input
                    or manifest.get("output_sha256")!=actual_output
                    or json.loads(manifest_path.read_text(encoding="utf-8"))!=manifest):
                raise ValueError("review_manifest_checksum_mismatch")
            # Flush both completed artifacts and their directory entries before
            # publishing the reference via the existing atomic state transition.
            for artifact in (output,manifest_path):
                with artifact.open("rb") as stream:
                    os.fsync(stream.fileno())
            if os.name=="posix":
                for directory in (attempt,attempt.parent):
                    fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
                    try:os.fsync(fd)
                    finally:os.close(fd)
            commit_attempted=True
            store.mark_review_ready(db,order_id,actual_input,actual_output,output)
        except BaseException:
            if not commit_attempted:
                shutil.rmtree(attempt,ignore_errors=True)
            raise
    return {"order_id":order_id,"state":"review_ready","review_path":str(output),"manifest_path":str(output)+".manifest.json","rows":manifest["output_row_count"],"automated_delivery":False}


def main(argv=None):
    p=argparse.ArgumentParser(description="Garcar Cashflow operator CLI (no outbound actions)")
    p.add_argument("--db",default=os.getenv("GARCAR_PORTAL_DB","./data/garcar-orders.sqlite3"))
    sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("truth",help="Read and reconcile real Stripe livemode charges")
    a.add_argument("--days",type=int,default=30)
    a=sub.add_parser("review",help="Run canonical offline callback review after verified payment and authorization")
    a.add_argument("--order",required=True);a.add_argument("--input",required=True);a.add_argument("--outdir",required=True)
    a=sub.add_parser("list",help="List intake and fulfillment records")
    args=p.parse_args(argv)
    try:
        if args.command=="truth":result=live_charge_truth(args.days)
        elif args.command=="list":
            with store.connect(args.db) as db:result={"orders":store.list_orders(db)}
        else:result=run_review(args.db,args.order,args.input,args.outdir)
        print(json.dumps(result,sort_keys=True,indent=2))
        return 0
    except (PaymentNotVerified,ValueError,RuntimeError,OSError) as exc:
        print(json.dumps({"status":"blocked","reason":str(exc) if not isinstance(exc,PaymentNotVerified) else "live_stripe_read_unavailable_or_payment_not_verified"}))
        return 1

if __name__=="__main__":raise SystemExit(main())
