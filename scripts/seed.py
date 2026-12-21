import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import Base, SessionLocal, engine
from app.ingest import ingest_files, parse_ist
from app.main import reconcile_period
from app.models import WebhookEvent


DATA = ROOT / "data"
SOURCES = [
    "store_orders.csv",
    "razorpay_payments.csv",
    "cashfree_payments.csv",
    "refunds.csv",
    "chargebacks.csv",
    "razorpay_settlements.csv",
    "cashfree_settlements.csv",
    "cod_remittances.csv",
    "bank_statement.csv",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Load one period of reconciliation data")
    parser.add_argument("--period", default="2026-11")
    parser.add_argument("--data-dir", type=Path, default=DATA)
    parser.add_argument("--no-reconcile", action="store_true")
    args = parser.parse_args()

    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    files = {source: (args.data_dir / source).read_bytes() for source in SOURCES}
    count = ingest_files(db, args.period, files)
    with (args.data_dir / "webhook_events.jsonl").open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            flat = json.loads(line)
            event_id = f"seed_{args.period}_{index:06d}"
            event = {
                "id": event_id,
                "type": flat["event"],
                "created_at": flat["at"],
                "data": {
                    "gateway": flat["gateway"],
                    "payment_id": flat["payment_id"],
                    "order_id": flat["order_id"],
                    "amount": flat["amount"],
                },
            }
            if "refund_id" in flat:
                event["data"]["refund_id"] = flat["refund_id"]
            key = "|".join([
                flat["gateway"], flat["event"], flat["payment_id"],
                str(flat.get("refund_id", "")),
            ])
            existing = db.query(WebhookEvent).filter(
                WebhookEvent.event_id == event_id
            ).first()
            if existing:
                continue
            db.add(WebhookEvent(
                event_id=event_id,
                business_key=key,
                raw_body=json.dumps(event, separators=(",", ":")),
                received_at=parse_ist(flat["at"]),
                status="accepted",
            ))
    db.commit()
    if not args.no_reconcile:
        reconcile_period(db, args.period)
    db.close()
    print(f"Loaded {count} CSV records and webhook events for {args.period}.")


if __name__ == "__main__":
    main()
