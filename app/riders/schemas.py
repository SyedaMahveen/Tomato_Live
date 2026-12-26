"""Rider location request and response schemas."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, field_validator


class RiderLocationUpdate(BaseModel):
    latitude: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    longitude: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must include a timezone")
        return value


class RiderLocationResponse(BaseModel):
    rider_id: str
    latitude: float
    longitude: float
    timestamp: datetime
    last_updated_at: datetime
    online: bool
