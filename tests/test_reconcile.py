from datetime import datetime, timedelta

from app.config import IST, Settings
from app.ingest import (
    BankLine, Chargeback, CodRemittance, NormalizedData, Order, Payment,
    Refund, SettlementBatch, SettlementItem,
)
from app.reconcile import reconcile


def dt(day: int = 1, hour: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=IST)


def empty_data() -> NormalizedData:
    return NormalizedData(
        orders={}, payments={}, settlement_batches={}, bank_lines=[],
        refunds=[], chargebacks=[], cod_remittances=[], webhook_events=[],
        as_of=dt(20),
    )


def issue_types(data: NormalizedData) -> set[str]:
    return {item.issue_type for item in reconcile(data, "2026-11", Settings()).exceptions}


def test_paid_order_payment_failed() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "prepaid", "paid", "delivered", dt())
    assert "PAID_ORDER_PAYMENT_FAILED" in issue_types(data)


def test_duplicate_payment() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "prepaid", "paid", "delivered", dt())
    data.payments["P1"] = Payment("P1", "O1", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    data.payments["P2"] = Payment("P2", "O1", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    assert "DUPLICATE_PAYMENT" in issue_types(data)


def test_amount_mismatch() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "prepaid", "paid", "delivered", dt())
    data.payments["P1"] = Payment("P1", "O1", "razorpay", 9000, "captured", dt(), sources={"gateway_file"})
    assert "AMOUNT_MISMATCH" in issue_types(data)


def test_payment_without_order() -> None:
    data = empty_data()
    data.payments["P1"] = Payment("P1", "UNKNOWN", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    assert "PAYMENT_WITHOUT_ORDER" in issue_types(data)


def test_payment_not_settled() -> None:
    data = empty_data()
    data.payments["P1"] = Payment("P1", "O1", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    assert "PAYMENT_NOT_SETTLED" in issue_types(data)


def test_settlement_not_in_bank() -> None:
    data = empty_data()
    data.settlement_batches["S1"] = SettlementBatch(
        "S1", "UTR1", dt(1), 10000,
        [SettlementItem("S1", "payment", "P1", 10000, 0, 0, dt(1), "UTR1")],
    )
    assert "SETTLEMENT_NOT_IN_BANK" in issue_types(data)


def test_settlement_short_credit() -> None:
    data = empty_data()
    data.settlement_batches["S1"] = SettlementBatch(
        "S1", "UTR1", dt(1), 10000,
        [SettlementItem("S1", "payment", "P1", 10000, 0, 0, dt(1), "UTR1")],
    )
    data.bank_lines.append(BankLine(dt(10), "NEFT/UTR1/BANK", 9000))
    assert "SETTLEMENT_SHORT_CREDIT" in issue_types(data)


def test_refund_failed() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "cod", "partially_refunded", "delivered", dt())
    data.refunds.append(Refund("R1", "razorpay", "O1", "P1", 5000, "failed", dt()))
    assert "REFUND_FAILED" in issue_types(data)


def test_cod_short_remittance() -> None:
    data = empty_data()
    data.cod_remittances.append(CodRemittance("AWB1", "O1", 10000, 9000, "REM1", dt()))
    assert "COD_SHORT_REMITTANCE" in issue_types(data)


def test_cod_not_remitted() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "cod", "pending", "delivered", dt())
    assert "COD_NOT_REMITTED" in issue_types(data)


def test_chargeback_loss() -> None:
    data = empty_data()
    data.chargebacks.append(Chargeback("D1", "razorpay", "P1", 5000, "open"))
    assert "CHARGEBACK_LOSS" in issue_types(data)


def test_traps_do_not_create_exceptions() -> None:
    data = empty_data()
    data.orders["NONE"] = Order("NONE", dt(), 0, "none", "pending", "delivered", dt())
    data.orders["DUP"] = Order("DUP", dt(), 10000, "prepaid", "paid", "delivered", dt())
    data.payments["P1"] = Payment("P1", "DUP", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    data.payments["P2"] = Payment("P2", "DUP", "razorpay", 10000, "captured", dt(), sources={"gateway_file"})
    data.refunds.append(Refund("R1", "razorpay", "DUP", "P2", 10000, "processed", dt()))
    data.chargebacks.append(Chargeback("D1", "razorpay", "P1", 5000, "won"))
    types = issue_types(data)
    assert "DUPLICATE_PAYMENT" not in types
    assert "CHARGEBACK_LOSS" not in types
    assert "PAID_ORDER_PAYMENT_FAILED" not in types


def test_cod_within_sla_is_not_exception() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(15), 10000, "cod", "pending", "delivered", dt(15))
    data.as_of = dt(20)
    assert "COD_NOT_REMITTED" not in issue_types(data)


def test_webhook_settlement_capture_is_valid() -> None:
    data = empty_data()
    data.orders["O1"] = Order("O1", dt(), 10000, "prepaid", "paid", "delivered", dt())
    data.payments["P1"] = Payment(
        "P1", "O1", "razorpay", 10000, "captured", dt(),
        sources={"webhook", "settlement"},
    )
    data.settlement_batches["S1"] = SettlementBatch(
        "S1", "UTR1", dt(2), 10000,
        [SettlementItem("S1", "payment", "P1", 10000, 0, 0, dt(2), "UTR1")],
    )
    assert "PAYMENT_NOT_SETTLED" not in issue_types(data)


def test_next_period_payment_is_out_of_period() -> None:
    data = empty_data()
    data.payments["P1"] = Payment(
        "P1", "O1", "razorpay", 10000, "captured",
        datetime(2026, 12, 1, tzinfo=IST), sources={"gateway_file"},
    )
    result = reconcile(data, "2026-11", Settings())
    assert not result.exceptions
    assert result.out_of_period[0]["payment_id"] == "P1"
