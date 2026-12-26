import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth.security import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.user import User

ORDER_BODY = {
    "customer_id": "customer-1",
    "items": [{"product_id": "tomato-1", "quantity": 2, "unit_price": 50}],
}


@pytest.fixture
def client(tmp_path):
    # A temporary on-disk database keeps test state isolated and exercises real SQL persistence.
    engine = create_engine(f"sqlite:///{tmp_path / 'orders-test.db'}")
    Base.metadata.create_all(engine)
    test_sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = test_sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id="admin-test", email="admin@example.test", password_hash="test-only", role="admin"
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()


def create_order(client, key="order-key-1"):
    return client.post("/api/orders", headers={"Idempotency-Key": key}, json=ORDER_BODY)


def pay_order(client, order_id, event_id="evt-order-test"):
    payload = {
        "id": event_id,
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 100},
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode()
    signature = hmac.new(b"whsec_aiopen_r2_test", raw_body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Signature": signature},
    )


def test_order_can_follow_every_valid_transition(client):
    created = create_order(client)
    assert created.status_code == 201
    assert created.json()["total"] == created.json()["total_amount"] == 100
    order_id = created.json()["id"]
    assert created.json()["status"] == "PLACED"
    assert pay_order(client, order_id).status_code == 200

    for state in ("ACCEPTED", "READY", "PICKED_UP", "DELIVERED"):
        response = client.post(f"/api/orders/{order_id}/status", json={"status": state})
        assert response.status_code == 200
        assert response.json()["status"] == state

    fetched = client.get(f"/api/orders/{order_id}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "DELIVERED"


def test_invalid_transition_is_rejected(client):
    order_id = create_order(client).json()["id"]
    assert pay_order(client, order_id).status_code == 200

    response = client.post(f"/api/orders/{order_id}/status", json={"status": "READY"})

    assert response.status_code == 409
    assert response.json()["error"]["message"].startswith("Invalid status transition")


def test_unpaid_order_cannot_advance(client):
    order_id = create_order(client).json()["id"]

    response = client.post(f"/api/orders/{order_id}/status", json={"status": "ACCEPTED"})

    assert response.status_code == 409
    assert response.json()["error"]["message"] == "Order must be paid before its status can advance"


def test_duplicate_idempotency_key_returns_one_order(client):
    first = create_order(client)
    second = create_order(client)

    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]


def test_reusing_idempotency_key_with_different_body_conflicts(client):
    create_order(client)
    different_body = {**ORDER_BODY, "items": [{"product_id": "tomato-2", "quantity": 2}]}

    response = client.post(
        "/api/orders",
        headers={"Idempotency-Key": "order-key-1"},
        json=different_body,
    )

    assert response.status_code == 409


def test_cancellation_allowed_before_pickup_and_blocks_later_changes(client):
    order_id = create_order(client).json()["id"]
    cancelled = client.post(f"/api/orders/{order_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled_at"] is not None

    status_response = client.post(
        f"/api/orders/{order_id}/status", json={"status": "ACCEPTED"}
    )
    assert status_response.status_code == 409


def test_cancellation_is_rejected_after_pickup(client):
    order_id = create_order(client).json()["id"]
    assert pay_order(client, order_id).status_code == 200
    for state in ("ACCEPTED", "READY", "PICKED_UP"):
        client.post(f"/api/orders/{order_id}/status", json={"status": state})

    response = client.post(f"/api/orders/{order_id}/cancel")

    assert response.status_code == 409
