"""Validated request and response schemas for orders."""

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OrderStatus(str, Enum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"


class OrderItem(BaseModel):
    product_id: str = Field(min_length=1, max_length=128)
    quantity: int = Field(gt=0)
    unit_price: int | None = Field(default=None, gt=0)


class OrderCreate(BaseModel):
    customer_id: str | None = Field(default=None, min_length=1, max_length=128)
    restaurant_id: str | None = Field(default=None, min_length=1, max_length=128)
    dropoff_lat: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    dropoff_lng: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    items: list[OrderItem] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_dropoff_coordinates(self) -> "OrderCreate":
        if (self.dropoff_lat is None) != (self.dropoff_lng is None):
            raise ValueError("dropoff_lat and dropoff_lng must be supplied together")
        return self


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    items: list[OrderItem]
    restaurant_id: str | None
    rider_id: str | None
    total_amount: int | None
    total: int | None
    paid_at: datetime | None
    status: OrderStatus
    cancelled_at: datetime | None
    created_at: datetime
    updated_at: datetime
