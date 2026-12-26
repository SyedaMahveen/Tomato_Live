"""Validated restaurant pickup location schema."""

from typing import Annotated

from pydantic import BaseModel, Field


class RestaurantLocationUpdate(BaseModel):
    latitude: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    longitude: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
