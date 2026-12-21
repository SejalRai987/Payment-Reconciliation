import csv
from pathlib import Path

from app.reconcile import ReconcileResult


def rupees(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    whole, fraction = divmod(abs(paise), 100)
    digits = str(whole)
    if len(digits) > 3:
        last = digits[-3:]
        head = digits[:-3]
        groups = []
        while head:
            groups.append(head[-2:])
            head = head[:-2]
        digits = ",".join(reversed(groups)) + "," + last
    return f"{sign}₹{digits}.{fraction:02d}"


def write_exceptions(result: ReconcileResult, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(["issue_type", "order_id", "payment_id", "amount", "explanation"])
        for item in sorted(result.exceptions, key=lambda item: (
            item.priority, item.issue_type, item.order_id, item.payment_id
        )):
            writer.writerow([
                item.issue_type,
                item.order_id,
                item.payment_id,
                f"{item.amount / 100:.2f}",
                item.explanation,
            ])


def summary_payload(result: ReconcileResult) -> dict:
    return {
        "totals": result.totals,
        "formatted": {
            key: rupees(value) for key, value in result.totals.items()
        },
        "exception_count": len(result.exceptions),
        "out_of_period_count": len(result.out_of_period),
        "out_of_period": result.out_of_period,
        "unexplained_items": result.unexplained_items,
    }
