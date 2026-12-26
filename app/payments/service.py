"""Payment webhook signature and idempotent processing logic."""

import hashlib
import hmac
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.order import Order
from app.models.payment_event import PaymentWebhookEvent
from app.payments.schemas import PaymentEvent


def verify_signature(raw_body: bytes, supplied_signature: str | None) -> bool:
    if supplied_signature is None:
        return False
    signature = supplied_signature.strip()
    signed_payload = raw_body
    if signature.startswith("t="):
        fields: dict[str, str] = {}
        for field in signature.split(","):
            name, separator, value = field.strip().partition("=")
            if not separator or name in fields:
                return False
            fields[name] = value
        timestamp = fields.get("t")
        signature = fields.get("v1", "")
        if timestamp is None or not timestamp.isdigit() or not signature:
            return False
        signed_payload = timestamp.encode("ascii") + b"." + raw_body
    if signature.lower().startswith("sha256="):
        signature = signature[7:]
    expected = hmac.new(
        get_settings().payment_webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature.lower())


def process_payment_event(db: Session, event: PaymentEvent) -> Order:
    if db.query(PaymentWebhookEvent).filter_by(event_id=event.id).one_or_none() is not None:
        raise AppError("Payment event has already been processed", 409)

    order = db.query(Order).filter_by(id=event.data.order_id).with_for_update().one_or_none()
    if order is None:
        raise AppError("Order not found", 404)
    if order.cancelled_at is not None:
        raise AppError("Cancelled orders cannot be paid", 409)
    if order.total_amount is None:
        raise AppError("Order does not have a payable total", 409)
    if event.data.amount != order.total_amount:
        raise AppError("Payment amount does not match the order total", 409)
    if order.paid_at is not None:
        raise AppError("Order has already been paid", 409)

    order.paid_at = datetime.now(timezone.utc)
    db.add(
        PaymentWebhookEvent(
            event_id=event.id,
            order_id=order.id,
            amount=event.data.amount,
        )
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("Payment event has already been processed", 409) from exc
    db.refresh(order)
    return order
