from collections import Counter
from pathlib import Path

from app.config import Settings
from app.ingest import normalize
from app.reconcile import reconcile
from app.report import write_exceptions


DATA = Path(__file__).resolve().parents[1] / "data"
SOURCES = [
    "store_orders.csv", "razorpay_payments.csv", "cashfree_payments.csv",
    "refunds.csv", "chargebacks.csv", "razorpay_settlements.csv",
    "cashfree_settlements.csv", "cod_remittances.csv", "bank_statement.csv",
]


def test_month_data_ties_out_and_expected_counts(capsys) -> None:
    import csv
    rows = {}
    for source in SOURCES:
        with (DATA / source).open(newline="", encoding="utf-8-sig") as stream:
            rows[source] = list(csv.DictReader(stream))

    import json
    events = []
    with (DATA / "webhook_events.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            flat = json.loads(line)
            event = {
                "id": flat["payment_id"],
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
            events.append(event)

    data = normalize(rows, events)
    result = reconcile(data, "2026-11", Settings())
    counts = Counter(item.issue_type for item in result.exceptions)
    print("issue counts:", dict(sorted(counts.items())))
    assert result.totals["difference"] != 0
    assert result.unexplained_items
    assert result.unexplained_items[0]["amount"] == abs(result.totals["difference"])
    assert len(result.exceptions) == 53
    assert counts == {
        "PAID_ORDER_PAYMENT_FAILED": 5,
        "DUPLICATE_PAYMENT": 4,
        "AMOUNT_MISMATCH": 5,
        "PAYMENT_WITHOUT_ORDER": 6,
        "PAYMENT_NOT_SETTLED": 7,
        "SETTLEMENT_NOT_IN_BANK": 1,
        "SETTLEMENT_SHORT_CREDIT": 1,
        "REFUND_FAILED": 4,
        "COD_SHORT_REMITTANCE": 5,
        "COD_NOT_REMITTED": 10,
        "CHARGEBACK_LOSS": 5,
    }
    output = Path(__file__).resolve().parents[1] / "output" / "exceptions.csv"
    write_exceptions(result, output)
