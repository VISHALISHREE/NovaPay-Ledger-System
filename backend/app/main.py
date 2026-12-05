import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.audit_log import audit_log_middleware
from app.errors import ApiError, error_body
from app.routes.accounts import router as accounts_router
from app.routes.audit import router as audit_router
from app.routes.fx import router as fx_router
from app.routes.health import router as health_router
from app.routes.reports import router as reports_router
from app.routes.transactions import router as transactions_router

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("novapay.api")

app = FastAPI(
    title="NovaPay Ledger API",
    version="0.2.0",
    description="A double-entry financial ledger with an immutable audit trail.",
)


# Registered first => innermost, so request_id is already set when it logs.
app.middleware("http")(audit_log_middleware)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request.state.request_id = f"req_{uuid.uuid4().hex}"
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", f"req_{uuid.uuid4().hex}")


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status, content=error_body(exc, _request_id(request)),
        headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    err = ApiError(
        422, "VALIDATION_ERROR", "TXN_4220", "Invalid request.",
        {"errors": [{"field": ".".join(str(p) for p in e["loc"]),
                     "message": e["msg"]} for e in exc.errors()]})
    return JSONResponse(
        status_code=422, content=error_body(err, _request_id(request)))


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    request_id = _request_id(request)
    logger.exception("unhandled error request_id=%s", request_id)
    err = ApiError(500, "INTERNAL_ERROR", "TXN_5000",
                   "An unexpected error occurred.")
    return JSONResponse(
        status_code=500, content=error_body(err, request_id),
        headers={"X-Request-ID": request_id})


app.include_router(health_router, prefix="/api/v1")
app.include_router(transactions_router, prefix="/api/v1")
app.include_router(accounts_router, prefix="/api/v1")
app.include_router(reports_router, prefix="/api/v1")
app.include_router(fx_router, prefix="/api/v1")
app.include_router(audit_router, prefix="/api/v1")


@app.get("/")
def root():
    return {"message": "NovaPay Ledger API", "docs": "/docs"}
