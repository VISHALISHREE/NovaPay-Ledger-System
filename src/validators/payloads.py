"""Pydantic building blocks for request payloads.

Money is never a float: amounts must arrive as strings or integers with at
most four decimal places (NUMERIC(19,4)). Unknown fields are rejected.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def reject_float(value):
    if isinstance(value, float):
        raise ValueError(
            "Monetary amounts must be sent as strings or integers, not floats."
        )
    return value


# Positive money: max 4 decimal places (NUMERIC(19,4)), never a float.
Amount = Annotated[
    Decimal,
    BeforeValidator(reject_float),
    Field(gt=0, max_digits=19, decimal_places=4),
]
NonNegativeAmount = Annotated[
    Decimal,
    BeforeValidator(reject_float),
    Field(ge=0, max_digits=19, decimal_places=4),
]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class BasePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
