"""Authenticated rider location updates."""

from typing import Annotated

from fastapi import APIRouter, Depends
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.auth.schemas import Role
from app.auth.security import CurrentUser, require_roles
from app.core.errors import AppError
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.user import User
from app.dispatch.service import accept_rider_offer, list_rider_offers
from app.riders.schemas import RiderLocationResponse, RiderLocationUpdate
from app.riders.service import update_rider_location

router = APIRouter(prefix="/api/riders", tags=["riders"])
RedisClient = Annotated[Redis, Depends(get_redis)]
DbSession = Annotated[Session, Depends(get_db)]


def verify_rider_path_id(rider_id: str, user: User) -> None:
    if user.id != rider_id:
        raise AppError("Riders can access only their own offers and location", 403)


@router.post("/{rider_id}/location", response_model=RiderLocationResponse)
def post_location(
    rider_id: str,
    data: RiderLocationUpdate,
    redis: RedisClient,
    user: Annotated[User, Depends(require_roles(Role.RIDER))],
) -> dict:
    verify_rider_path_id(rider_id, user)
    try:
        return update_rider_location(redis, rider_id, data)
    except RedisError as exc:
        raise AppError("Rider location service is unavailable", 503) from exc


@router.get("/{rider_id}/offers")
def get_offers(
    rider_id: str,
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RIDER))],
) -> dict:
    verify_rider_path_id(rider_id, user)
    offers = list_rider_offers(db, rider_id)
    return {
        "offers": [
            {"offer_id": offer.id, "order_id": offer.order_id}
            for offer in offers
        ]
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    db: DbSession,
    redis: RedisClient,
    user: Annotated[User, Depends(require_roles(Role.RIDER))],
) -> dict:
    verify_rider_path_id(rider_id, user)
    try:
        offer = accept_rider_offer(db, redis, rider_id, offer_id)
    except RedisError as exc:
        raise AppError("Rider location service is unavailable", 503) from exc
    return {"offer_id": offer.id, "order_id": offer.order_id, "status": offer.status.lower()}
