"""Feature-flagged actor provisioning for the competition evaluator."""

import secrets
from datetime import datetime, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.security import create_access_token, hash_password
from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import AppError
from app.models.user import User
from app.eval_actors.schemas import Actor, EvalActorsRequest, EvalActorsResponse, RiderActor
from app.riders.schemas import RiderLocationUpdate
from app.riders.service import remove_rider_location, update_rider_location
from app.core.redis import get_redis

router = APIRouter(prefix="/api/eval", tags=["evaluation"])
DbSession = Annotated[Session, Depends(get_db)]
RedisClient = Annotated[Redis, Depends(get_redis)]


def _cleanup_rider_locations(redis: Redis, rider_ids: list[str]) -> None:
    for rider_id in rider_ids:
        try:
            remove_rider_location(redis, rider_id)
        except RedisError:
            pass


@router.post("/actors", response_model=EvalActorsResponse)
def create_eval_actors(data: EvalActorsRequest, db: DbSession, redis: RedisClient) -> dict:
    """Create evaluator actors and seed rider/restaurant coordinates near a point."""

    if not get_settings().enable_eval_endpoints:
        raise AppError("Not Found", 404)

    password_hash = hash_password(secrets.token_urlsafe(32))
    actors: dict[str, list[User]] = {"riders": [], "restaurants": [], "customers": []}
    now = datetime.now(timezone.utc)
    role_counts = (
        ("riders", "rider", data.riders),
        ("restaurants", "restaurant", data.restaurants),
        ("customers", "customer", data.customers),
    )

    try:
        for actor_group, role, count in role_counts:
            for _ in range(count):
                user = User(
                    email=f"eval-{role}-{uuid4()}@tomato.invalid",
                    password_hash=password_hash,
                    role=role,
                    latitude=data.near.lat if role == "restaurant" else None,
                    longitude=data.near.lng if role == "restaurant" else None,
                    rider_capacity=data.rider_capacity if role == "rider" else get_settings().rider_capacity,
                )
                db.add(user)
                actors[actor_group].append(user)
        db.flush()

        for rider in actors["riders"]:
            update_rider_location(
                redis,
                rider.id,
                RiderLocationUpdate(
                    latitude=data.near.lat,
                    longitude=data.near.lng,
                    timestamp=now,
                ),
                received_at=now,
            )
        db.commit()
    except RedisError as exc:
        db.rollback()
        _cleanup_rider_locations(redis, [user.id for user in actors["riders"] if user.id])
        raise AppError("Evaluation actors require Redis to be available", 503) from exc
    except SQLAlchemyError:
        db.rollback()
        _cleanup_rider_locations(redis, [user.id for user in actors["riders"] if user.id])
        raise

    def token_for(user: User) -> str:
        return create_access_token(user)[0]

    return {
        "riders": [
            {"id": user.id, "token": token_for(user), "capacity": user.rider_capacity}
            for user in actors["riders"]
        ],
        "restaurants": [{"id": user.id, "token": token_for(user)} for user in actors["restaurants"]],
        "customers": [{"id": user.id, "token": token_for(user)} for user in actors["customers"]],
    }
