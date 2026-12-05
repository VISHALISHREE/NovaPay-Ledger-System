from sqlalchemy import select

from app.database import SessionLocal
from app.services.audit_service import verify_ledger_integrity

db = SessionLocal()

try:
    result = verify_ledger_integrity(db)

    print("\n--- LEDGER AUDIT REPORT ---")
    print("Status:", result["status"])
    print("Total entries:", result["total_entries"])
    print("Verified entries:", result["verified_entries"])
    print("Failed checks:", result["failed_checks"])

    print("\n--- FIRST 15 ERRORS ---")

    for error in result["errors"][:15]:
        print(error)

    print("\n--- ERROR TYPES ---")

    error_counts = {}

    for error in result["errors"]:
        error_type = error["type"]
        error_counts[error_type] = error_counts.get(error_type, 0) + 1

    for error_type, count in error_counts.items():
        print(f"{error_type}: {count}")

finally:
    db.close()
