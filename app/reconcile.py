from dataclasses import dataclass
from datetime import datetime, timedelta
import re

from app.config import Settings, period_bounds
from app.ingest import NormalizedData


@dataclass
class ExceptionItem:
    issue_type: str
    order_id: str
    payment_id: str
    amount: int
    explanation: str
    priority: int
    linked: dict


@dataclass
class ReconcileResult:
    exceptions: list[ExceptionItem]
    totals: dict[str, int]
    out_of_period: list[dict]
    unexplained_items: list[dict]


def money(value: int) -> str:
    sign = "-" if value < 0 else ""
    whole, fraction = divmod(abs(value), 100)
    return f"{sign}₹{whole:,}.{fraction:02d}"


def add_exception(items, issue_type, order_id, payment_id, amount, explanation,
                  priority, linked=None):
    if amount < 0:
        amount = -amount
    items.append(ExceptionItem(
        issue_type=issue_type,
        order_id=order_id or "",
        payment_id=payment_id or "",
        amount=amount,
        explanation=explanation,
        priority=priority,
        linked=linked or {},
    ))


def bank_reference(narration: str) -> str:
    match = re.search(r"(?:NEFT|IMPS)/([^/]+)/", narration)
    return match.group(1) if match else ""


def reconcile(data: NormalizedData, period: str, settings: Settings) -> ReconcileResult:
    start, end = period_bounds(period)
    exceptions: list[ExceptionItem] = []
    period_payments = [
        payment for payment in data.payments.values()
        if start <= payment.created_at < end
    ]
    captured = [payment for payment in period_payments if payment.status == "captured"]
    out_of_period = [
        {
            "payment_id": payment.payment_id,
            "order_id": payment.order_id,
            "created_at": payment.created_at.isoformat(),
            "sources": sorted(payment.sources),
        }
        for payment in data.payments.values()
        if payment.created_at < start or payment.created_at >= end
    ]

    by_order: dict[str, list] = {}
    for payment in captured:
        by_order.setdefault(payment.order_id, []).append(payment)

    for order_id, order in data.orders.items():
        if order.payment_method != "prepaid":
            continue
        if order.financial_status not in ("paid", "partially_refunded", "refunded"):
            continue
        if not by_order.get(order_id):
            add_exception(
                exceptions, "PAID_ORDER_PAYMENT_FAILED", order_id, "",
                order.total,
                f"Store order {order_id} is marked {order.financial_status} but has no successful capture.",
                2, {"order": order_id},
            )

    processed_orders = {
        refund.order_id for refund in data.refunds if refund.status == "processed"
    }
    for order_id, payments in by_order.items():
        if len(payments) <= 1 or order_id in processed_orders:
            continue
        for payment in payments[1:]:
            add_exception(
                exceptions, "DUPLICATE_PAYMENT", order_id, payment.payment_id,
                payment.amount,
                f"Order {order_id} has {len(payments)} successful captures; "
                f"the extra capture {payment.payment_id} was not refunded.",
                2, {"order": order_id, "payment": payment.payment_id},
            )

    for payment in captured:
        order = data.orders.get(payment.order_id)
        if order is None:
            add_exception(
                exceptions, "PAYMENT_WITHOUT_ORDER", payment.order_id, payment.payment_id,
                payment.amount,
                f"Capture {payment.payment_id} is for unknown order {payment.order_id}.",
                3, {"payment": payment.payment_id},
            )
            continue
        difference = payment.amount - order.total
        if difference:
            add_exception(
                exceptions, "AMOUNT_MISMATCH", payment.order_id, payment.payment_id,
                abs(difference),
                f"Capture {payment.payment_id} is {money(abs(difference))} "
                f"{'more' if difference > 0 else 'less'} than order total {money(order.total)}.",
                3, {"order": payment.order_id, "payment": payment.payment_id},
            )

    settlement_payment_ids = {
        item.entity_id
        for batch in data.settlement_batches.values()
        for item in batch.items
        if item.item_type == "payment"
    }
    latest_settlement = max(
        (batch.settled_on for batch in data.settlement_batches.values()),
        default=end,
    )
    not_settled_cutoff = latest_settlement - timedelta(
        days=settings.settlement_lag_days + settings.settlement_grace_days
    )
    for payment in captured:
        if payment.payment_id in settlement_payment_ids:
            continue
        if payment.created_at < not_settled_cutoff:
            add_exception(
                exceptions, "PAYMENT_NOT_SETTLED", payment.order_id, payment.payment_id,
                payment.amount,
                f"Capture {payment.payment_id} is older than the settlement grace period "
                f"and does not appear in any settlement.",
                2, {"payment": payment.payment_id},
            )

    bank_credits: dict[str, int] = {}
    for line in data.bank_lines:
        reference = bank_reference(line.narration)
        if reference:
            bank_credits[reference] = bank_credits.get(reference, 0) + line.credit

    for batch in data.settlement_batches.values():
        bank_credit = bank_credits.get(batch.utr, 0)
        if bank_credit == 0 and data.as_of - batch.settled_on > timedelta(
            days=settings.settlement_grace_days
        ):
            add_exception(
                exceptions, "SETTLEMENT_NOT_IN_BANK", "", batch.settlement_id,
                batch.net,
                f"Settlement batch {batch.settlement_id} has no bank credit for UTR {batch.utr}.",
                1, {"settlement": batch.settlement_id, "utr": batch.utr},
            )
        elif bank_credit != batch.net:
            difference = bank_credit - batch.net
            issue_type = "SETTLEMENT_SHORT_CREDIT" if difference < 0 else "SETTLEMENT_EXCESS_CREDIT"
            add_exception(
                exceptions, issue_type, "", batch.settlement_id,
                abs(difference),
                f"Settlement batch {batch.settlement_id} has a bank credit of "
                f"{money(bank_credit)} instead of {money(batch.net)}.",
                1 if difference < 0 else 3,
                {"settlement": batch.settlement_id, "utr": batch.utr},
            )

    for batch in data.settlement_batches.values():
        for item in batch.items:
            if item.item_type != "payment":
                continue
            payment = data.payments.get(item.entity_id)
            if payment is None or "gateway_file" not in payment.sources:
                continue
            if item.amount != payment.amount or item.fee != payment.fee or item.tax != payment.tax:
                difference = abs(item.amount - payment.amount)
                add_exception(
                    exceptions, "SETTLEMENT_ITEM_MISMATCH", payment.order_id, payment.payment_id,
                    difference,
                    f"Settlement item for {payment.payment_id} does not match the payment file.",
                    3, {"payment": payment.payment_id, "settlement": batch.settlement_id},
                )

    settlement_refund_ids = {
        item.entity_id
        for batch in data.settlement_batches.values()
        for item in batch.items
        if item.item_type == "refund"
    }
    for refund in data.refunds:
        order = data.orders.get(refund.order_id)
        if refund.status == "failed" and order and order.financial_status in (
            "refunded", "partially_refunded"
        ):
            add_exception(
                exceptions, "REFUND_FAILED", refund.order_id, refund.refund_id,
                refund.amount,
                f"Refund {refund.refund_id} failed while order {refund.order_id} "
                f"is marked {order.financial_status}.",
                1, {"order": refund.order_id, "refund": refund.refund_id},
            )
        if (
            refund.status == "processed"
            and refund.refund_id not in settlement_refund_ids
            and latest_settlement - refund.created_at > timedelta(
                days=settings.settlement_grace_days
            )
        ):
            add_exception(
                exceptions, "REFUND_NOT_DEDUCTED", refund.order_id, refund.refund_id,
                refund.amount,
                f"Processed refund {refund.refund_id} does not appear in a settlement.",
                1, {"order": refund.order_id, "refund": refund.refund_id},
            )

    payment_amount = {
        payment.payment_id: payment.amount for payment in data.payments.values()
    }
    for refund in data.refunds:
        if refund.payment_id in payment_amount and refund.amount > payment_amount[refund.payment_id]:
            add_exception(
                exceptions, "REFUND_GREATER_THAN_PAYMENT", refund.order_id, refund.refund_id,
                refund.amount - payment_amount[refund.payment_id],
                f"Refund {refund.refund_id} exceeds payment {refund.payment_id}.",
                3, {"refund": refund.refund_id, "payment": refund.payment_id},
            )

    for remittance in data.cod_remittances:
        if remittance.remitted_amount < remittance.cod_collected:
            shortfall = remittance.cod_collected - remittance.remitted_amount
            add_exception(
                exceptions, "COD_SHORT_REMITTANCE", remittance.order_id, remittance.awb,
                shortfall,
                f"AWB {remittance.awb} collected {money(remittance.cod_collected)} "
                f"but remitted {money(remittance.remitted_amount)}.",
                2, {"order": remittance.order_id, "awb": remittance.awb},
            )
        order = data.orders.get(remittance.order_id)
        if order and remittance.cod_collected != order.total:
            difference = abs(remittance.cod_collected - order.total)
            add_exception(
                exceptions, "COD_COLLECTED_MISMATCH", remittance.order_id, remittance.awb,
                difference,
                f"AWB {remittance.awb} collected {money(remittance.cod_collected)} "
                f"but order total is {money(order.total)}.",
                3, {"order": remittance.order_id, "awb": remittance.awb},
            )

    remitted_orders = {item.order_id for item in data.cod_remittances}
    for order in data.orders.values():
        if order.payment_method != "cod" or order.delivery_status != "delivered":
            continue
        if order.order_id in remitted_orders or order.delivered_at is None:
            continue
        if order.delivered_at + timedelta(days=settings.cod_sla_days) < data.as_of:
            add_exception(
                exceptions, "COD_NOT_REMITTED", order.order_id, order.order_id,
                order.total,
                f"COD order {order.order_id} was delivered more than 10 days ago "
                f"and has no courier remittance.",
                2, {"order": order.order_id},
            )

    settlement_disputes = {
        item.entity_id
        for batch in data.settlement_batches.values()
        for item in batch.items
        if item.item_type == "adjustment"
    }
    for dispute in data.chargebacks:
        if dispute.status not in ("open", "lost"):
            continue
        deducted = dispute.dispute_id in settlement_disputes
        add_exception(
            exceptions, "CHARGEBACK_LOSS", "", dispute.dispute_id,
            dispute.amount,
            f"Chargeback {dispute.dispute_id} is {dispute.status} and "
            f"{'has already been deducted' if deducted else 'has not been deducted'} "
            f"from a settlement.",
            1, {"dispute": dispute.dispute_id},
        )

    matched_references = set(bank_credits)
    valid_references = {
        batch.utr for batch in data.settlement_batches.values()
    } | {
        remittance.remittance_ref for remittance in data.cod_remittances
    }
    for line in data.bank_lines:
        reference = bank_reference(line.narration)
        if reference and reference not in valid_references:
            add_exception(
                exceptions, "UNMATCHED_BANK_CREDIT", "", reference,
                line.credit,
                f"Bank credit {money(line.credit)} has narration reference {reference} "
                f"but matches no settlement or COD remittance.",
                3, {"bank_reference": reference},
            )

    # Tie-out: all expected money is either received, in transit, deducted, or explained.
    expected = sum(
        order.total for order in data.orders.values()
        if order.payment_method == "prepaid" and start <= order.created_at < end
    )
    expected += sum(
        order.total for order in data.orders.values()
        if order.payment_method == "cod"
        and order.delivered_at is not None
        and start <= order.delivered_at < end
    )
    deductions = sum(
        payment.fee + payment.tax for payment in captured
    )
    deductions += sum(refund.amount for refund in data.refunds if refund.status == "processed")
    deductions += sum(
        dispute.amount for dispute in data.chargebacks if dispute.status in ("open", "lost")
    )

    period_batch_ids = {
        batch.settlement_id for batch in data.settlement_batches.values()
        if start <= batch.settled_on < end
    }
    received = sum(
        bank_credits.get(batch.utr, 0)
        for batch in data.settlement_batches.values()
        if batch.settlement_id in period_batch_ids
    )
    period_cod_refs = {
        remittance.remittance_ref
        for remittance in data.cod_remittances
        if start <= remittance.remittance_date < end
    }
    received += sum(
        bank_credits.get(reference, 0) for reference in period_cod_refs
    )

    in_transit = sum(
        payment.amount for payment in captured
        if payment.created_at >= latest_settlement - timedelta(
            days=settings.settlement_lag_days
        )
    )
    in_transit += sum(
        order.total for order in data.orders.values()
        if order.payment_method == "cod"
        and order.delivered_at is not None
        and order.delivered_at + timedelta(days=settings.cod_sla_days) >= data.as_of
    )
    in_transit += sum(
        order.total for order in data.orders.values()
        if order.payment_method == "cod"
        and order.delivered_at is not None
        and order.order_id not in remitted_orders
        and order.delivered_at + timedelta(days=settings.cod_sla_days) >= data.as_of
    )
    exception_amount = sum(item.amount for item in exceptions)
    difference = expected - deductions - received - in_transit - exception_amount
    unexplained_items = []
    if difference:
        unexplained_items.append({
            "issue_type": "UNEXPLAINED_TIE_OUT_GAP",
            "amount": abs(difference),
            "explanation": (
                f"The tie-out has an unexplained "
                f"{'surplus' if difference > 0 else 'shortfall'} of "
                f"{money(abs(difference))} after expected, deductions, received, "
                f"in-transit, and exception amounts."
            ),
            "details": {
                "expected": expected,
                "deductions": deductions,
                "received": received,
                "in_transit": in_transit,
                "exceptions": exception_amount,
                "difference": difference,
                "formula": "expected - deductions - received - in_transit - exceptions",
            },
        })
    totals = {
        "expected": expected,
        "deductions": deductions,
        "received": received,
        "in_transit": in_transit,
        "exceptions": exception_amount,
        "difference": difference,
    }
    return ReconcileResult(
        exceptions=exceptions,
        totals=totals,
        out_of_period=out_of_period,
        unexplained_items=unexplained_items,
    )
