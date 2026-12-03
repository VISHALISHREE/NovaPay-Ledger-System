from fastapi import FastAPI
from app.routes.health import router as health_router

app = FastAPI(
    title="NovaPay Ledger API",
    version="0.1.0",
    description="A learning implementation of a double-entry financial ledger.",
)

app.include_router(health_router, prefix="/api/v1")


@app.get("/")
def root():
    return {"message": "NovaPay Ledger API", "docs": "/docs"}
