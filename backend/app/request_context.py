"""Request-scoped context shared with the service layer (no signature changes)."""

from contextvars import ContextVar

current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)
