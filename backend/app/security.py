"""Authorisation helpers built on the existing actor model (X-User-Id header,
privileged actors identified by config.PRIVILEGED_ACTOR_PREFIXES)."""

from fastapi import Header

from app.errors import forbidden, unauthenticated
from app.services.transactions.common import is_privileged


def require_admin(x_user_id: str | None = Header(default=None)) -> str:
    if not x_user_id or not x_user_id.strip():
        raise unauthenticated("X-User-Id header is required.")
    if not is_privileged(x_user_id):
        raise forbidden("Audit endpoints require an administrative actor.")
    return x_user_id
