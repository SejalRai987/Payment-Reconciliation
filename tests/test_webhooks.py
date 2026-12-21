from datetime import datetime
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Base, SessionLocal, engine
from app.ingest import load_webhook_events, normalize
from app.main import app
from app.models import WebhookEvent
import app.main as main_module


def signed(body: bytes, secret: str = "test-secret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def event(event_id: str, event_type: str, payment_id: str, refund_id: str | None = None):
    data = {
        "gateway": "razorpay",
        "payment_id": payment_id,
        "order_id": "O1",
        "amount": 100.00,
    }
    if refund_id:
        data["refund_id"] = refund_id
    return {
        "id": event_id,
        "type": event_type,
        "created_at": "2026-11-01T00:00:00+05:30",
        "data": data,
    }


def setup_function() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    main_module.settings = Settings(webhook_secret="test-secret")


def teardown_function() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def post(client, payload, event_id="e1", signature=None, raw=None):
    body = raw if raw is not None else json.dumps(payload, separators=(",", ":")).encode()
    headers = {"X-Event-Id": event_id}
    if signature is not None:
        headers["X-Signature"] = signature
    return client.post("/webhooks/payments", content=body, headers=headers)


def test_valid_bad_missing_malformed_and_unknown() -> None:
    with TestClient(app) as client:
        payload = event("e1", "payment.captured", "P1")
        body = json.dumps(payload, separators=(",", ":")).encode()
        assert post(client, payload, signature=signed(body)).status_code == 200

        bad = post(client, payload, event_id="bad", signature="bad")
        assert bad.status_code == 401
        assert post(client, payload, event_id="missing").status_code == 401

        malformed = b"{bad json"
        assert post(
            client, {}, event_id="malformed", signature=signed(malformed), raw=malformed
        ).status_code == 400

        unknown = event("unknown", "payment.unknown", "P9")
        body = json.dumps(unknown, separators=(",", ":")).encode()
        assert post(client, unknown, event_id="unknown", signature=signed(body)).status_code == 200


def test_duplicate_event_id_and_business_key() -> None:
    with TestClient(app) as client:
        payload = event("e1", "payment.captured", "P1")
        body = json.dumps(payload, separators=(",", ":")).encode()
        assert post(client, payload, event_id="e1", signature=signed(body)).status_code == 200
        assert post(client, payload, event_id="e1", signature=signed(body)).status_code == 200

        payload2 = event("e2", "payment.captured", "P1")
        body2 = json.dumps(payload2, separators=(",", ":")).encode()
        assert post(client, payload2, event_id="e2", signature=signed(body2)).status_code == 200

    db = SessionLocal()
    rows = db.query(WebhookEvent).all()
    assert sum(row.status == "accepted" for row in rows) == 1
    assert sum(row.status == "duplicate" for row in rows) == 2
    db.close()


def test_out_of_order_captured_beats_failed() -> None:
    with TestClient(app) as client:
        captured = event("e1", "payment.captured", "P1")
        body = json.dumps(captured, separators=(",", ":")).encode()
        assert post(client, captured, event_id="e1", signature=signed(body)).status_code == 200
        failed = event("e2", "payment.failed", "P1")
        body = json.dumps(failed, separators=(",", ":")).encode()
        assert post(client, failed, event_id="e2", signature=signed(body)).status_code == 200

    db = SessionLocal()
    data = normalize({}, load_webhook_events(db))
    db.close()
    assert data.payments["P1"].status == "captured"


def test_refund_before_payment_is_linked_later() -> None:
    with TestClient(app) as client:
        refund = event("e1", "refund.processed", "P1", "R1")
        body = json.dumps(refund, separators=(",", ":")).encode()
        assert post(client, refund, event_id="e1", signature=signed(body)).status_code == 200
        payment = event("e2", "payment.captured", "P1")
        body = json.dumps(payment, separators=(",", ":")).encode()
        assert post(client, payment, event_id="e2", signature=signed(body)).status_code == 200

    db = SessionLocal()
    data = normalize({}, load_webhook_events(db))
    db.close()
    assert data.payments["P1"].status == "captured"
    assert data.refunds[0].refund_id == "R1"
