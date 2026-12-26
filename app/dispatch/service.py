"""Durable PostgreSQL dispatch queue and safe rider-offer lifecycle."""

from datetime import datetime, timedelta, timezone

from redis import Redis
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.dispatch import DispatchJob, RiderOffer
from app.models.order import Order
from app.models.user import User
from app.riders.service import RIDER_LAST_UPDATE_KEY, RIDER_OFFLINE_AFTER_SECONDS

OFFER_TIMEOUT_SECONDS = 30
ACTIVE_ORDER_STATUSES = ("READY", "PICKED_UP")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _active_assignment_count(db: Session, rider_id: str) -> int:
    return (
        db.query(Order)
        .filter(
            Order.rider_id == rider_id,
            Order.status.in_(ACTIVE_ORDER_STATUSES),
            Order.cancelled_at.is_(None),
        )
        .count()
    )


def _pending_offer_count(db: Session, rider_id: str, now: datetime) -> int:
    return (
        db.query(RiderOffer)
        .filter(
            RiderOffer.rider_id == rider_id,
            RiderOffer.status == "PENDING",
            RiderOffer.expires_at > now,
        )
        .count()
    )


def _expire_offer(db: Session, offer: RiderOffer, job: DispatchJob, now: datetime) -> None:
    offer.status = "EXPIRED"
    job.status = "PENDING"
    job.next_attempt_at = now


def process_dispatch_once(
    db: Session,
    redis: Redis,
    *,
    now: datetime | None = None,
) -> bool:
    """Process one expired offer or one due dispatch job; return whether work ran."""

    now = _utc(now or datetime.now(timezone.utc))
    expired_offer_exists = db.query(RiderOffer.id).filter(
        RiderOffer.order_id == DispatchJob.order_id,
        RiderOffer.status == "PENDING",
        RiderOffer.expires_at <= now,
    ).exists()
    job = (
        db.query(DispatchJob)
        .filter(
            or_(
                and_(DispatchJob.status == "PENDING", DispatchJob.next_attempt_at <= now),
                and_(DispatchJob.status == "OFFERED", expired_offer_exists),
            )
        )
        .order_by(DispatchJob.created_at)
        .with_for_update(skip_locked=True)
        .first()
    )
    if job is None:
        return False

    if job.status == "OFFERED":
        expired = (
            db.query(RiderOffer)
            .filter(
                RiderOffer.order_id == job.order_id,
                RiderOffer.status == "PENDING",
                RiderOffer.expires_at <= now,
            )
            .order_by(RiderOffer.expires_at)
            .with_for_update()
            .first()
        )
        if expired is None:
            db.rollback()
            return False
        _expire_offer(db, expired, job, now)
        db.commit()
        return True

    order = db.query(Order).filter_by(id=job.order_id).with_for_update().one_or_none()
    if order is None or order.status != "READY" or order.cancelled_at is not None or order.paid_at is None:
        job.status = "CANCELLED"
        db.commit()
        return True

    restaurant = db.query(User).filter_by(id=order.restaurant_id, role="restaurant").one_or_none()
    if restaurant is None or restaurant.latitude is None or restaurant.longitude is None:
        job.offer_round += 1
        job.next_attempt_at = now + timedelta(seconds=get_settings().dispatch_retry_seconds)
        db.commit()
        return True

    radius_km = get_settings().dispatch_radius_km
    nearby_ids = redis.geosearch(
        "tomato:riders:geo",
        longitude=restaurant.longitude,
        latitude=restaurant.latitude,
        radius=radius_km,
        unit="km",
        sort="ASC",
    )
    previously_offered = {
        rider_id
        for (rider_id,) in db.query(RiderOffer.rider_id)
        .filter_by(order_id=order.id, offer_round=job.offer_round)
        .all()
    }
    online_after = now.timestamp() - RIDER_OFFLINE_AFTER_SECONDS

    for rider_id in nearby_ids:
        if rider_id in previously_offered:
            continue
        last_update = redis.zscore(RIDER_LAST_UPDATE_KEY, rider_id)
        if last_update is None or last_update <= online_after:
            continue
        rider = db.query(User).filter_by(id=rider_id, role="rider").one_or_none()
        if rider is None:
            continue
        occupied = _active_assignment_count(db, rider_id)
        reserved = _pending_offer_count(db, rider_id, now)
        if occupied + reserved >= rider.rider_capacity:
            continue

        db.add(
            RiderOffer(
                order_id=order.id,
                rider_id=rider_id,
                status="PENDING",
                offer_round=job.offer_round,
                created_at=now,
                expires_at=now + timedelta(seconds=OFFER_TIMEOUT_SECONDS),
            )
        )
        job.status = "OFFERED"
        db.commit()
        return True

    job.offer_round += 1
    job.next_attempt_at = now + timedelta(seconds=get_settings().dispatch_retry_seconds)
    db.commit()
    return True


