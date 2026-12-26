"""Server-sent order tracking snapshots and live updates."""

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from typing import AsyncIterator

from redis import Redis
from redis.exceptions import RedisError

from app.core.database import SessionLocal
from app.models.order import Order
from app.riders.service import get_rider_location

TRACKING_POLL_SECONDS = 1.0
TRACKING_KEEPALIVE_SECONDS = 15.0
ESTIMATED_RIDER_SPEED_KMH = 20.0
TERMINAL_STATUSES = {"DELIVERED"}


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _can_view_order(order: Order, user_id: str, user_role: str) -> bool:
    return user_role == "admin" or user_id in {
        order.request_data.get("customer_id"),
        order.restaurant_id,
        order.rider_id,
    }


def _haversine_km(lat_a: float, lng_a: float, lat_b: float, lng_b: float) -> float:
    earth_radius_km = 6371.0088
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    delta_phi = math.radians(lat_b - lat_a)
    delta_lambda = math.radians(lng_b - lng_a)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi_a) * math.cos(phi_b) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(min(1.0, value)))


def read_tracking_snapshot(
    order_id: str,
    user_id: str,
    user_role: str,
    redis: Redis,
    *,
    now: datetime | None = None,
) -> dict | None:
    """Read fresh PostgreSQL order state and Redis rider position without a long DB session."""

    with SessionLocal() as db:
        order = db.query(Order).filter_by(id=order_id).one_or_none()
        if order is None or not _can_view_order(order, user_id, user_role):
            return None
        status = order.status
        rider_id = order.rider_id
        cancelled = order.cancelled_at is not None
        updated_at = _as_utc(order.updated_at)
        request_data = dict(order.request_data)

    now = _as_utc(now or datetime.now(timezone.utc))
    location = get_rider_location(redis, rider_id, now=now) if rider_id is not None else None
    rider_online = bool(location and location["online"])
    rider_location = (
        {"lat": location["latitude"], "lng": location["longitude"]}
        if location is not None
        else None
    )

    distance_km: float | None = None
    eta_seconds: int | None = None
    dropoff_lat = request_data.get("dropoff_lat")
    dropoff_lng = request_data.get("dropoff_lng")
    if (
        rider_online
        and rider_location is not None
        and isinstance(dropoff_lat, (int, float))
        and isinstance(dropoff_lng, (int, float))
    ):
        distance_km = _haversine_km(
            rider_location["lat"], rider_location["lng"], float(dropoff_lat), float(dropoff_lng)
        )
        eta_seconds = round(distance_km / ESTIMATED_RIDER_SPEED_KMH * 3600)

    event_times = [updated_at]
    if location is not None:
        event_times.append(_as_utc(location["last_updated_at"]))
    return {
        "order_id": order_id,
        "status": status,
        "rider_id": rider_id,
        "rider_location": rider_location,
        "rider_online": rider_online,
        "eta_seconds": eta_seconds,
        "eta_minutes": round(eta_seconds / 60, 1) if eta_seconds is not None else None,
        "distance_remaining_km": round(distance_km, 3) if distance_km is not None else None,
        "cancelled": cancelled,
        "timestamp": max(event_times).isoformat(),
    }


def _change_type(previous: dict | None, current: dict) -> str | None:
    if previous is None:
        return "snapshot"
    if previous["status"] != current["status"] or previous["cancelled"] != current["cancelled"]:
        return "order.status_changed"
    if previous["rider_id"] != current["rider_id"]:
        return "order.assigned"
    if (
        previous["rider_location"] != current["rider_location"]
        or previous["rider_online"] != current["rider_online"]
        or previous["eta_seconds"] != current["eta_seconds"]
    ):
        return "rider.location"
    return None


async def stream_order_tracking(
    order_id: str,
    user_id: str,
    user_role: str,
    redis: Redis,
) -> AsyncIterator[str]:
    """Emit an SSE snapshot and changed order/location data until the order is terminal."""

    previous: dict | None = None
    last_keepalive = time.monotonic()
    try:
        while True:
            try:
                current = await asyncio.to_thread(
                    read_tracking_snapshot, order_id, user_id, user_role, redis
                )
            except RedisError:
                yield "event: error\ndata: {\"error\":{\"message\":\"Tracking service unavailable\"}}\n\n"
                return
            if current is None:
                return

            change_type = _change_type(previous, current)
            if change_type is not None:
                event_name = "snapshot" if previous is None else "update"
                payload = {**current, "type": change_type}
                yield f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
                previous = current
                last_keepalive = time.monotonic()
                if current["status"] in TERMINAL_STATUSES or current["cancelled"]:
                    return
            elif time.monotonic() - last_keepalive >= TRACKING_KEEPALIVE_SECONDS:
                yield ": keepalive\n\n"
                last_keepalive = time.monotonic()

            await asyncio.sleep(TRACKING_POLL_SECONDS)
    finally:
        redis.close()
