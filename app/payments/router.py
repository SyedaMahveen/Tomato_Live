"""Signed payment provider webhook endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.errors import AppError
from app.orders.service import serialize_order
from app.payments.schemas import PaymentEvent
from app.payments.service import process_payment_event, verify_signature

router = APIRouter(prefix="/api/payments", tags=["payments"])
DbSession = Annotated[Session, Depends(get_db)]


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    db: DbSession,
    signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> dict:
    raw_body = await request.body()
    if not verify_signature(raw_body, signature):
        raise AppError("Invalid webhook signature", 401)
    try:
        event = PaymentEvent.model_validate_json(raw_body)
    except ValidationError as exc:
        raise AppError("Malformed payment event", 422) from exc

    order = process_payment_event(db, event)
    return {"received": True, "event_id": event.id, "order": serialize_order(order)}
