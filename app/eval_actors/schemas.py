"""Exact request and response schemas for the competition actor hook."""

from pydantic import BaseModel, Field


class NearLocation(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class EvalActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=200)
    customers: int = Field(ge=0, le=1000)
    near: NearLocation
    rider_capacity: int = Field(ge=1, le=100)


class RiderActor(BaseModel):
    id: str
    token: str
    capacity: int


class Actor(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[RiderActor]
    restaurants: list[Actor]
    customers: list[Actor]
