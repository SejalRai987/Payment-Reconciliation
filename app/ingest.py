from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import csv
import io
import json

from sqlalchemy import insert, select

from app.config import IST
from app.models import SourceRecord, WebhookEvent


def paise(value: str | Decimal) -> int:
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_ist(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def parse_date(value: str, pattern: str) -> datetime:
    from datetime import datetime as dt
    return dt.strptime(value, pattern).replace(tzinfo=IST)


@dataclass
class Order:
    order_id: str
    created_at: datetime
    total: int
    payment_method: str
    financial_status: str
    delivery_status: str
    delivered_at: datetime | None


@dataclass
class Payment:
    payment_id: str
    order_id: str
    gateway: str
    amount: int
    status: str
    created_at: datetime
    fee: int = 0
    tax: int = 0
    sources: set[str] = field(default_factory=set)


@dataclass
class SettlementItem:
    settlement_id: str
    item_type: str
    entity_id: str
    amount: int
    fee: int
    tax: int
    settled_on: datetime
    utr: str


@dataclass
class SettlementBatch:
    settlement_id: str
    utr: str
    settled_on: datetime
    net: int
    items: list[SettlementItem]


@dataclass
class BankLine:
    date: datetime
    narration: str
    credit: int


@dataclass
class Refund:
    refund_id: str
    gateway: str
    order_id: str
    payment_id: str
    amount: int
    status: str
    created_at: datetime


@dataclass
class Chargeback:
    dispute_id: str
    gateway: str
    payment_id: str
    amount: int
    status: str


@dataclass
class CodRemittance:
    awb: str
    order_id: str
    cod_collected: int
    remitted_amount: int
    remittance_ref: str
    remittance_date: datetime


@dataclass
class NormalizedData:
    orders: dict[str, Order]
    payments: dict[str, Payment]
    settlement_batches: dict[str, SettlementBatch]
    bank_lines: list[BankLine]
    refunds: list[Refund]
    chargebacks: list[Chargeback]
    cod_remittances: list[CodRemittance]
    webhook_events: list[dict]
    as_of: datetime


def read_csv_bytes(content: bytes) -> list[dict[str, str]]:
    text = content.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def record_id(source: str, row: dict[str, str], index: int) -> str:
    keys = {
        "store_orders.csv": "order_id",
        "razorpay_payments.csv": "id",
        "cashfree_payments.csv": "cf_payment_id",
        "refunds.csv": "refund_id",
        "chargebacks.csv": "dispute_id",
        "razorpay_settlements.csv": "settlement_id",
        "cashfree_settlements.csv": "settlement_id",
        "cod_remittances.csv": "awb",
        "bank_statement.csv": "date",
    }
    key = keys[source]
    value = row.get(key, "")
    if source in ("razorpay_settlements.csv", "cashfree_settlements.csv"):
        value = f"{value}:{row.get('entity_id', row.get('reference_id', ''))}:{index}"
    elif source == "bank_statement.csv":
        value = f"{value}:{row.get('narration', '')}:{index}"
    return value or f"row-{index}"


def ingest_files(db, period: str, files: dict[str, bytes]) -> int:
    count = 0
    for source, content in files.items():
        # One query loads everything already stored for this period and source.
        # (Looking up each row separately took one network round trip per row,
        # which was far too slow against a remote Postgres.)
        existing = {
            record.record_id: record
            for record in db.execute(
                select(SourceRecord).where(
                    SourceRecord.period == period,
                    SourceRecord.source == source,
                )
            ).scalars()
        }
        new_rows: dict[str, dict[str, str]] = {}
        for index, row in enumerate(read_csv_bytes(content)):
            rid = record_id(source, row, index)
            if rid in existing:
                # Re-uploading the same file is safe: update only what changed.
                if existing[rid].data != row:
                    existing[rid].data = row
            else:
                new_rows[rid] = row  # a repeated id in one file keeps the last row
            count += 1
        # Insert the new rows in a few large batches instead of one at a time.
        items = [
            {"period": period, "source": source, "record_id": rid, "data": row}
            for rid, row in new_rows.items()
        ]
        for start in range(0, len(items), 1000):
            db.execute(insert(SourceRecord), items[start:start + 1000])
    db.commit()
    return count


def load_source_rows(db, period: str) -> dict[str, list[dict[str, str]]]:
    rows = db.execute(
        select(SourceRecord).where(SourceRecord.period == period)
    ).scalars().all()
    result: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        result.setdefault(row.source, []).append(row.data)
    return result


def load_webhook_events(db) -> list[dict]:
    rows = db.execute(select(WebhookEvent)).scalars().all()
    result = []
    for row in rows:
        if row.status == "rejected":
            continue
        event = json.loads(row.raw_body)
        event["status"] = row.status
        result.append(event)
    return result


def normalize(rows: dict[str, list[dict[str, str]]], webhook_events: list[dict]) -> NormalizedData:
    orders: dict[str, Order] = {}
    for row in rows.get("store_orders.csv", []):
        delivered = parse_ist(row["delivered_at"]) if row.get("delivered_at") else None
        orders[row["order_id"]] = Order(
            order_id=row["order_id"],
            created_at=parse_ist(row["created_at"]),
            total=paise(row["total"]),
            payment_method=row["payment_method"],
            financial_status=row["financial_status"],
            delivery_status=row["delivery_status"],
            delivered_at=delivered,
        )

    payments: dict[str, Payment] = {}

    def add_payment(payment: Payment) -> None:
        current = payments.get(payment.payment_id)
        if current is None:
            payments[payment.payment_id] = payment
            return
        current.sources |= payment.sources
        if payment.status == "captured":
            current.status = "captured"
            if "gateway_file" not in current.sources:
                current.amount = payment.amount
                current.created_at = min(current.created_at, payment.created_at)
                current.fee = payment.fee
                current.tax = payment.tax

    for row in rows.get("razorpay_payments.csv", []):
        status = "captured" if row["status"] == "captured" else "failed"
        add_payment(Payment(
            payment_id=row["id"],
            order_id=row["order_receipt"],
            gateway="razorpay",
            amount=int(row["amount"]),
            status=status,
            created_at=datetime.fromtimestamp(int(row["created_at"]), tz=timezone.utc).astimezone(IST),
            fee=int(row["fee"]),
            tax=int(row["tax"]),
            sources={"gateway_file"},
        ))

    for row in rows.get("cashfree_payments.csv", []):
        status = "captured" if row["payment_status"] == "SUCCESS" else "failed"
        add_payment(Payment(
            payment_id=row["cf_payment_id"],
            order_id=row["order_id"],
            gateway="cashfree",
            amount=paise(row["payment_amount"]),
            status=status,
            created_at=parse_date(row["payment_time"], "%d-%m-%Y %H:%M:%S"),
            fee=paise(row["service_charge"]),
            tax=paise(row["service_tax"]),
            sources={"gateway_file"},
        ))

    settlement_items: list[SettlementItem] = []
    for row in rows.get("razorpay_settlements.csv", []):
        settlement_items.append(SettlementItem(
            settlement_id=row["settlement_id"],
            item_type=row["type"],
            entity_id=row["entity_id"],
            amount=int(row["amount"]),
            fee=int(row["fee"]),
            tax=int(row["tax"]),
            settled_on=parse_date(row["settled_on"], "%Y-%m-%d"),
            utr=row["utr"],
        ))
    for row in rows.get("cashfree_settlements.csv", []):
        item_type = row["transfer_type"].lower()
        settlement_items.append(SettlementItem(
            settlement_id=row["settlement_id"],
            item_type=item_type,
            entity_id=row["reference_id"],
            amount=paise(row["amount"]),
            fee=paise(row["service_charge"]),
            tax=paise(row["service_tax"]),
            settled_on=parse_date(row["settlement_date"], "%d/%m/%Y"),
            utr=row["utr_no"],
        ))

    settlement_map: dict[str, SettlementBatch] = {}
    for item in settlement_items:
        batch = settlement_map.setdefault(item.settlement_id, SettlementBatch(
            settlement_id=item.settlement_id,
            utr=item.utr,
            settled_on=item.settled_on,
            net=0,
            items=[],
        ))
        batch.items.append(item)
        batch.net += item.amount - item.fee - item.tax

    for event in webhook_events:
        data = event.get("data", {})
        payment_id = data.get("payment_id", "")
        event_type = event.get("type", "")
        if event_type not in ("payment.captured", "payment.failed"):
            continue
        status = "captured" if event_type == "payment.captured" else "failed"
        created = parse_ist(event.get("created_at", "2026-01-01T00:00:00+05:30"))
        amount = paise(data.get("amount", "0"))
        add_payment(Payment(
            payment_id=payment_id,
            order_id=data.get("order_id", ""),
            gateway=data.get("gateway", ""),
            amount=amount,
            status=status,
            created_at=created,
            sources={"webhook"},
        ))

    settled_payment_ids = {
        item.entity_id for item in settlement_items if item.item_type == "payment"
    }
    for payment in payments.values():
        if payment.status == "captured" and "webhook" in payment.sources:
            if payment.payment_id in settled_payment_ids:
                payment.sources.add("settlement")

    refunds = [
        Refund(
            refund_id=row["refund_id"],
            gateway=row["gateway"],
            order_id=row["order_id"],
            payment_id=row["payment_id"],
            amount=paise(row["amount"]),
            status=row["status"],
            created_at=parse_ist(row["created_at"]),
        )
        for row in rows.get("refunds.csv", [])
    ]
    refund_by_id = {refund.refund_id: refund for refund in refunds}
    for event in webhook_events:
        data = event.get("data", {})
        event_type = event.get("type", "")
        refund_id = data.get("refund_id", "")
        if event_type not in ("refund.processed", "refund.failed") or not refund_id:
            continue
        status = "processed" if event_type == "refund.processed" else "failed"
        current = refund_by_id.get(refund_id)
        if current is None:
            current = Refund(
                refund_id=refund_id,
                gateway=data.get("gateway", ""),
                order_id=data.get("order_id", ""),
                payment_id=data.get("payment_id", ""),
                amount=paise(data.get("amount", "0")),
                status=status,
                created_at=parse_ist(event.get("created_at", "2026-01-01T00:00:00+05:30")),
            )
            refund_by_id[refund_id] = current
        elif status == "processed":
            current.status = "processed"
    refunds = list(refund_by_id.values())
    chargebacks = [
        Chargeback(
            dispute_id=row["dispute_id"],
            gateway=row["gateway"],
            payment_id=row["payment_id"],
            amount=paise(row["amount"]),
            status=row["status"],
        )
        for row in rows.get("chargebacks.csv", [])
    ]
    cod_remittances = [
        CodRemittance(
            awb=row["awb"],
            order_id=row["order_id"],
            cod_collected=paise(row["cod_collected"]),
            remitted_amount=paise(row["remitted_amount"]),
            remittance_ref=row["remittance_ref"],
            remittance_date=parse_date(row["remittance_date"], "%Y-%m-%d"),
        )
        for row in rows.get("cod_remittances.csv", [])
    ]
    bank_lines = []
    for row in rows.get("bank_statement.csv", []):
        if row.get("credit"):
            bank_lines.append(BankLine(
                date=parse_date(row["date"], "%d-%b-%Y"),
                narration=row["narration"],
                credit=paise(row["credit"]),
            ))
    as_of = max((line.date for line in bank_lines), default=datetime(2026, 1, 1, tzinfo=IST))
    return NormalizedData(
        orders=orders,
        payments=payments,
        settlement_batches=settlement_map,
        bank_lines=bank_lines,
        refunds=refunds,
        chargebacks=chargebacks,
        cod_remittances=cod_remittances,
        webhook_events=webhook_events,
        as_of=as_of,
    )
