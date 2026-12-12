"""External dependencies behind circuit breakers (spec A10.4): payment gateway, bank-transfer API, FX provider.

The repository has no real gateway, bank or rate-feed connection, so each dependency is a small interface with a
SIMULATED default implementation. The resilience behaviour around the interface is real and tested: failures are
counted, the breaker opens after the threshold, open breakers reject immediately (HTTP 503 + Retry-After), and
half-open allows a single probe. A deployment replaces the simulated implementation with a real client through
`set_gateway_provider` / `set_bank_provider` / (FX) `fx_service.set_rate_provider`; nothing else changes.

Simulated defaults: the gateway approves ("00") and the bank accepts; `NOVAPAY_GATEWAY_MODE=down` /
`NOVAPAY_BANK_MODE=down` make them fail (used by the failure and recovery tests and by operators to rehearse).
"""

import os
import threading

from app import config
from app.errors import service_unavailable
from app.utils.circuit_breaker import CircuitBreaker, CircuitOpenError


class ExternalServiceError(Exception):
    """A dependency call failed (timeout, 5xx, connection refused). Counted by the breaker."""

    def __init__(self, dependency, message):
        super().__init__(message)
        self.dependency = dependency


class DependencyUnavailable(Exception):
    """Raised to callers when the dependency is unusable right now (breaker open OR the call just failed).
    `retry_after` is in seconds; the API maps this to HTTP 503 + Retry-After."""

    def __init__(self, dependency, retry_after, cause=None):
        super().__init__(f"{dependency} is unavailable")
        self.dependency = dependency
        self.retry_after = retry_after
        self.cause = cause


def make_breaker(name):
    return CircuitBreaker(name, failure_threshold=config.BREAKER_FAILURE_THRESHOLD,
                          window_seconds=config.BREAKER_WINDOW_SECONDS,
                          cooldown_seconds=config.BREAKER_COOLDOWN_SECONDS)


gateway_breaker = make_breaker("payment-gateway")
bank_breaker = make_breaker("bank-transfer-api")

_lock = threading.Lock()


def _simulated_gateway(card_reference, amount, currency, reference):
    if os.getenv("NOVAPAY_GATEWAY_MODE", "up").lower() == "down":
        raise ExternalServiceError("payment-gateway", "gateway unreachable (simulated)")
    return {"response_code": "00", "gateway_reference": f"SIMGW-{reference}"[:64]}


def _simulated_bank(reference, amount, currency, beneficiary_reference):
    if os.getenv("NOVAPAY_BANK_MODE", "up").lower() == "down":
        raise ExternalServiceError("bank-transfer-api", "bank API unreachable (simulated)")
    return {"bank_reference": f"SIMBANK-{reference}"[:64], "accepted": True}


_gateway_provider = _simulated_gateway
_bank_provider = _simulated_bank


def set_gateway_provider(fn):
    global _gateway_provider
    with _lock:
        previous, _gateway_provider = _gateway_provider, fn
    return previous


def set_bank_provider(fn):
    global _bank_provider
    with _lock:
        previous, _bank_provider = _bank_provider, fn
    return previous


def reset_breakers():
    """Test helper: close every breaker."""
    global gateway_breaker, bank_breaker
    gateway_breaker = make_breaker("payment-gateway")
    bank_breaker = make_breaker("bank-transfer-api")


def _call(breaker, dependency, fn, *args):
    try:
        return breaker.call(fn, *args)
    except CircuitOpenError as exc:
        raise DependencyUnavailable(dependency, exc.retry_after, exc) from exc
    except ExternalServiceError as exc:
        raise DependencyUnavailable(dependency, config.BREAKER_COOLDOWN_SECONDS, exc) from exc


def authorize_card(card_reference, amount, currency, reference):
    """Ask the payment gateway to authorise a card deposit. -> {"response_code", "gateway_reference"}"""
    return _call(gateway_breaker, "payment-gateway", lambda: _gateway_provider(card_reference, amount, currency, reference))


def initiate_bank_transfer(reference, amount, currency, beneficiary_reference):
    """Ask the bank-transfer API to start a payout. `reference` is the ledger idempotency key, so a repeated call for
    the same payout is recognised by the bank."""
    return _call(bank_breaker, "bank-transfer-api",
                 lambda: _bank_provider(reference, amount, currency, beneficiary_reference))


def breaker_states():
    from app.services import fx_service
    return {"payment-gateway": gateway_breaker.state, "bank-transfer-api": bank_breaker.state,
            "fx-rate-provider": fx_service.fx_provider_breaker.state}


def to_api_error(exc: DependencyUnavailable):
    return service_unavailable(f"{exc.dependency} is unavailable; retry after {exc.retry_after}s.", exc.retry_after)
