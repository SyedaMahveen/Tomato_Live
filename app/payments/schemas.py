"""Validated payment webhook event format."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class PaymentData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=36)
    amount: StrictInt = Field(gt=0)


class PaymentEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=255)
    type: Literal["payment.succeeded"]
    data: PaymentData
