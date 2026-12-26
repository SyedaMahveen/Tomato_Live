"""HTTP routes for order management."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.auth.schemas import Role
from app.auth.security import CurrentUser, get_user_from_access_token, require_roles
from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import get_redis_client
from app.models.user import User
from app.orders.schemas import OrderCreate, OrderResponse, OrderStatusUpdate
from app.orders.service import (
    advance_order,
    cancel_order,
    claim_order,
    create_order,
    get_order,
    list_restaurant_orders,
    list_rider_orders,
    serialize_order,
)
from app.orders.tracking import stream_order_tracking

router = APIRouter(prefix="/api/orders", tags=["orders"])
DbSession = Annotated[Session, Depends(get_db)]
tracking_bearer = HTTPBearer(auto_error=False)


def get_tracking_user(
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(tracking_bearer)],
    token: Annotated[str | None, Query(max_length=8192)] = None,
) -> User:
    """Authenticate SSE clients with a bearer header or native EventSource query token."""

    access_token = credentials.credentials if credentials is not None else token
    if access_token is None:
        raise AppError("Authentication required", 401)
    return get_user_from_access_token(access_token, db)


@router.post("", response_model=OrderResponse)
def post_order(
    data: OrderCreate,
    response: Response,
    db: DbSession,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    user: Annotated[User, Depends(require_roles(Role.CUSTOMER, Role.ADMIN))],
) -> dict:
    if data.restaurant_id is not None:
        restaurant = db.query(User).filter_by(id=data.restaurant_id).one_or_none()
        if restaurant is None or restaurant.role != Role.RESTAURANT.value:
            raise AppError("restaurant_id must identify a restaurant account", 422)
    data = data.model_copy(update={"customer_id": user.id})
    order, duplicate = create_order(db, idempotency_key, data)
    response.status_code = status.HTTP_200_OK if duplicate else status.HTTP_201_CREATED
    return serialize_order(order)


@router.get("/{order_id}", response_model=OrderResponse)
def read_order(order_id: str, db: DbSession, user: CurrentUser) -> dict:
    order = get_order(db, order_id)
    if user.role != Role.ADMIN.value and user.id not in {
        order.request_data.get("customer_id"), order.restaurant_id, order.rider_id
    }:
        raise AppError("You do not have permission to access this order", 403)
    return serialize_order(order)


@router.get("/{order_id}/track", response_class=StreamingResponse)
def track_order(
    order_id: str,
    db: DbSession,
    user: Annotated[User, Depends(get_tracking_user)],
) -> StreamingResponse:
    """Stream authorized order status and rider location changes as SSE."""

    order = get_order(db, order_id)
    if user.role != Role.ADMIN.value and user.id not in {
        order.request_data.get("customer_id"), order.restaurant_id, order.rider_id
    }:
        raise AppError("You do not have permission to track this order", 403)

    redis = get_redis_client()
    try:
        redis.ping()
    except RedisError as exc:
        redis.close()
        raise AppError("Tracking service unavailable", 503) from exc
    # Release the request session before the long-lived response starts. The
    # stream opens short-lived sessions for each snapshot instead.
    db.close()
    return StreamingResponse(
        stream_order_tracking(order_id, user.id, user.role, redis),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{order_id}/status", response_model=OrderResponse)
def post_status(
    order_id: str,
    data: OrderStatusUpdate,
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RESTAURANT, Role.RIDER, Role.ADMIN))],
) -> dict:
    order = get_order(db, order_id)
    if user.role == Role.RESTAURANT.value:
        if order.restaurant_id != user.id or data.status not in ("ACCEPTED", "READY"):
            raise AppError("Restaurant users can update only their orders through READY", 403)
    elif user.role == Role.RIDER.value:
        if order.rider_id != user.id or data.status not in ("PICKED_UP", "DELIVERED"):
            raise AppError("Rider users can update only their assigned deliveries", 403)
    return serialize_order(advance_order(db, order_id, data.status))


@router.post("/{order_id}/cancel", response_model=OrderResponse)
def post_cancel(
    order_id: str,
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.CUSTOMER, Role.ADMIN))],
) -> dict:
    order = get_order(db, order_id)
    if user.role != Role.ADMIN.value and order.request_data.get("customer_id") != user.id:
        raise AppError("Customers can cancel only their own orders", 403)
    return serialize_order(cancel_order(db, order_id))


@router.get("/restaurant/mine", response_model=list[OrderResponse], tags=["restaurant"])
def restaurant_orders(
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RESTAURANT))],
) -> list[dict]:
    return [serialize_order(order) for order in list_restaurant_orders(db, user.id)]


@router.get("/rider/available", response_model=list[OrderResponse], tags=["rider"])
def rider_orders(
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RIDER))],
) -> list[dict]:
    return [serialize_order(order) for order in list_rider_orders(db, user.id)]


@router.post("/{order_id}/claim", response_model=OrderResponse, tags=["rider"])
def rider_claim_order(
    order_id: str,
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RIDER))],
) -> dict:
    return serialize_order(claim_order(db, order_id, user.id))
