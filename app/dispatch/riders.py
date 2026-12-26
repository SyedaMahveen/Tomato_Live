"""Fresh rider locations exposed to dispatch assignment logic."""

from redis import Redis

from app.riders.service import get_online_rider_locations


def get_available_riders(redis: Redis) -> list[dict]:
    """Return riders whose Redis location update arrived within the last minute."""

    return get_online_rider_locations(redis)
