from datetime import datetime, timezone
from uuid import uuid4
import hashlib
import hmac
import json

from fastapi import HTTPException, Request
from sqlalchemy import select

from app.config import Settings
from app.models import WebhookEvent


def business_key(event: dict) -> str:
    data = event.get("data", {})
    return "|".join([
        str(data.get("gateway", "")),
        str(event.get("type", "")),
        str(data.get("payment_id", "")),
        str(data.get("refund_id", "")),
    ])


def store_rejected(db, event_id: str, raw_body: bytes, received_at: datetime) -> None:
    db.add(WebhookEvent(
        event_id=f"rejected-{uuid4()}",
        business_key=f"rejected:{event_id}",
        raw_body=raw_body.decode("utf-8", errors="replace"),
        received_at=received_at,
        status="rejected",
    ))
    db.commit()


async def handle_webhook(request: Request, db, settings: Settings):
    raw_body = await request.body()
    received_at = datetime.now(timezone.utc)
    event_id = request.headers.get("X-Event-Id", "")
    signature = request.headers.get("X-Signature", "")
    expected = hmac.new(
        settings.webhook_secret.encode(), raw_body, hashlib.sha256
    ).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        store_rejected(db, event_id, raw_body, received_at)
        raise HTTPException(status_code=401, detail="Bad webhook signature")

    try:
        event = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        store_rejected(db, event_id, raw_body, received_at)
        raise HTTPException(status_code=400, detail="Malformed webhook JSON")

    key = business_key(event)
    existing = db.execute(
        select(WebhookEvent).where(
            (WebhookEvent.event_id == event_id) | (WebhookEvent.business_key == key)
        )
    ).scalars().first()
    if existing:
        db.add(WebhookEvent(
            event_id=f"duplicate-{uuid4()}",
            business_key=key,
            raw_body=raw_body.decode("utf-8", errors="replace"),
            received_at=received_at,
            status="duplicate",
        ))
        db.commit()
        return {"status": "duplicate"}

    db.add(WebhookEvent(
        event_id=event_id or f"event-{uuid4()}",
        business_key=key,
        raw_body=raw_body.decode("utf-8", errors="replace"),
        received_at=received_at,
        status="accepted",
    ))
    db.commit()
    return {"status": "accepted"}
