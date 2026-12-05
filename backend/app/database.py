import os
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. See .env.example for the expected format."
    )

# Each in-flight transaction request uses TWO connections (idempotency
# bookkeeping + posting). The executor admits at most MAX_CONCURRENT_TRANSACTIONS
# requests, so the pool must hold at least twice that to avoid starvation.
POOL_SIZE = int(os.getenv("NOVAPAY_DB_POOL_SIZE", "20"))
POOL_MAX_OVERFLOW = int(os.getenv("NOVAPAY_DB_POOL_OVERFLOW", "30"))

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=POOL_SIZE,
    max_overflow=POOL_MAX_OVERFLOW,
    # fail fast instead of hanging when the database is unreachable
    connect_args={"connect_timeout": int(os.getenv("NOVAPAY_DB_CONNECT_TIMEOUT", "10"))},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
