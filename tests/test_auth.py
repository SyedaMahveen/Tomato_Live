import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.main import app
from app.models.user import User

ORDER_BODY = {"items": [{"product_id": "tomato-1", "quantity": 2, "unit_price": 50}]}


@pytest.fixture
def auth_client(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'auth-test.db'}")
    Base.metadata.create_all(engine)
    test_sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = test_sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client, test_sessions
    app.dependency_overrides.clear()
    engine.dispose()


def register(client, email, role="customer", password="TomatoPass123!"):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "role": role},
    )


def login(client, email, password="TomatoPass123!"):
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def pay_order(client, order_id, event_id="evt-role-order"):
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


def test_registration_hashes_password_and_login_returns_access_token(auth_client):
    client, sessions = auth_client
    response = register(client, "customer@example.com")

    assert response.status_code == 201
    with sessions() as db:
        stored_user = db.query(User).filter_by(email="customer@example.com").one()
        assert stored_user.password_hash != "TomatoPass123!"

    headers = login(client, "customer@example.com")
    assert headers["Authorization"].startswith("Bearer ")


def test_login_rejects_invalid_password(auth_client):
    client, _ = auth_client
    register(client, "customer@example.com")

    response = client.post(
        "/api/auth/login",
        json={"email": "customer@example.com", "password": "wrong-password"},
    )

    assert response.status_code == 401
    assert response.json() == {"error": {"message": "Invalid email or password"}}


def test_invalid_token_is_rejected_with_consistent_error(auth_client):
    client, _ = auth_client

    response = client.get("/api/orders/not-an-order", headers={"Authorization": "Bearer bad.token"})

    assert response.status_code == 401
    assert response.json() == {"error": {"message": "Invalid or expired access token"}}


def test_order_routes_require_authentication(auth_client):
    client, _ = auth_client

    response = client.post(
        "/api/orders", headers={"Idempotency-Key": "unauthenticated"}, json=ORDER_BODY
    )

    assert response.status_code == 401
    assert response.json() == {"error": {"message": "Authentication required"}}


def test_roles_scope_order_operations(auth_client):
    client, _ = auth_client
    customer = register(client, "customer@example.com").json()
    restaurant = register(client, "restaurant@example.com", role="restaurant").json()
    rider = register(client, "rider@example.com", role="rider").json()
    customer_headers = login(client, "customer@example.com")
    restaurant_headers = login(client, "restaurant@example.com")
    rider_headers = login(client, "rider@example.com")

    created = client.post(
        "/api/orders",
        headers={**customer_headers, "Idempotency-Key": "role-order"},
        json={**ORDER_BODY, "restaurant_id": restaurant["id"]},
    )
    assert created.status_code == 201
    order_id = created.json()["id"]
    assert pay_order(client, order_id).status_code == 200

    customer_status = client.post(
        f"/api/orders/{order_id}/status",
        headers=customer_headers,
        json={"status": "ACCEPTED"},
    )
    assert customer_status.status_code == 403

    assert client.get("/api/orders/restaurant/mine", headers=rider_headers).status_code == 403
    assert client.get("/api/orders/restaurant/mine", headers=restaurant_headers).status_code == 200
    assert client.post(
        f"/api/orders/{order_id}/status", headers=restaurant_headers, json={"status": "ACCEPTED"}
    ).status_code == 200
    assert client.post(
        f"/api/orders/{order_id}/status", headers=restaurant_headers, json={"status": "READY"}
    ).status_code == 200
    assert client.get("/api/orders/rider/available", headers=rider_headers).json()[0]["id"] == order_id
    assert client.post(f"/api/orders/{order_id}/claim", headers=rider_headers).status_code == 200
    assert client.post(
        f"/api/orders/{order_id}/status", headers=rider_headers, json={"status": "PICKED_UP"}
    ).status_code == 200
    assert client.post(
        f"/api/orders/{order_id}/status", headers=rider_headers, json={"status": "DELIVERED"}
    ).status_code == 200
    assert client.get(f"/api/orders/{order_id}", headers=customer_headers).json()["customer_id"] == customer["id"]


def test_admin_cannot_be_self_registered_and_role_set_is_exact(auth_client):
    client, _ = auth_client

    admin_response = register(client, "admin@example.com", role="admin")
    unknown_role = register(client, "other@example.com", role="vendor")

    assert admin_response.status_code == 403
    assert unknown_role.status_code == 422
