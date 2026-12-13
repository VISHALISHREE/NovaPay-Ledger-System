"""Authorisation helpers built on the authenticated actor.

The actor arrives as ``X-User-Id``. In ``jwt`` mode that header is NOT client input: AuthMiddleware strips any
client-supplied value and sets it from the verified token (``sub``; ``ADMIN:<sub>`` / ``SYSTEM:<sub>`` only when the
token carries the configured admin/system role). In ``header`` mode (development, or behind an authenticating
gateway) the header is trusted - production refuses that mode unless explicitly told a gateway sets it.

Policies (see docs/api/endpoint-inventory.md):
  * require_actor    - any authenticated actor
  * require_admin    - ADMIN*/SYSTEM* actors only
  * authorize_account - account owner or admin; non-admins get an identical 403 for foreign AND missing accounts
                        (no account-id enumeration); system accounts are admin-only
  * authorize_journal - transaction participant (poster or owner of a customer account it touches) or admin;
                        non-admins get an identical 404 for foreign AND missing journals
"""

from uuid import UUID

from fastapi import Header
from sqlalchemy import text

from src.errors import forbidden, not_found, unauthenticated
from src.services.transactions.common import is_privileged

SYSTEM_OWNER = "NOVAPAY_SYSTEM"


def require_actor(x_user_id: str | None = Header(default=None)) -> str:
    if not x_user_id or not x_user_id.strip():
        raise unauthenticated("X-User-Id header is required.")
    return x_user_id


def require_admin(x_user_id: str | None = Header(default=None)) -> str:
    actor = require_actor(x_user_id)
    if not is_privileged(actor):
        raise forbidden("This endpoint requires an administrative actor.")
    return actor


def _not_yours():
    return forbidden("You may only access your own accounts.")


def authorize_account(db, actor: str, account_id: int) -> str:
    """Return the account's owner_reference if `actor` may see it, else raise.

    Admin: 404 for a missing account (they may enumerate anyway). Everyone else: 403 whether the account is
    missing, foreign or a system account, so ids cannot be probed.
    """

    owner = db.execute(text("SELECT owner_reference FROM financial_accounts WHERE id = :i"),
                       {"i": account_id}).scalar()
    if is_privileged(actor):
        if owner is None:
            raise not_found("ACCOUNT_NOT_FOUND", f"Account {account_id} does not exist.",
                            {"account_id": account_id})
        return owner
    if owner is None or owner == SYSTEM_OWNER or owner != actor:
        raise _not_yours()
    return owner


def journal_participant(db, actor: str, journal_id: UUID) -> bool:
    """True if the journal exists and `actor` posted it or owns a (customer) account on one of its lines."""

    return bool(db.execute(text("""
        SELECT 1 FROM journal_transactions j
        WHERE j.journal_id = :j
          AND (j.created_by = :a
               OR EXISTS (SELECT 1 FROM ledger_entries l
                          JOIN financial_accounts f ON f.id = l.account_id
                          WHERE l.journal_id = j.journal_id
                            AND f.owner_reference = :a AND f.owner_reference <> :sys))
    """), {"j": journal_id, "a": actor, "sys": SYSTEM_OWNER}).scalar())


def authorize_journal(db, actor: str, journal_id) -> UUID:
    """Return the parsed journal id if allowed; 404 (indistinguishable) otherwise for non-admins."""

    try:
        parsed = UUID(str(journal_id))
    except ValueError:
        raise not_found("TRANSACTION_NOT_FOUND", "Transaction not found.")
    if is_privileged(actor):
        exists = db.execute(text("SELECT 1 FROM journal_transactions WHERE journal_id = :j"),
                            {"j": parsed}).scalar()
        if not exists:
            raise not_found("TRANSACTION_NOT_FOUND", "Transaction not found.")
        return parsed
    if not journal_participant(db, actor, parsed):
        raise not_found("TRANSACTION_NOT_FOUND", "Transaction not found.")
    return parsed
