"""Validated support request and response schemas."""

from typing import Literal

from pydantic import BaseModel, Field


class SupportAskRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=36)
    question: str = Field(min_length=1, max_length=2000)


class SupportOrderSummary(BaseModel):
    id: str
    status: str
    total: int | None
    paid: bool
    rider_id: str | None


class SupportCoordinates(BaseModel):
    lat: float
    lng: float


class SupportTrackingSummary(BaseModel):
    rider_location: SupportCoordinates | None
    rider_online: bool | None
    eta_seconds: int | None
    eta_minutes: float | None
    distance_remaining_km: float | None
    location_updated_at: str | None


class SupportAskResponse(BaseModel):
    answer: str
    source: Literal["llm", "fallback"]
    delay_reason: str
    order: SupportOrderSummary
    tracking: SupportTrackingSummary
