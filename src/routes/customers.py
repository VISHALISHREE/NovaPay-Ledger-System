from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import bad_request, forbidden
from src.middleware.security import authorize_journal, require_actor, require_admin
from src.services import lrs_service
from src.services.transactions.common import is_privileged

router = APIRouter(tags=["Customers and remittances"])


def _own_or_admin(actor, owner):
    if owner != actor and not is_privileged(actor):
        raise forbidden("You may only view your own profile.")


@router.put("/customers/{owner_reference}/profile")
def put_profile(owner_reference: str, body: dict = Body(...), actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Set a customer's KYC status/tier (administrative actors only). Tier >= 2 is required for international transfers."""
    if "kyc_tier" not in body:
        raise bad_request("kyc_tier is required.")
    return lrs_service.upsert_profile(db, owner_reference, actor, body.get("kyc_verified", False), body["kyc_tier"],
                                      body.get("residency_country", "IN"), body.get("pan"))


@router.get("/customers/{owner_reference}/profile")
def get_profile(owner_reference: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    _own_or_admin(actor, owner_reference)
    return lrs_service.get_profile(db, owner_reference) or {"owner_reference": owner_reference, "kyc_verified": False, "kyc_tier": 0}


@router.get("/customers/{owner_reference}/lrs")
def lrs_utilisation(owner_reference: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    """LRS utilisation counter for the current financial year and month, remaining quota under the customer's KYC tier, and TCS paid."""
    _own_or_admin(actor, owner_reference)
    return lrs_service.utilisation_report(db, owner_reference)


@router.get("/remittances/{journal_id}/receipt")
def remittance_receipt(journal_id: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    """The FEMA-compliant remittance receipt of an international transfer (participant or administrative actor)."""
    parsed = authorize_journal(db, actor, journal_id)
    return lrs_service.get_receipt(db, parsed)
