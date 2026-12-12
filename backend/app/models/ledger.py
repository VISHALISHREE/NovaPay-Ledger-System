import uuid

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Integer,
    CHAR,
    CheckConstraint,
    ForeignKey,
    String,
    Text,
    DateTime,
    Numeric,
    Identity,
    text,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.utils.uuid7 import uuid7


class JournalTransaction(Base):
    __tablename__ = "journal_transactions"

    journal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid7,
        server_default=text("uuid_generate_v7()"),
    )

    transaction_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True
    )

    reference_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    description: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )

    created_by: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Migration 026: sha256 of endpoint + complete original request body. Write-once
    # (DB trigger); NULL for journals posted before the migration (never backfilled).
    request_hash: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'DRAFT'"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    posted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    __table_args__ = (
        CheckConstraint(
            "amount > 0",
            name="ledger_amount_positive",
        ),
        CheckConstraint(
            "entry_type IN ('DEBIT', 'CREDIT')",
            name="ledger_entry_type_valid",
        ),
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid7,
        server_default=text("uuid_generate_v7()"),
    )

    journal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("journal_transactions.journal_id"),
        nullable=False,
    )

    account_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("financial_accounts.id"),
        nullable=False,
    )

    entry_type: Mapped[str] = mapped_column(
        String(10), nullable=False
    )

    amount: Mapped[Decimal] = mapped_column(
        Numeric(19, 4),
        nullable=False,
    )

    currency: Mapped[str] = mapped_column(
        CHAR(3), nullable=False
    )

    effective_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    created_by: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    reference_type: Mapped[str | None] = mapped_column(
        String(50), nullable=True
    )

    reference_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    narrative: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )

    entry_hash: Mapped[str | None] = mapped_column(
        "hash", CHAR(64), nullable=True
    )

    previous_hash: Mapped[str | None] = mapped_column(
        CHAR(64), nullable=True
    )

    chain_position: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=False),
        nullable=False,
        unique=True,
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True
    )

    entry_metadata: Mapped[dict] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

class FinancialAccount(Base):
    __tablename__ = "financial_accounts"

    id: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        primary_key=True,
    )

    account_number: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        unique=True,
    )

    catalog_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("account_catalog.id"),
        nullable=False,
    )

    owner_reference: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    currency: Mapped[str] = mapped_column(
        CHAR(3),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'ACTIVE'"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )


class LedgerChainState(Base):
    __tablename__ = "ledger_chain_state"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    last_hash: Mapped[str | None] = mapped_column(
        CHAR(64),
        nullable=True,
    )

    last_position: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        server_default=text("0"),
    )


class AccountCatalog(Base):
    __tablename__ = "account_catalog"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=True), primary_key=True
    )
    account_code: Mapped[str] = mapped_column(
        String(10), nullable=False, unique=True
    )
    account_name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    sub_type: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)



class BalanceSnapshot(Base):
    __tablename__ = "balance_snapshots"

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("financial_accounts.id"), primary_key=True
    )
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    total_debits: Mapped[Decimal] = mapped_column(
        Numeric(19, 4), nullable=False, server_default=text("0")
    )
    total_credits: Mapped[Decimal] = mapped_column(
        Numeric(19, 4), nullable=False, server_default=text("0")
    )
    entry_count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    last_chain_position: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
