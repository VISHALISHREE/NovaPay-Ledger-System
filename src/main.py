import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src import config
from src.middleware.audit_log import audit_log_middleware
from src.middleware.auth import AuthMiddleware, validate_security_config
from src.errors import ApiError, error_body
from src.middleware.request_context import current_request_id
from src.services import ops_service
from src.middleware.rate_limit import TokenBuckets, make_rate_limit_middleware
from src.routes.accounts import router as accounts_router
from src.routes.admin import router as admin_router
from src.routes.audit import router as audit_router
from src.routes.closures import router as closures_router
from src.routes.customers import router as customers_router
from src.routes.fx import router as fx_router
from src.routes.health import router as health_router
from src.routes.confirmations import router as confirmations_router
from src.routes.settlements import router as settlements_router
from src.routes.loans import router as loans_router
from src.routes.reports import router as reports_router
from src.routes.transactions import router as transactions_router

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("novapay.api")


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", f"req_{uuid.uuid4().hex}")


def create_app(env=None, auth_mode=None, jwt_secret=None, trust=None,
               cors_origins=None, enable_docs=None, rate_limit_per_minute=None, rate_limit_burst=None) -> FastAPI:
    """Build the application. Arguments override environment configuration
    (used by tests); production misconfiguration raises at start-up."""

    env = config.ENVIRONMENT if env is None else env
    mode = config.AUTH_MODE if auth_mode is None else auth_mode
    secret = config.JWT_SECRET if jwt_secret is None else jwt_secret
    cors = config.CORS_ORIGINS if cors_origins is None else cors_origins
    validate_security_config(env, mode, secret, config.TRUST_GATEWAY_HEADERS if trust is None else trust, cors)

    if enable_docs is None:
        flag = config.ENABLE_DOCS
        enable_docs = (flag == "true") if flag else env != "production"

    app = FastAPI(
        title="NovaPay Ledger API",
        version="0.3.0",
        description="A double-entry financial ledger with an immutable audit trail.",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    # Registered first => innermost. Order (inner -> outer): read-only gate, rate limit, audit log, request id, [auth].
    @app.middleware("http")
    async def read_only_gate(request: Request, call_next):
        """Read-only degradation mode (spec A10.5): reads keep working, state changes get 503 + Retry-After."""
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not request.url.path.startswith("/api/v1/admin/"):
            mode = ops_service.current_mode()
            if mode["mode"] == "READ_ONLY":
                err = ApiError(503, "SERVICE_UNAVAILABLE", "TXN_5031",
                               "The system is in read-only maintenance mode: balances, statements and reports are "
                               "available; state-changing requests are paused.",
                               {"mode": "READ_ONLY", "reason": mode.get("reason"), "retry_after_seconds": 60},
                               headers={"Retry-After": "60"}, retryable=True)
                return JSONResponse(status_code=503, content=error_body(err, _request_id(request)), headers=err.headers)
        return await call_next(request)

    rate = config.RATE_LIMIT_PER_MINUTE if rate_limit_per_minute is None else rate_limit_per_minute
    burst = config.RATE_LIMIT_BURST if rate_limit_burst is None else rate_limit_burst
    buckets = TokenBuckets(rate, burst) if rate and rate > 0 else None
    app.state.rate_limiter = buckets
    app.middleware("http")(make_rate_limit_middleware(buckets))

    app.middleware("http")(audit_log_middleware)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request.state.request_id = f"req_{uuid.uuid4().hex}"
        token = current_request_id.set(request.state.request_id)
        try:
            response = await call_next(request)
        finally:
            current_request_id.reset(token)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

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
    app.include_router(admin_router, prefix="/api/v1")
    app.include_router(loans_router, prefix="/api/v1")
    app.include_router(closures_router, prefix="/api/v1")
    app.include_router(customers_router, prefix="/api/v1")
    app.include_router(settlements_router, prefix="/api/v1")
    app.include_router(confirmations_router, prefix="/api/v1")

    @app.get("/")
    def root():
        return {"message": "NovaPay Ledger API", "docs": "/docs" if enable_docs else None}

    # CORS: none by default (browsers block cross-origin calls). Explicit
    # allow-list only, with a restricted header set and no credentials.
    if cors:
        app.add_middleware(
            CORSMiddleware, allow_origins=cors, allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key", "X-User-Id"],
            expose_headers=["X-Request-ID", "Idempotent-Replayed", "Retry-After"])

    if mode == "jwt":
        public = ["/", "/api/v1/health"]
        if enable_docs:
            public += ["/docs", "/redoc", "/openapi.json"]
        app.add_middleware(AuthMiddleware, secret=secret, public_paths=public)

    return app


app = create_app()
