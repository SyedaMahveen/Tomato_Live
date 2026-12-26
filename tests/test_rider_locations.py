from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth.security import create_access_token
from app.core.database import Base, get_db
from app.core.redis import get_redis, get_redis_client
from app.dispatch.riders import get_available_riders
from app.main import app
from app.models.user import User
from app.riders.service import (
    RIDER_LAST_UPDATE_KEY,
    get_rider_location,
    remove_rider_location,
)


@pytest.fixture
def rider_client(tmp_path):
    redis = get_redis_client()
    engine = create_engine(f"sqlite:///{tmp_path / 'rider-locations-test.db'}")
    Base.metadata.create_all(engine)
    test_sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    tracked_rider_ids = []

    def override_get_db():
        db = test_sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: redis
    with TestClient(app) as test_client:
        yield test_client, test_sessions, redis, tracked_rider_ids
    app.dependency_overrides.clear()
    for rider_id in tracked_rider_ids:
        try:
            remove_rider_location(redis, rider_id)
        except RedisError:
            pass
    redis.close()
    engine.dispose()


def create_user(sessions, role="rider"):
    user = User(
        email=f"{uuid4()}@example.com",
        password_hash="test-only-unused",
        role=role,
    )
    with sessions() as db:
        db.add(user)
        db.commit()
        db.refresh(user)
        user_id = user.id
    return user_id, create_access_token(user)[0]


def update_payload(latitude=19.076, longitude=72.8777, timestamp=None):
    return {
        "latitude": latitude,
        "longitude": longitude,
        "timestamp": (timestamp or datetime.now(timezone.utc)).isoformat(),
    }


def require_real_redis(redis):
    try:
        redis.ping()
    except RedisError:
        pytest.skip("Rider location integration tests require a real Redis server")


def test_valid_location_update_is_stored_in_redis_geo_and_dispatch(rider_client):
    client, sessions, redis, tracked_ids = rider_client
    require_real_redis(redis)
    rider_id, token = create_user(sessions)
    tracked_ids.append(rider_id)

    response = client.post(
        f"/api/riders/{rider_id}/location",
        headers={"Authorization": f"Bearer {token}"},
        json=update_payload(),
    )

    assert response.status_code == 200
    assert response.json()["rider_id"] == rider_id
    assert response.json()["online"] is True
    stored = get_rider_location(redis, rider_id)
    assert stored is not None
    assert stored["latitude"] == pytest.approx(19.076, abs=0.001)
    assert stored["longitude"] == pytest.approx(72.8777, abs=0.001)
    assert rider_id in {item["rider_id"] for item in get_available_riders(redis)}


def test_online_rider_list_handles_multiple_real_redis_members(rider_client):
    client, sessions, redis, tracked_ids = rider_client
    require_real_redis(redis)
    rider_tokens = [create_user(sessions) for _ in range(2)]
    tracked_ids.extend(rider_id for rider_id, _ in rider_tokens)
    timestamp = datetime.now(timezone.utc)

    for index, (rider_id, token) in enumerate(rider_tokens):
        response = client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {token}"},
            json=update_payload(
                latitude=19.076 + index * 0.001,
                longitude=72.8777 + index * 0.001,
                timestamp=timestamp,
            ),
        )
        assert response.status_code == 200

    available_ids = {rider["rider_id"] for rider in get_available_riders(redis)}
    assert {rider_id for rider_id, _ in rider_tokens}.issubset(available_ids)


@pytest.mark.parametrize(
    "latitude,longitude",
    [(90.01, 0), (-90.01, 0), (0, 180.01), (0, -180.01)],
)
def test_invalid_coordinates_are_rejected(rider_client, latitude, longitude):
    client, sessions, _, tracked_ids = rider_client
    rider_id, token = create_user(sessions)
    tracked_ids.append(rider_id)

    response = client.post(
        f"/api/riders/{rider_id}/location",
        headers={"Authorization": f"Bearer {token}"},
        json=update_payload(latitude=latitude, longitude=longitude),
    )

    assert response.status_code == 422
    assert response.json()["error"]["message"] == "Request validation failed"


def test_rider_cannot_update_another_riders_location(rider_client):
    client, sessions, redis, tracked_ids = rider_client
    owner_id, _ = create_user(sessions)
    other_id, other_token = create_user(sessions)
    tracked_ids.extend((owner_id, other_id))

    response = client.post(
        f"/api/riders/{owner_id}/location",
        headers={"Authorization": f"Bearer {other_token}"},
        json=update_payload(),
    )

    assert response.status_code == 403


def test_rider_goes_offline_after_sixty_seconds_without_updates(rider_client):
    client, sessions, redis, tracked_ids = rider_client
    require_real_redis(redis)
    rider_id, token = create_user(sessions)
    tracked_ids.append(rider_id)
    response = client.post(
        f"/api/riders/{rider_id}/location",
        headers={"Authorization": f"Bearer {token}"},
        json=update_payload(),
    )
    assert response.status_code == 200

    redis.zadd(RIDER_LAST_UPDATE_KEY, {rider_id: (datetime.now(timezone.utc) - timedelta(seconds=61)).timestamp()})

    stored = get_rider_location(redis, rider_id)
    assert stored is not None
    assert stored["online"] is False
    assert rider_id not in {item["rider_id"] for item in get_available_riders(redis)}
