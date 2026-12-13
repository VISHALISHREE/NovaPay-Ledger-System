"""Transaction handler framework.

A handler turns a validated request payload into balanced journal entries.
Handlers never write to the ledger themselves: the executor locks accounts,
calls check_limits(), and posts through ledger_service.post_transaction(), so
hashing, locking, balance validation and idempotency live in one place.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _reject_float(value):
    if isinstance(value, float):
        raise ValueError(
            "Monetary amounts must be sent as strings or integers, not floats."
        )
    return value


# Positive money: max 4 decimal places (NUMERIC(19,4)), never a float.
Amount = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    Field(gt=0, max_digits=19, decimal_places=4),
]
NonNegativeAmount = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    Field(ge=0, max_digits=19, decimal_places=4),
]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class BasePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class BuiltTransaction:
    entries: list
    description: str
    reference_id: UUID | None = None
    context: dict = field(default_factory=dict)
    # Accounts to lock (sorted, with the entry accounts) even if no entry
    # touches them, e.g. a customer wallet whose derived state is read.
    extra_lock_ids: list = field(default_factory=list)


class TransactionHandler:
    transaction_type: str = ""
    type_number: int = 0
    title: str = ""
    payload_model: type[BasePayload] = BasePayload
    # Name of the external dependency whose outage should QUEUE the request for retry instead of failing it
    # (spec A10.5: payment gateway down -> queue). None = an outage is reported as HTTP 503 + Retry-After.
    queue_on_unavailable: str | None = None

    def build(self, db, payload, actor) -> BuiltTransaction:
        raise NotImplementedError

    def check_limits(self, db, payload, built) -> None:
        """Run after the involved accounts are locked (race-free)."""
        return None

    def finalize(self, db, payload, built, journal_id) -> None:
        """Runs inside the posting transaction just before COMMIT."""
        return None


REGISTRY: dict[str, TransactionHandler] = {}


def register(handler: TransactionHandler) -> TransactionHandler:
    if handler.transaction_type in REGISTRY:
        raise RuntimeError(f"Duplicate handler: {handler.transaction_type}")
    REGISTRY[handler.transaction_type] = handler
    return handler


def get_handler(transaction_type: str) -> TransactionHandler | None:
    return REGISTRY.get(transaction_type)
