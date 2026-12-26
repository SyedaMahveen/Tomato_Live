"""Tests for competition tracking, support, and evaluation actor endpoints."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth.security import create_access_token, get_current_user
from app.core.config import Settings, get_settings
from app.core.database import Base, get_db
from app.core.redis import get_redis, get_redis_client
from app.main import app
from app.models.order import Order
from app.models.user import User
from app.orders import router as order_router
from app.orders import tracking
from app.riders.service import get_rider_location, remove_rider_location, update_rider_location
from app.riders.schemas import RiderLocationUpdate


@pytest.fixture
def api_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mandatory-api-test.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    owner_id = str(uuid4())
    with sessions() as db:
        db.add(
            User(
                id=owner_id,
                email="mandatory-owner@example.test",
                password_hash="test-only",
                role="customer",
            )
        )
        db.commit()

    actor = {"user": User(
        id=owner_id,
        email="mandatory-owner@example.test",
        password_hash="test-only",
        role="customer",
    )}

    def override_db():
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: actor["user"]
    app.dependency_overrides[order_router.get_tracking_user] = lambda: actor["user"]
    with TestClient(app) as client:
        yield client, sessions, owner_id, actor
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture
def real_redis():
    redis = get_redis_client()
    try:
        redis.ping()
    except RedisError:
        redis.close()
        pytest.skip("Endpoint integration tests require the configured real Redis server")
    yield redis
    redis.close()


def test_support_answer_uses_real_order_status_and_total(api_database, monkeypatch):
    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"support-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                total_amount=325,
                paid_at=datetime.now(timezone.utc),
                status="READY",
            )
        )
        db.commit()

    response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Show the full order summary."},
    )

    assert response.status_code == 200
    assert response.json()["order"] == {
        "id": order_id,
        "status": "READY",
        "total": 325,
        "paid": True,
        "rider_id": None,
    }
    assert "ready" in response.json()["answer"].lower()
    assert "325" in response.json()["answer"]
    assert response.json()["source"] == "fallback"
    assert response.json()["delay_reason"] == "awaiting_rider_assignment"
    assert response.json()["tracking"]["rider_location"] is None

    payment_answer = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Was my payment received?"},
    )
    assert payment_answer.status_code == 200
    assert "payment is recorded as received" in payment_answer.json()["answer"].lower()
    assert "total" not in payment_answer.json()["answer"].lower()


def test_support_uses_llm_tool_calls_for_current_eta(api_database, real_redis, monkeypatch):
    from pwdlib import PasswordHash

    import app.support.ai as support_ai
    from app.core.config import get_settings
    from app.riders.service import remove_rider_location, update_rider_location

    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email=f"support-rider-{rider_id}@example.test",
                password_hash=PasswordHash.recommended().hash("support-test-password"),
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"ai-support-{order_id}",
                request_data={
                    "customer_id": owner_id,
                    "items": [],
                    "dropoff_lat": 19.086,
                    "dropoff_lng": 72.8877,
                },
                restaurant_id=None,
                rider_id=rider_id,
                total_amount=325,
                paid_at=now,
                status="PICKED_UP",
            )
        )
        db.commit()
    update_rider_location(
        real_redis,
        rider_id,
        RiderLocationUpdate(latitude=19.076, longitude=72.8777, timestamp=now),
        received_at=now,
    )
    monkeypatch.setattr(get_settings(), "support_llm_api_key", SecretStr("test-only-key"))
    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def fake_post(url, *, headers, json, timeout):
        calls.append({"url": url, "headers": headers, "body": json, "timeout": timeout})
        if len(calls) == 1:
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "support-tool-1",
                                        "type": "function",
                                        "function": {"name": "get_eta", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        assert any(tool["function"]["name"] == "get_rider_location" for tool in json["tools"])
        tool_message = next(message for message in json["messages"] if message["role"] == "tool")
        assert '"eta_seconds":' in tool_message["content"]
        return FakeResponse({"choices": [{"message": {"content": '{"intent":"eta"}'}}]})

    monkeypatch.setattr(support_ai.httpx, "post", fake_post)
    try:
        response = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "When will the rider arrive?"},
        )
    finally:
        remove_rider_location(real_redis, rider_id)

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "llm"
    assert body["tracking"]["rider_location"] == {"lat": 19.076, "lng": 72.8777}
    assert body["tracking"]["eta_seconds"] is not None
    assert "estimated arrival time" in body["answer"].lower()
    assert "test-only-key" not in response.text
    assert len(calls) == 2


def test_support_delay_answer_explains_missing_rider_and_eta(api_database, monkeypatch):
    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"missing-support-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                status="READY",
            )
        )
        db.commit()

    response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Why is my order late?"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "fallback"
    assert body["delay_reason"] == "awaiting_rider_assignment"
    assert "waiting for a rider assignment" in body["answer"]
    assert "does not confirm the order is late" in body["answer"]
    assert body["tracking"]["eta_seconds"] is None


def test_support_where_answer_uses_recorded_redis_location_and_eta(
    api_database, real_redis, monkeypatch
):
    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email=f"support-where-rider-{rider_id}@example.test",
                password_hash="test-only",
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"support-where-{order_id}",
                request_data={
                    "customer_id": owner_id,
                    "items": [],
                    "dropoff_lat": 19.086,
                    "dropoff_lng": 72.8877,
                },
                rider_id=rider_id,
                status="PICKED_UP",
            )
        )
        db.commit()
    update_rider_location(
        real_redis,
        rider_id,
        RiderLocationUpdate(latitude=19.076, longitude=72.8777, timestamp=now),
        received_at=now,
    )
    try:
        response = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Where is my order?"},
        )
    finally:
        remove_rider_location(real_redis, rider_id)

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "fallback"
    assert body["order"]["status"] == "PICKED_UP"
    assert body["order"]["rider_id"] == rider_id
    assert body["tracking"]["rider_location"] == {"lat": 19.076, "lng": 72.8777}
    assert body["tracking"]["rider_online"] is True
    assert body["tracking"]["eta_seconds"] is not None
    assert "latitude 19.076000, longitude 72.877700" in body["answer"]


def test_support_never_invents_missing_rider_location_or_eta(
    api_database, real_redis, monkeypatch
):
    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email=f"support-missing-rider-{rider_id}@example.test",
                password_hash="test-only",
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"support-missing-location-{order_id}",
                request_data={
                    "customer_id": owner_id,
                    "items": [],
                    "dropoff_lat": 19.086,
                    "dropoff_lng": 72.8877,
                },
                rider_id=rider_id,
                status="PICKED_UP",
            )
        )
        db.commit()
    remove_rider_location(real_redis, rider_id)

    where_response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Where is my order?"},
    )
    eta_response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "When will it arrive?"},
    )

    assert where_response.status_code == eta_response.status_code == 200
    where_body = where_response.json()
    eta_body = eta_response.json()
    assert where_body["source"] == eta_body["source"] == "fallback"
    assert where_body["order"]["status"] == "PICKED_UP"
    assert where_body["order"]["rider_id"] == rider_id
    assert where_body["tracking"]["rider_location"] is None
    assert where_body["tracking"]["rider_online"] is None
    assert where_body["tracking"]["eta_seconds"] is None
    assert "no rider location update has been received yet" in where_body["answer"].lower()
    assert "latitude" not in where_body["answer"].lower()
    assert "longitude" not in where_body["answer"].lower()
    assert eta_body["tracking"]["eta_seconds"] is None
    assert "eta is unavailable" in eta_body["answer"].lower()
    assert "minutes" not in eta_body["answer"].lower()
    assert where_body["delay_reason"] == "rider_location_unavailable"


def test_support_delay_classification_reports_missing_dropoff_without_eta(
    api_database, real_redis, monkeypatch
):
    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email=f"support-no-dropoff-rider-{rider_id}@example.test",
                password_hash="test-only",
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"support-no-dropoff-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                rider_id=rider_id,
                status="PICKED_UP",
            )
        )
        db.commit()
    update_rider_location(
        real_redis,
        rider_id,
        RiderLocationUpdate(latitude=19.076, longitude=72.8777, timestamp=now),
        received_at=now,
    )
    try:
        response = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Why is it late?"},
        )
    finally:
        remove_rider_location(real_redis, rider_id)

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "fallback"
    assert body["delay_reason"] == "dropoff_location_missing"
    assert body["tracking"]["rider_location"] == {"lat": 19.076, "lng": 72.8777}
    assert body["tracking"]["eta_seconds"] is None
    assert "drop-off location is missing" in body["answer"]
    assert "does not confirm the order is late" in body["answer"]


def test_support_delay_classification_reports_stale_rider_as_offline(
    api_database, real_redis, monkeypatch
):
    from app.riders.service import RIDER_LAST_UPDATE_KEY

    monkeypatch.setattr(get_settings(), "support_llm_api_key", None)
    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email=f"support-offline-rider-{rider_id}@example.test",
                password_hash="test-only",
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"support-offline-{order_id}",
                request_data={
                    "customer_id": owner_id,
                    "items": [],
                    "dropoff_lat": 19.086,
                    "dropoff_lng": 72.8877,
                },
                rider_id=rider_id,
                status="PICKED_UP",
            )
        )
        db.commit()
    update_rider_location(
        real_redis,
        rider_id,
        RiderLocationUpdate(latitude=19.076, longitude=72.8777, timestamp=now),
        received_at=now,
    )
    real_redis.zadd(
        RIDER_LAST_UPDATE_KEY,
        {rider_id: (now - timedelta(seconds=61)).timestamp()},
    )
    try:
        response = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Why is it late?"},
        )
    finally:
        remove_rider_location(real_redis, rider_id)

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "fallback"
    assert body["delay_reason"] == "rider_offline"
    assert body["tracking"]["rider_location"] == {"lat": 19.076, "lng": 72.8777}
    assert body["tracking"]["rider_online"] is False
    assert body["tracking"]["eta_seconds"] is None
    assert "assigned rider is offline" in body["answer"]
    assert "does not confirm the order is late" in body["answer"]


def test_support_provider_failure_returns_grounded_fallback(api_database, monkeypatch):
    import httpx

    import app.support.ai as support_ai
    from app.core.config import get_settings

    client, sessions, owner_id, _ = api_database
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"provider-failure-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                status="ACCEPTED",
            )
        )
        db.commit()

    monkeypatch.setattr(get_settings(), "support_llm_api_key", SecretStr("test-only-key"))
    monkeypatch.setattr(
        support_ai.httpx,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("provider unavailable")),
    )
    response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "What is the order status?"},
    )

    assert response.status_code == 200
    assert response.json()["source"] == "fallback"
    assert "fallback answer" in response.json()["answer"].lower()
    assert "accepted" in response.json()["answer"].lower()


def test_support_rejects_other_customers_and_missing_orders(api_database):
    client, sessions, owner_id, actor = api_database
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"private-support-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                status="PLACED",
            )
        )
        db.commit()
    actor["user"] = User(
        id=str(uuid4()),
        email="other-customer@example.test",
        password_hash="test-only",
        role="customer",
    )

    forbidden = client.post(
        "/api/support/ask", json={"order_id": order_id, "question": "What is the status?"}
    )
    missing = client.post(
        "/api/support/ask", json={"order_id": str(uuid4()), "question": "What is the status?"}
    )

    assert forbidden.status_code == 403
    assert missing.status_code == 404


def test_tracking_sends_sse_snapshot_with_database_order_and_redis_location(
    api_database, real_redis, monkeypatch
):
    client, sessions, owner_id, _ = api_database
    rider_id = str(uuid4())
    order_id = str(uuid4())
    timestamp = datetime.now(timezone.utc)
    with sessions() as db:
        db.add(
            User(
                id=rider_id,
                email="tracking-rider@example.test",
                password_hash="test-only",
                role="rider",
            )
        )
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"tracking-{order_id}",
                request_data={
                    "customer_id": owner_id,
                    "items": [],
                    "dropoff_lat": 19.1,
                    "dropoff_lng": 72.9,
                },
                rider_id=rider_id,
                total_amount=200,
                paid_at=timestamp,
                status="DELIVERED",
            )
        )
        db.commit()
    update_rider_location(
        real_redis,
        rider_id,
        RiderLocationUpdate(latitude=19.076, longitude=72.8777, timestamp=timestamp),
        received_at=timestamp,
    )
    monkeypatch.setattr(tracking, "SessionLocal", sessions)
    monkeypatch.setattr(order_router, "get_redis_client", lambda: real_redis)

    response = client.get(f"/api/orders/{order_id}/track")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: snapshot" in response.text
    event_data = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    snapshot = json.loads(event_data)
    assert snapshot["type"] == "snapshot"
    assert snapshot["order_id"] == order_id
    assert snapshot["status"] == "DELIVERED"
    assert snapshot["rider_location"] == {"lat": 19.076, "lng": 72.8777}
    assert snapshot["rider_online"] is True
    assert snapshot["eta_seconds"] is not None
    remove_rider_location(real_redis, rider_id)


def test_tracking_rejects_non_owner(api_database):
    client, sessions, owner_id, actor = api_database
    order_id = str(uuid4())
    with sessions() as db:
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"private-track-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                status="READY",
            )
        )
        db.commit()
    actor["user"] = User(
        id=str(uuid4()), email="not-owner@example.test", password_hash="test-only", role="customer"
    )

    response = client.get(f"/api/orders/{order_id}/track")

    assert response.status_code == 403


def test_tracking_accepts_native_eventsource_query_token(api_database, real_redis, monkeypatch):
    client, sessions, owner_id, _ = api_database
    order_id = str(uuid4())
    with sessions() as db:
        owner = db.query(User).filter_by(id=owner_id).one()
        token, _ = create_access_token(owner)
        db.add(
            Order(
                id=order_id,
                idempotency_key=f"eventsource-track-{order_id}",
                request_data={"customer_id": owner_id, "items": []},
                status="DELIVERED",
            )
        )
        db.commit()
    app.dependency_overrides.pop(order_router.get_tracking_user)
    monkeypatch.setattr(tracking, "SessionLocal", sessions)
    monkeypatch.setattr(order_router, "get_redis_client", lambda: real_redis)

    response = client.get(f"/api/orders/{order_id}/track", params={"token": token})

    assert response.status_code == 200
    assert "event: snapshot" in response.text
    assert f'"order_id":"{order_id}"' in response.text


def test_tracking_stream_emits_updates_and_closes_on_delivery(monkeypatch):
    first = {
        "order_id": "order-track-test",
        "status": "READY",
        "rider_id": None,
        "rider_location": None,
        "rider_online": False,
        "eta_seconds": None,
        "eta_minutes": None,
        "distance_remaining_km": None,
        "cancelled": False,
        "timestamp": "2026-12-25T00:00:00+00:00",
    }
    assigned = {**first, "rider_id": "rider-track-test"}
    delivered = {**assigned, "status": "DELIVERED"}
    snapshots = iter((first, assigned, delivered))

    class ClosableRedis:
        def close(self):
            return None

    monkeypatch.setattr(tracking, "read_tracking_snapshot", lambda *args: next(snapshots, None))
    monkeypatch.setattr(tracking, "TRACKING_POLL_SECONDS", 0)

    async def collect():
        return [event async for event in tracking.stream_order_tracking(
            "order-track-test", "customer-track-test", "customer", ClosableRedis()
        )]

    events = asyncio.run(collect())

    assert len(events) == 3
    assert events[0].startswith("event: snapshot\n")
    assert '"type":"order.assigned"' in events[1]
    assert '"type":"order.status_changed"' in events[2]


def test_eval_actors_are_flagged_and_return_exact_actor_shape(api_database, real_redis, monkeypatch):
    client, sessions, _, _ = api_database
    rider_ids: list[str] = []
    monkeypatch.setattr(get_settings(), "enable_eval_endpoints", False)
    app.dependency_overrides[get_redis] = lambda: real_redis
    payload = {
        "riders": 2,
        "restaurants": 1,
        "customers": 2,
        "near": {"lat": 19.076, "lng": 72.8777},
        "rider_capacity": 2,
    }

    disabled = client.post("/api/eval/actors", json=payload)
    assert disabled.status_code == 404

    monkeypatch.setattr(get_settings(), "enable_eval_endpoints", True)
    enabled = client.post("/api/eval/actors", json=payload)

    assert enabled.status_code == 200
    body = enabled.json()
    assert set(body) == {"riders", "restaurants", "customers"}
    assert len(body["riders"]) == 2
    assert len(body["restaurants"]) == 1
    assert len(body["customers"]) == 2
    assert all(set(actor) == {"id", "token", "capacity"} for actor in body["riders"])
    assert all(set(actor) == {"id", "token"} for actor in body["restaurants"] + body["customers"])
    assert all(actor["capacity"] == 2 for actor in body["riders"])

    for role_group, role in (("riders", "rider"), ("restaurants", "restaurant"), ("customers", "customer")):
        for actor in body[role_group]:
            claims = jwt.decode(actor["token"], get_settings().jwt_secret_key, algorithms=["HS256"])
            assert claims["sub"] == actor["id"]
            assert claims["role"] == role
    rider_ids = [actor["id"] for actor in body["riders"]]
    assert all(get_rider_location(real_redis, rider_id)["online"] for rider_id in rider_ids)
    with sessions() as db:
        all_actor_ids = rider_ids + [actor["id"] for actor in body["restaurants"] + body["customers"]]
        assert db.query(User).filter(User.id.in_(all_actor_ids)).count() == 5
    for rider_id in rider_ids:
        remove_rider_location(real_redis, rider_id)


def test_eval_flag_uses_enable_eval_endpoints_environment_variable(monkeypatch):
    monkeypatch.setenv("ENABLE_EVAL_ENDPOINTS", "true")

    settings = Settings(_env_file=None)

    assert settings.enable_eval_endpoints is True