def list_rider_offers(db: Session, rider_id: str, *, now: datetime | None = None) -> list[RiderOffer]:
    now = _utc(now or datetime.now(timezone.utc))
    return (
        db.query(RiderOffer)
        .filter(
            RiderOffer.rider_id == rider_id,
            RiderOffer.status == "PENDING",
            RiderOffer.expires_at > now,
        )
        .order_by(RiderOffer.created_at)
        .all()
    )


def accept_rider_offer(
    db: Session,
    redis: Redis,
    rider_id: str,
    offer_id: str,
    *,
    now: datetime | None = None,
) -> RiderOffer:
    now = _utc(now or datetime.now(timezone.utc))
    offer_reference = db.query(RiderOffer.order_id, RiderOffer.rider_id).filter_by(id=offer_id).one_or_none()
    if offer_reference is None:
        raise AppError("Rider offer not found", 404)
    if offer_reference.rider_id != rider_id:
        raise AppError("This offer belongs to another rider", 403)
    job = db.query(DispatchJob).filter_by(order_id=offer_reference.order_id).with_for_update().one()
    offer = (
        db.query(RiderOffer)
        .filter_by(id=offer_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if offer is None:
        raise AppError("Rider offer not found", 404)
    if offer.status == "ACCEPTED":
        return offer
    if offer.status != "PENDING":
        raise AppError("Rider offer is no longer available", 409)
    if job.status != "OFFERED":
        raise AppError("Order is no longer waiting on a rider offer", 409)

    if _utc(offer.expires_at) <= now:
        _expire_offer(db, offer, job, now)
        db.commit()
        raise AppError("Rider offer has expired", 409)

    rider = db.query(User).filter_by(id=rider_id, role="rider").with_for_update().one_or_none()
    if rider is None:
        raise AppError("Rider account not found", 404)
    order = db.query(Order).filter_by(id=offer.order_id).with_for_update().one_or_none()
    if (
        order is None
        or order.status != "READY"
        or order.cancelled_at is not None
        or (order.rider_id is not None and order.rider_id != rider_id)
    ):
        raise AppError("Order is no longer available for dispatch", 409)

    occupied = _active_assignment_count(db, rider_id)
    reserved = _pending_offer_count(db, rider_id, now)
    if occupied + reserved > rider.rider_capacity:
        _expire_offer(db, offer, job, now)
        db.commit()
        raise AppError("Rider capacity has been reached", 409)
    last_update = redis.zscore(RIDER_LAST_UPDATE_KEY, rider_id)
    if last_update is None or last_update <= now.timestamp() - RIDER_OFFLINE_AFTER_SECONDS:
        _expire_offer(db, offer, job, now)
        db.commit()
        raise AppError("Rider is offline", 409)

    offer.status = "ACCEPTED"
    offer.accepted_at = now
    order.rider_id = rider_id
    job.status = "ASSIGNED"
    db.commit()
    db.refresh(offer)
    return offer
