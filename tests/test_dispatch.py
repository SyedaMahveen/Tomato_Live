"""Dispatch integration tests require real Redis and optionally PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import Base
from app.core.errors import AppError
from app.core.redis import get_redis_client
from app.dispatch.service import (
    OFFER_TIMEOUT_SECONDS,
    accept_rider_offer,
    process_dispatch_once,
)
from app.models.dispatch import DispatchJob, RiderOffer
from app.models.order import Order
from app.models.user import User
from app.orders.schemas import OrderStatus
from app.orders.service import advance_order
from app.riders.schemas import RiderLocationUpdate
from app.riders.service import remove_rider_location, update_rider_location


@pytest.fixture(scope="session")
def real_redis():
    redis = get_redis_client()
    try:
        redis.ping()
    except RedisError:
        redis.close()
        pytest.skip("Dispatch integration tests require a real Redis server")
    yield redis
    redis.close()


@pytest.fixture
def dispatch_case(tmp_path, real_redis):
    test_database_url = os.getenv("TEST_DATABASE_URL")
    if not test_database_url:
        configured_test_url = get_settings().test_database_url
        test_database_url = (
            configured_test_url.get_secret_value() if configured_test_url is not None else None
        )
    if test_database_url:
        engine = create_engine(test_database_url, pool_pre_ping=True)
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'dispatch-test.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    tracked_rider_ids = []
    tracked_user_ids = []
    tracked_order_ids = []

    def add_user(role, *, latitude=None, longitude=None, capacity=3):
        user = User(
            email=f"{uuid4()}@example.com",
            password_hash="unused-in-test",
            role=role,
            latitude=latitude,
            longitude=longitude,
            rider_capacity=capacity,
        )
        with sessions() as db:
            db.add(user)
            db.commit()
            db.refresh(user)
            user_id = user.id
        tracked_user_ids.append(user_id)
        if role == "rider":
            tracked_rider_ids.append(user_id)
        return user_id

    def add_order(restaurant_id, *, status="READY", rider_id=None):
        order = Order(
            idempotency_key=str(uuid4()),
            request_data={"customer_id": str(uuid4()), "items": []},
            restaurant_id=restaurant_id,
            rider_id=rider_id,
            total_amount=100,
            paid_at=datetime.now(timezone.utc),
            status=status,
        )
        with sessions() as db:
            db.add(order)
            db.flush()
            db.add(DispatchJob(order_id=order.id, status="PENDING"))
            db.commit()
            db.refresh(order)
            order_id = order.id
        tracked_order_ids.append(order_id)
        return order_id

    def locate(rider_id, latitude, longitude, *, received_at=None):
        sample_at = received_at or datetime.now(timezone.utc)
        update_rider_location(
            real_redis,
            rider_id,
            RiderLocationUpdate(latitude=latitude, longitude=longitude, timestamp=sample_at),
            received_at=sample_at,
        )

    yield {
        "redis": real_redis,
        "sessions": sessions,
        "add_user": add_user,
        "add_order": add_order,
        "locate": locate,
        "rider_ids": tracked_rider_ids,
    }

    with sessions() as db:
        for order_id in tracked_order_ids:
            db.query(RiderOffer).filter_by(order_id=order_id).delete(synchronize_session=False)
            db.query(DispatchJob).filter_by(order_id=order_id).delete(synchronize_session=False)
            db.query(Order).filter_by(id=order_id).delete(synchronize_session=False)
        db.query(User).filter(User.id.in_(tracked_user_ids)).delete(synchronize_session=False)
        db.commit()
    for rider_id in tracked_rider_ids:
        remove_rider_location(real_redis, rider_id)
    engine.dispose()


def offer_for_order(sessions, order_id):
    with sessions() as db:
        return db.query(RiderOffer).filter_by(order_id=order_id, status="PENDING").one()


def run_once(case, *, now=None):
    with case["sessions"]() as db:
        return process_dispatch_once(db, case["redis"], now=now)


def test_worker_idle_poll_checks_durable_queue_without_redis_access(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'dispatch-idle-test.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    redis = get_redis_client()
    try:
        with sessions() as db:
            assert process_dispatch_once(db, redis) is False
    finally:
        redis.close()
        engine.dispose()


def test_ready_transition_enqueues_dispatch_job_in_database_transaction(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'dispatch-enqueue-test.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with sessions() as db:
        restaurant = User(
            email="dispatch-restaurant@example.com",
            password_hash="unused-in-test",
            role="restaurant",
            latitude=19.076,
            longitude=72.8777,
        )
        db.add(restaurant)
        db.flush()
        order = Order(
            idempotency_key="dispatch-enqueue-order",
            request_data={"customer_id": "dispatch-customer", "items": []},
            restaurant_id=restaurant.id,
            total_amount=100,
            paid_at=datetime.now(timezone.utc),
            status="ACCEPTED",
        )
        db.add(order)
        db.commit()
        order_id = order.id

        advance_order(db, order_id, OrderStatus.READY)

        job = db.query(DispatchJob).filter_by(order_id=order_id).one()
        assert job.status == "PENDING"
        assert db.query(Order).filter_by(id=order_id).one().status == "READY"
    engine.dispose()


def test_dispatch_selects_nearest_online_rider(dispatch_case):
    case = dispatch_case
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    farther = case["add_user"]("rider", capacity=2)
    nearer = case["add_user"]("rider", capacity=2)
    case["locate"](farther, 19.08, 72.88)
    case["locate"](nearer, 19.0762, 72.8778)
    order_id = case["add_order"](restaurant_id)

    assert run_once(case, now=datetime.now(timezone.utc)) is True
    offer = offer_for_order(case["sessions"], order_id)
    assert offer.rider_id == nearer
    assert (offer.expires_at - offer.created_at).total_seconds() == OFFER_TIMEOUT_SECONDS


def test_timeout_expires_offer_and_moves_to_next_rider(dispatch_case):
    case = dispatch_case
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    first = case["add_user"]("rider", capacity=2)
    second = case["add_user"]("rider", capacity=2)
    case["locate"](first, 19.0761, 72.8778)
    case["locate"](second, 19.077, 72.878)
    order_id = case["add_order"](restaurant_id)
    now = datetime.now(timezone.utc)
    run_once(case, now=now)
    initial_offer = offer_for_order(case["sessions"], order_id)
    assert initial_offer.rider_id == first
    with case["sessions"]() as db:
        db.query(RiderOffer).filter_by(id=initial_offer.id).update(
            {RiderOffer.expires_at: now - timedelta(seconds=1)}
        )
        db.commit()

    assert run_once(case, now=now) is True
    assert run_once(case, now=now) is True

    with case["sessions"]() as db:
        offers = db.query(RiderOffer).filter_by(order_id=order_id).order_by(RiderOffer.created_at).all()
        assert offers[0].status == "EXPIRED"
        assert offers[1].rider_id == second
        assert offers[1].status == "PENDING"


def test_duplicate_acceptance_is_idempotent(dispatch_case):
    case = dispatch_case
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    rider_id = case["add_user"]("rider", capacity=2)
    case["locate"](rider_id, 19.0761, 72.8778)
    order_id = case["add_order"](restaurant_id)
    run_once(case)
    offer = offer_for_order(case["sessions"], order_id)

    with case["sessions"]() as db:
        first = accept_rider_offer(db, case["redis"], rider_id, offer.id)
    with case["sessions"]() as db:
        duplicate = accept_rider_offer(db, case["redis"], rider_id, offer.id)

    assert first.id == duplicate.id
    assert duplicate.status == "ACCEPTED"
    with case["sessions"]() as db:
        assert db.query(Order).filter_by(id=order_id).one().rider_id == rider_id


def test_capacity_limit_rejects_offer_acceptance(dispatch_case):
    case = dispatch_case
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    rider_id = case["add_user"]("rider", capacity=1)
    case["locate"](rider_id, 19.0761, 72.8778)
    active_order_id = case["add_order"](restaurant_id, status="PICKED_UP", rider_id=rider_id)
    offer_order_id = case["add_order"](restaurant_id)
    with case["sessions"]() as db:
        db.add(
            RiderOffer(
                order_id=offer_order_id,
                rider_id=rider_id,
                status="PENDING",
                offer_round=0,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            )
        )
        db.query(DispatchJob).filter_by(order_id=offer_order_id).update({DispatchJob.status: "OFFERED"})
        db.commit()
        offer = db.query(RiderOffer).filter_by(order_id=offer_order_id).one()

    with case["sessions"]() as db:
        with pytest.raises(AppError, match="Rider capacity has been reached"):
            accept_rider_offer(db, case["redis"], rider_id, offer.id)
    with case["sessions"]() as db:
        assert db.query(Order).filter_by(id=active_order_id).one().rider_id == rider_id
        assert db.query(Order).filter_by(id=offer_order_id).one().rider_id is None


def test_simultaneous_acceptance_of_one_offer_assigns_once(dispatch_case):
    case = dispatch_case
    if case["sessions"].kw["bind"].dialect.name != "postgresql":
        pytest.skip("Row-lock concurrency test requires PostgreSQL")
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    rider_id = case["add_user"]("rider", capacity=2)
    case["locate"](rider_id, 19.0761, 72.8778)
    order_id = case["add_order"](restaurant_id)
    run_once(case)
    offer = offer_for_order(case["sessions"], order_id)

    def accept():
        with case["sessions"]() as db:
            return accept_rider_offer(db, case["redis"], rider_id, offer.id).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: accept(), range(2)))

    assert results == ["ACCEPTED", "ACCEPTED"]
    with case["sessions"]() as db:
        assert db.query(Order).filter_by(id=order_id).one().rider_id == rider_id
        assert db.query(RiderOffer).filter_by(order_id=order_id, status="ACCEPTED").count() == 1


def test_simultaneous_distinct_offers_do_not_exceed_rider_capacity(dispatch_case):
    case = dispatch_case
    if case["sessions"].kw["bind"].dialect.name != "postgresql":
        pytest.skip("Row-lock capacity test requires PostgreSQL")
    restaurant_id = case["add_user"]("restaurant", latitude=19.076, longitude=72.8777)
    rider_id = case["add_user"]("rider", capacity=2)
    case["locate"](rider_id, 19.0761, 72.8778)
    order_ids = [case["add_order"](restaurant_id) for _ in range(2)]
    for _ in order_ids:
        run_once(case)
    offers = [offer_for_order(case["sessions"], order_id) for order_id in order_ids]
    assert all(offer.rider_id == rider_id for offer in offers)

    def accept(offer_id):
        with case["sessions"]() as db:
            return accept_rider_offer(db, case["redis"], rider_id, offer_id).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(accept, [offer.id for offer in offers]))

    assert results == ["ACCEPTED", "ACCEPTED"]
    with case["sessions"]() as db:
        assigned_count = (
            db.query(Order)
            .filter(Order.id.in_(order_ids), Order.rider_id == rider_id, Order.status == "READY")
            .count()
        )
        assert assigned_count == 2
        assert (
            db.query(Order)
            .filter(Order.rider_id == rider_id, Order.status.in_(("READY", "PICKED_UP")))
            .count()
            <= 2
        )
