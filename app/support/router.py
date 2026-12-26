"""Authenticated, tool-grounded support answers for saved orders."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends
from redis import Redis
from sqlalchemy.orm import Session

from app.auth.schemas import Role
from app.auth.security import CurrentUser
from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import get_redis
from app.models.order import Order
from app.models.user import User
from app.support.ai import SupportLLMError, get_llm_intent
from app.support.schemas import SupportAskRequest, SupportAskResponse
from app.support.tools import OrderSupportTools

logger = logging.getLogger("tomato.support")
router = APIRouter(prefix="/api/support", tags=["support"])
DbSession = Annotated[Session, Depends(get_db)]
RedisClient = Annotated[Redis, Depends(get_redis)]


def _can_view_order(order: Order, user: User) -> bool:
    return user.role == Role.ADMIN.value or user.id in {
        order.request_data.get("customer_id"),
        order.restaurant_id,
        order.rider_id,
    }


def _fallback_intent(question: str) -> str:
    """Classify common question types without a provider."""

    normalized = question.casefold()
    if any(word in normalized for word in ("late", "delay", "why")):
        return "delay"
    intents = []
    if any(word in normalized for word in ("where", "location", "rider", "driver", "courier")):
        intents.append("location")
    if any(word in normalized for word in ("eta", "arrive", "when")):
        intents.append("eta")
    if any(word in normalized for word in ("status", "stage", "progress")):
        intents.append("status")
    if any(word in normalized for word in ("paid", "payment", "charge")):
        intents.append("payment")
    if any(word in normalized for word in ("total", "price", "cost", "amount")):
        intents.append("total")
    return intents[0] if len(intents) == 1 else "general"


def _location_text(location: dict) -> str:
    if not location["available"]:
        reasons = {
            "no_rider_assigned": "No rider is assigned yet, so a rider location is not available.",
            "no_location_update_received": "No rider location update has been received yet.",
            "location_service_unavailable": "The rider location service is unavailable right now.",
        }
        return reasons.get(location["reason"], "The rider location is unavailable right now.")
    coords = location["location"]
    state = "currently online" if location["online"] else "currently offline"
    freshness = "latest" if location["online"] else "last recorded"
    return (
        f"The {freshness} rider location is latitude {coords['lat']:.6f}, "
        f"longitude {coords['lng']:.6f}; the rider is {state}."
    )


def _delay_text(delay: dict) -> str:
    labels = {
        "order_cancelled": "the order is cancelled",
        "delivered": "the order is marked delivered",
        "not_ready_for_dispatch": "the order has not reached READY yet",
        "awaiting_rider_assignment": "the order is waiting for a rider assignment",
        "rider_offline": "the assigned rider is offline based on the last update",
        "rider_location_unavailable": "no current rider location is available",
        "dropoff_location_missing": "the drop-off location is missing, so ETA cannot be calculated",
        "delivery_in_progress": "the rider has a current location and an ETA is available",
        "order_not_found": "the order record is unavailable",
        "delay_reason_unknown": "the available records do not identify an operational blocker",
    }
    reason = delay["reason"]
    explanation = labels.get(reason, "the available records do not identify an operational blocker")
    return (
        f"Operations classification: {reason} ({explanation}). "
        "This does not confirm the order is late because no promised delivery deadline is stored."
    )


def _compose_answer(intent: str, facts: dict, *, fallback: bool) -> str:
    status = facts["order_status"]
    assignment = facts["rider_assignment"]
    location = facts["rider_location"]
    eta = facts["eta"]
    delay = facts["delay_classification"]
    prefix = "Fallback answer (AI provider unavailable or not configured). " if fallback else ""

    status_text = (
        f"Order {status['order_id']} is currently {status['status'].lower().replace('_', ' ')}."
        if status.get("available")
        else "The order status is unavailable."
    )
    assignment_text = (
        f"Rider {assignment['rider_id']} is assigned."
        if assignment.get("assigned")
        else "No rider is assigned yet."
    )
    eta_text = (
        f"The estimated arrival time is about {eta['eta_minutes']} minutes "
        f"({eta['eta_seconds']} seconds), using {eta['method']}."
        if eta.get("available")
        else f"An ETA is unavailable: {eta.get('reason', 'the required information is missing')}."
    )

    if intent == "status":
        body = status_text
    elif intent == "location":
        body = f"{assignment_text} {_location_text(location)}"
    elif intent == "eta":
        body = eta_text
    elif intent == "delay":
        body = _delay_text(delay)
    elif intent == "payment":
        body = "Payment is recorded as received." if status.get("paid") else "Payment is not recorded as received."
    elif intent == "total":
        total = status.get("total")
        body = f"The recorded order total is {total}." if total is not None else "The order total is not recorded."
    else:
        total = status.get("total")
        total_text = f"The recorded total is {total}." if total is not None else "The order total is not recorded."
        payment_text = "Payment is recorded as received." if status.get("paid") else "Payment is not recorded as received."
        body = " ".join((status_text, assignment_text, _location_text(location), eta_text, total_text, payment_text))
    return prefix + body


@router.post("/ask", response_model=SupportAskResponse)
def ask_about_order(
    data: SupportAskRequest,
    db: DbSession,
    redis: RedisClient,
    user: CurrentUser,
) -> dict:
    """Answer an authorized order question using DB/Redis tools and an optional LLM."""

    order = db.query(Order).filter_by(id=data.order_id).one_or_none()
    if order is None:
        raise AppError("Order not found", 404)
    if not _can_view_order(order, user):
        raise AppError("You do not have permission to ask about this order", 403)

    tools = OrderSupportTools(db, redis, order.id)
    facts = tools.collect()
    try:
        intent = get_llm_intent(data.question, facts, tools, get_settings())
        source = "llm"
    except SupportLLMError as exc:
        logger.warning("Support LLM unavailable; using grounded fallback (%s)", type(exc).__name__)
        intent = _fallback_intent(data.question)
        source = "fallback"

    location = facts["rider_location"]
    eta = facts["eta"]
    return {
        "answer": _compose_answer(intent, facts, fallback=source == "fallback"),
        "source": source,
        "delay_reason": facts["delay_classification"]["reason"],
        "order": {
            "id": order.id,
            "status": order.status,
            "total": order.total_amount,
            "paid": order.paid_at is not None,
            "rider_id": order.rider_id,
        },
        "tracking": {
            "rider_location": location.get("location") if location["available"] else None,
            "rider_online": location.get("online"),
            "eta_seconds": eta.get("eta_seconds"),
            "eta_minutes": eta.get("eta_minutes"),
            "distance_remaining_km": eta.get("distance_remaining_km"),
            "location_updated_at": location.get("last_updated_at"),
        },
    }
