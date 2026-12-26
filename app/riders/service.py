"""Redis GEO rider presence and location queries used by dispatch."""

import json
from datetime import datetime, timedelta, timezone

from redis import Redis

from app.riders.schemas import RiderLocationUpdate

RIDER_GEO_KEY = "tomato:riders:geo"
RIDER_COORDINATES_KEY = "tomato:riders:coordinates"
RIDER_LAST_UPDATE_KEY = "tomato:riders:last_update"
RIDER_SAMPLE_TIME_KEY = "tomato:riders:sample_time"
RIDER_OFFLINE_AFTER_SECONDS = 60
REDIS_GEO_MAX_LATITUDE = 85.05112878


def update_rider_location(
    redis: Redis,
    rider_id: str,
    location: RiderLocationUpdate,
    *,
    received_at: datetime | None = None,
) -> dict:
    """Atomically update Redis GEO coordinates and server-side liveness time."""

    received_at = received_at or datetime.now(timezone.utc)
    received_at = received_at.astimezone(timezone.utc)
    sample_time = location.timestamp.astimezone(timezone.utc)
    # Redis GEO uses a Mercator projection; retain exact pole coordinates separately.
    geo_latitude = max(-REDIS_GEO_MAX_LATITUDE, min(REDIS_GEO_MAX_LATITUDE, location.latitude))
    with redis.pipeline(transaction=True) as pipeline:
        pipeline.geoadd(
            RIDER_GEO_KEY,
            [location.longitude, geo_latitude, rider_id],
        )
        pipeline.hset(
            RIDER_COORDINATES_KEY,
            rider_id,
            json.dumps({"latitude": location.latitude, "longitude": location.longitude}),
        )
        pipeline.zadd(RIDER_LAST_UPDATE_KEY, {rider_id: received_at.timestamp()})
        pipeline.hset(RIDER_SAMPLE_TIME_KEY, rider_id, sample_time.isoformat())
        pipeline.execute()
    return {
        "rider_id": rider_id,
        "latitude": location.latitude,
        "longitude": location.longitude,
        "timestamp": sample_time,
        "last_updated_at": received_at,
        "online": True,
    }


def get_rider_location(
    redis: Redis,
    rider_id: str,
    *,
    now: datetime | None = None,
) -> dict | None:
    """Read one rider's coordinates and derive online status from last receipt."""

    position = redis.geopos(RIDER_GEO_KEY, rider_id)[0]
    last_update_score = redis.zscore(RIDER_LAST_UPDATE_KEY, rider_id)
    if position is None or last_update_score is None:
        return None
    sample_time_text = redis.hget(RIDER_SAMPLE_TIME_KEY, rider_id)
    coordinates_text = redis.hget(RIDER_COORDINATES_KEY, rider_id)
    if sample_time_text is None or coordinates_text is None:
        return None
    coordinates = json.loads(coordinates_text)
    received_at = datetime.fromtimestamp(last_update_score, timezone.utc)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    is_online = now - received_at < timedelta(seconds=RIDER_OFFLINE_AFTER_SECONDS)
    return {
        "rider_id": rider_id,
        "longitude": float(coordinates["longitude"]),
        "latitude": float(coordinates["latitude"]),
        "timestamp": datetime.fromisoformat(sample_time_text),
        "last_updated_at": received_at,
        "online": is_online,
    }


def is_rider_online(
    redis: Redis,
    rider_id: str,
    *,
    now: datetime | None = None,
) -> bool:
    location = get_rider_location(redis, rider_id, now=now)
    return location is not None and location["online"]


def get_online_rider_locations(
    redis: Redis,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Return fresh rider locations for dispatch without reading stale GEO members."""

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now.timestamp() - RIDER_OFFLINE_AFTER_SECONDS
    rider_ids = redis.zrangebyscore(RIDER_LAST_UPDATE_KEY, f"({cutoff}", "+inf")
    if not rider_ids:
        return []

    with redis.pipeline() as pipeline:
        for rider_id in rider_ids:
            pipeline.geopos(RIDER_GEO_KEY, rider_id)
            pipeline.hget(RIDER_SAMPLE_TIME_KEY, rider_id)
            pipeline.hget(RIDER_COORDINATES_KEY, rider_id)
        results = pipeline.execute()

    locations = []
    for index, rider_id in enumerate(rider_ids):
        result_offset = index * 3
        position = results[result_offset]
        sample_time_text = results[result_offset + 1]
        coordinates_text = results[result_offset + 2]
        if position is None or position[0] is None or sample_time_text is None or coordinates_text is None:
            continue
        coordinates = json.loads(coordinates_text)
        last_update_score = redis.zscore(RIDER_LAST_UPDATE_KEY, rider_id)
        if last_update_score is None:
            continue
        locations.append(
            {
                "rider_id": rider_id,
                "longitude": float(coordinates["longitude"]),
                "latitude": float(coordinates["latitude"]),
                "timestamp": datetime.fromisoformat(sample_time_text),
                "last_updated_at": datetime.fromtimestamp(last_update_score, timezone.utc),
                "online": True,
            }
        )
    return locations


def remove_rider_location(redis: Redis, rider_id: str) -> None:
    """Remove rider data from all location keys, primarily for controlled cleanup."""

    redis.pipeline(transaction=True).zrem(RIDER_LAST_UPDATE_KEY, rider_id).hdel(
        RIDER_SAMPLE_TIME_KEY, rider_id
    ).hdel(RIDER_COORDINATES_KEY, rider_id).zrem(RIDER_GEO_KEY, rider_id).execute()
