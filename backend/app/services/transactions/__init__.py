from app.services.transactions.base import (  # noqa: F401
    REGISTRY, BuiltTransaction, TransactionHandler, get_handler, register,
)

# Importing the modules registers their handlers.
from app.services.transactions import deposit, withdrawal, p2p  # noqa: F401,E402
