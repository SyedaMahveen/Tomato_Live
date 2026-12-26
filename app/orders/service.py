"""Order creation, idempotency, and state transition rules."""

from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.dispatch import DispatchJob, RiderOffer
from app.models.order import Order, utc_now
from app.models.user import User
from app.orders.schemas import OrderCreate, OrderStatus

NEXT_STATUS = {
    OrderStatus.PLACED: OrderStatus.ACCEPTED,
    OrderStatus.ACCEPTED: OrderStatus.READY,
    OrderStatus.READY: OrderStatus.PICKED_UP,
    OrderStatus.PICKED_UP: OrderStatus.DELIVERED,
}
PRE_PICKUP_STATUSES = {
    OrderStatus.PLACED,
    OrderStatus.ACCEPTED,
    OrderStatus.READY,
}


def serialize_order(order: Order) -> dict:
    return {
        "id": order.id,
        "customer_id": order.request_data["customer_id"],
        "items": order.request_data["items"],
        "restaurant_id": order.restaurant_id,
        "rider_id": order.rider_id,
        "total_amount": order.total_amount,
        "total": order.total_amount,
        "paid_at": order.paid_at,
        "status": order.status,
        "cancelled_at": order.cancelled_at,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def create_order(db: Session, key: str, data: OrderCreate) -> tuple[Order, bool]:
    """Return the order for a key, inserting it once; bool says it already existed."""

    request_data = data.model_dump(mode="json")
    existing = db.query(Order).filter_by(idempotency_key=key).one_or_none()
    if existing is not None:
        if existing.request_data != request_data:
            raise AppError("Idempotency-Key was already used for a different order", 409)
        return existing, True

    order = Order(
        idempotency_key=key,
        request_data=request_data,
        restaurant_id=data.restaurant_id,
        total_amount=(
            sum(item.unit_price * item.quantity for item in data.items if item.unit_price is not None)
            if all(item.unit_price is not None for item in data.items)
            else None
        ),
        status=OrderStatus.PLACED.value,
    )
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request may have inserted the same unique key after our lookup.
        db.rollback()
        existing = db.query(Order).filter_by(idempotency_key=key).one_or_none()
        if existing is None:
            raise
        if existing.request_data != request_data:
            raise AppError("Idempotency-Key was already used for a different order", 409)
        return existing, True
    db.refresh(order)
    return order, False


def get_order(db: Session, order_id: str, *, lock: bool = False) -> Order:
    query = db.query(Order).filter_by(id=order_id)
    if lock:
        query = query.with_for_update()
    order = query.one_or_none()
    if order is None:
        raise AppError("Order not found", 404)
    return order


def advance_order(db: Session, order_id: str, requested: OrderStatus) -> Order:
    order = get_order(db, order_id, lock=True)
    if order.cancelled_at is not None:
        raise AppError("Cancelled orders cannot change status", 409)
    if order.paid_at is None:
        raise AppError("Order must be paid before its status can advance", 409)
    current = OrderStatus(order.status)
    if NEXT_STATUS.get(current) != requested:
        raise AppError(f"Invalid status transition: {current} -> {requested}", 409)
    order.status = requested.value
    if requested == OrderStatus.READY:
        db.add(DispatchJob(order_id=order.id))
    db.commit()
    db.refresh(order)
    return order


def cancel_order(db: Session, order_id: str) -> Order:
    dispatch_job = db.query(DispatchJob).filter_by(order_id=order_id).with_for_update().one_or_none()
    pending_offers = (
        db.query(RiderOffer)
        .filter_by(order_id=order_id, status="PENDING")
        .order_by(RiderOffer.id)
        .with_for_update()
        .all()
    )
    order = get_order(db, order_id, lock=True)
    if order.cancelled_at is not None:
        return order
    if OrderStatus(order.status) not in PRE_PICKUP_STATUSES:
        raise AppError("Orders can only be cancelled before pickup", 409)
    order.cancelled_at = utc_now()
    if dispatch_job is not None and dispatch_job.status != "CANCELLED":
        dispatch_job.status = "CANCELLED"
        for offer in pending_offers:
            offer.status = "EXPIRED"
    db.commit()
    db.refresh(order)
    return order


def list_restaurant_orders(db: Session, restaurant_id: str) -> list[Order]:
    return db.query(Order).filter_by(restaurant_id=restaurant_id).order_by(Order.created_at.desc()).all()


def list_rider_orders(db: Session, rider_id: str) -> list[Order]:
    return (
        db.query(Order)
        .filter(
            Order.paid_at.is_not(None),
            Order.cancelled_at.is_(None),
            or_(Order.rider_id == rider_id, (Order.status == "READY") & (Order.rider_id.is_(None))),
        )
        .order_by(Order.created_at.desc())
        .all()
    )


def claim_order(db: Session, order_id: str, rider_id: str) -> Order:
    dispatch_job = db.query(DispatchJob).filter_by(order_id=order_id).with_for_update().one_or_none()
    pending_offers = (
        db.query(RiderOffer)
        .filter_by(order_id=order_id, status="PENDING")
        .order_by(RiderOffer.id)
        .with_for_update()
        .all()
    )
    order = get_order(db, order_id, lock=True)
    if order.status != OrderStatus.READY.value or order.cancelled_at is not None or order.paid_at is None:
        raise AppError("Only ready orders can be claimed", 409)
    if order.rider_id is not None and order.rider_id != rider_id:
        raise AppError("Order has already been claimed", 409)
    already_assigned = order.rider_id == rider_id
    rider = db.query(User).filter_by(id=rider_id, role="rider").with_for_update().one_or_none()
    if rider is None:
        raise AppError("Rider account not found", 404)
    active = db.query(Order).filter(
        Order.rider_id == rider_id,
        Order.status.in_(("READY", "PICKED_UP")),
        Order.cancelled_at.is_(None),
    ).count()
    reserved = db.query(RiderOffer).filter(
        RiderOffer.rider_id == rider_id,
        RiderOffer.status == "PENDING",
        RiderOffer.expires_at > utc_now(),
    ).count()
    has_current_reservation = any(
        offer.rider_id == rider_id and offer.expires_at > utc_now() for offer in pending_offers
    )
    capacity_increase = 0 if already_assigned or has_current_reservation else 1
    if active + reserved + capacity_increase > rider.rider_capacity:
        raise AppError("Rider capacity has been reached", 409)
    order.rider_id = rider_id
    if dispatch_job is not None:
        dispatch_job.status = "ASSIGNED"
        for offer in pending_offers:
            offer.status = "EXPIRED"
    db.commit()
    db.refresh(order)
    return order
