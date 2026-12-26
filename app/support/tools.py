"""Bounded database and Redis tools for authorized order support requests."""

import math

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.models.order import Order
from app.orders.tracking import ESTIMATED_RIDER_SPEED_KMH
from app.riders.service import get_rider_location


def _haversine_km(lat_a: float, lng_a: float, lat_b: float, lng_b: float) -> float:
    earth_radius_km = 6371.0088
    phi_a = math.radians(lat_a)
    phi_b = math.radians(lat_b)
    delta_phi = math.radians(lat_b - lat_a)
    delta_lng = math.radians(lng_b - lng_a)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi_a) * math.cos(phi_b) * math.sin(delta_lng / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(min(1.0, value)))


class OrderSupportTools:
    """Expose only the already-authorized order to the LLM tool-call loop."""

    def __init__(self, db: Session, redis: Redis, order_id: str):
        self.db = db
        self.redis = redis
        self.order_id = order_id

    def _order(self) -> Order | None:
        return self.db.query(Order).filter_by(id=self.order_id).one_or_none()

    def get_order_status(self) -> dict:
        order = self._order()
        if order is None:
            return {"available": False, "reason": "order_not_found"}
        return {
            "available": True,
            "order_id": order.id,
            "status": order.status,
            "cancelled": order.cancelled_at is not None,
            "total": order.total_amount,
            "paid": order.paid_at is not None,
            "updated_at": order.updated_at.isoformat() if order.updated_at else None,
        }

    def get_rider_assignment(self) -> dict:
        order = self._order()
        if order is None:
            return {"available": False, "reason": "order_not_found"}
        return {
            "available": True,
            "assigned": order.rider_id is not None,
            "rider_id": order.rider_id,
        }

    def get_rider_location(self) -> dict:
        assignment = self.get_rider_assignment()
        rider_id = assignment.get("rider_id")
        if rider_id is None:
            return {
                "available": False,
                "online": None,
                "location": None,
                "reason": "no_rider_assigned",
            }
        try:
            location = get_rider_location(self.redis, rider_id)
        except RedisError:
            return {
                "available": False,
                "online": None,
                "location": None,
                "reason": "location_service_unavailable",
            }
        if location is None:
            return {
                "available": False,
                "online": None,
                "location": None,
                "reason": "no_location_update_received",
            }
        return {
            "available": True,
            "online": location["online"],
            "location": {"lat": location["latitude"], "lng": location["longitude"]},
            "last_updated_at": location["last_updated_at"].isoformat(),
            "reason": None,
        }

    def get_eta(self) -> dict:
        order = self._order()
        if order is None:
            return {"available": False, "eta_seconds": None, "reason": "order_not_found"}
        if order.status == "DELIVERED" or order.cancelled_at is not None:
            return {"available": False, "eta_seconds": None, "reason": "order_not_active"}
        dropoff_lat = order.request_data.get("dropoff_lat")
        dropoff_lng = order.request_data.get("dropoff_lng")
        if not isinstance(dropoff_lat, (int, float)) or not isinstance(dropoff_lng, (int, float)):
            return {"available": False, "eta_seconds": None, "reason": "dropoff_location_missing"}
        location = self.get_rider_location()
        if not location["available"]:
            return {"available": False, "eta_seconds": None, "reason": location["reason"]}
        if not location["online"]:
            return {"available": False, "eta_seconds": None, "reason": "rider_offline"}
        rider_lat = location["location"]["lat"]
        rider_lng = location["location"]["lng"]
        distance_km = _haversine_km(rider_lat, rider_lng, float(dropoff_lat), float(dropoff_lng))
        eta_seconds = round(distance_km / ESTIMATED_RIDER_SPEED_KMH * 3600)
        return {
            "available": True,
            "distance_remaining_km": round(distance_km, 3),
            "eta_seconds": eta_seconds,
            "eta_minutes": round(eta_seconds / 60, 1),
            "method": f"straight-line distance at {ESTIMATED_RIDER_SPEED_KMH:g} km/h",
        }

    def classify_delay_reason(self) -> dict:
        """Classify the current operational blocker without claiming a promise was missed."""

        status = self.get_order_status()
        assignment = self.get_rider_assignment()
        location = self.get_rider_location()
        eta = self.get_eta()
        if not status["available"]:
            reason = "order_not_found"
        elif status["cancelled"]:
            reason = "order_cancelled"
        elif status["status"] == "DELIVERED":
            reason = "delivered"
        elif status["status"] in {"PLACED", "ACCEPTED"}:
            reason = "not_ready_for_dispatch"
        elif not assignment["assigned"]:
            reason = "awaiting_rider_assignment"
        elif location["reason"] == "rider_offline" or (location["available"] and not location["online"]):
            reason = "rider_offline"
        elif not location["available"]:
            reason = "rider_location_unavailable"
        elif eta.get("reason") == "dropoff_location_missing":
            reason = "dropoff_location_missing"
        elif eta["available"]:
            reason = "delivery_in_progress"
        else:
            reason = "delay_reason_unknown"
        return {
            "reason": reason,
            "late_confirmed": False,
            "explanation": "No promised delivery deadline is stored, so lateness cannot be confirmed from current records.",
        }

    def collect(self) -> dict:
        """Collect trusted facts before asking the model to explain them."""

        return {
            "order_status": self.get_order_status(),
            "rider_assignment": self.get_rider_assignment(),
            "rider_location": self.get_rider_location(),
            "eta": self.get_eta(),
            "delay_classification": self.classify_delay_reason(),
        }

    def call(self, tool_name: str) -> dict:
        tools = {
            "get_order_status": self.get_order_status,
            "get_rider_assignment": self.get_rider_assignment,
            "get_rider_location": self.get_rider_location,
            "get_eta": self.get_eta,
            "classify_delay_reason": self.classify_delay_reason,
        }
        function = tools.get(tool_name)
        if function is None:
            return {"available": False, "reason": "unknown_tool"}
        return function()
