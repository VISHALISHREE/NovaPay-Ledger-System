"""Structured API errors (spec A10.1 / A10.2)."""

import json
from datetime import datetime, timezone


class ApiError(Exception):
    def __init__(self, status, error_type, code, message, details=None,
                 headers=None, retryable=False):
        super().__init__(message)
        self.headers = headers or {}
        self.status = status
        self.error_type = error_type
        self.code = code
        self.message = message
        self.details = details or {}
        # Internal metadata only (never serialised into the error body): True when the same
        # request may succeed later without any change by the caller (ADR-008 failure classes).
        self.retryable = retryable


def validation_error(message, details=None):
    return ApiError(422, "VALIDATION_ERROR", "TXN_4220", message, details)


def bad_request(message, details=None):
    return ApiError(400, "BAD_REQUEST", "TXN_4000", message, details)


def unauthenticated(message):
    return ApiError(401, "AUTHENTICATION_ERROR", "TXN_4010", message)


def forbidden(message):
    return ApiError(403, "AUTHORISATION_ERROR", "TXN_4030", message)


def not_found(error_type, message, details=None):
    return ApiError(404, error_type, "TXN_4040", message, details)


def idempotency_conflict(message):
    return ApiError(409, "IDEMPOTENCY_CONFLICT", "TXN_4090", message)


def retryable_conflict(message, details=None):
    """Transient 409 TXN_4091 (state changed while processing; retry). Not a business-rule refusal."""
    return ApiError(409, "CONFLICT", "TXN_4091", message, details, retryable=True)


def business_rule(error_type, code, message, details=None):
    return ApiError(422, error_type, code, message, details)


def insufficient_balance(message, details=None):
    return ApiError(422, "INSUFFICIENT_BALANCE", "TXN_4001", message, details)


def _json_safe(value):
    """Round-trip through JSON so Decimals/UUIDs/dates become strings."""
    return json.loads(json.dumps(value, default=str))


def service_unavailable(message, retry_after):
    return ApiError(503, "SERVICE_UNAVAILABLE", "TXN_5030", message,
                    {"retry_after_seconds": retry_after},
                    headers={"Retry-After": str(retry_after)}, retryable=True)


def error_body(err, request_id):
    return _json_safe({
        "error": {
            "type": err.error_type,
            "code": err.code,
            "message": err.message,
            "details": err.details,
            "request_id": request_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    })
