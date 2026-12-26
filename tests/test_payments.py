import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.main import app
from app.models.order import Order
from app.models.payment_event import PaymentWebhookEvent

SECRET = b"whsec_aiopen_r2_test"


@pytest.fixture
def payment_client(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'payments-test.db'}")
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


def create_order(sessions, total=100):
    with sessions() as db:
        db.add(
            Order(
                idempotency_key="payment-test-order",
                request_data={
                    "customer_id": "payment-customer",
                    "items": [{"product_id": "tomato-1", "quantity": 2, "unit_price": 50}],
                },
                total_amount=total,
                status="PLACED",
            )
        )
        db.commit()
        return db.query(Order).filter_by(idempotency_key="payment-test-order").one().id


def signed_request(client, order_id, *, event_id="evt-payment-1", amount=100, raw_body=None, signature=None):
    if raw_body is None:
        raw_body = json.dumps(
            {
                "id": event_id,
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": amount},
            },
            separators=(",", ":"),
        ).encode()
    if signature is None:
        signature = hmac.new(SECRET, raw_body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Signature": signature},
    )


def test_valid_signature_marks_matching_order_as_paid(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions)

    response = signed_request(client, order_id)

    assert response.status_code == 200
    assert response.json()["received"] is True
    assert response.json()["order"]["paid_at"] is not None
    with sessions() as db:
        assert db.query(PaymentWebhookEvent).count() == 1


def test_timestamped_competition_signature_is_accepted(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions)
    payload = {
        "id": "evt-timestamped",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 100},
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(datetime.now(timezone.utc).timestamp()))
    digest = hmac.new(SECRET, timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()

    response = client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={digest}"},
    )

    assert response.status_code == 200
    assert response.json()["event_id"] == "evt-timestamped"


def test_invalid_signature_is_rejected_without_processing(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions)

    response = signed_request(client, order_id, signature="0" * 64)

    assert response.status_code == 401
    assert response.json() == {"error": {"message": "Invalid webhook signature"}}
    with sessions() as db:
        order = db.query(Order).filter_by(id=order_id).one()
        assert order.paid_at is None
        assert db.query(PaymentWebhookEvent).count() == 0


def test_signature_is_checked_against_exact_raw_body(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions)
    compact_body = json.dumps(
        {
            "id": "evt-raw-body",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 100},
        },
        separators=(",", ":"),
    ).encode()
    formatted_body = json.dumps(json.loads(compact_body)).encode()
    signature = hmac.new(SECRET, compact_body, hashlib.sha256).hexdigest()

    response = signed_request(
        client,
        order_id,
        raw_body=formatted_body,
        signature=signature,
    )

    assert response.status_code == 401


def test_duplicate_event_id_is_rejected_and_processed_only_once(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions)

    first = signed_request(client, order_id)
    duplicate = signed_request(client, order_id)

    assert first.status_code == 200
    assert duplicate.status_code == 409
    with sessions() as db:
        assert db.query(PaymentWebhookEvent).count() == 1


def test_incorrect_amount_is_rejected_without_marking_paid(payment_client):
    client, sessions = payment_client
    order_id = create_order(sessions, total=101)

    response = signed_request(client, order_id, amount=100)

    assert response.status_code == 409
    assert response.json() == {"error": {"message": "Payment amount does not match the order total"}}
    with sessions() as db:
        order = db.query(Order).filter_by(id=order_id).one()
        assert order.paid_at is None
        assert db.query(PaymentWebhookEvent).count() == 0


def test_malformed_event_is_rejected_safely(payment_client):
    client, sessions = payment_client

    response = signed_request(client, "irrelevant", raw_body=b'{"id":"missing-fields"}')

    assert response.status_code == 422
    assert response.json() == {"error": {"message": "Malformed payment event"}}
