import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import config
from app.audit_log import audit_log_middleware
from app.auth import AuthMiddleware, validate_security_config
from app.errors import ApiError, error_body
from app.request_context import current_request_id
from app.routes.accounts import router as accounts_router
from app.routes.audit import router as audit_router
from app.routes.fx import router as fx_router
from app.routes.health import router as health_router
from app.routes.reports import router as reports_router
from app.routes.transactions import router as transactions_router

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("novapay.api")


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", f"req_{uuid.uuid4().hex}")


def create_app(env=None, auth_mode=None, jwt_secret=None, trust=None,
               cors_origins=None, enable_docs=None) -> FastAPI:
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

    # Registered first => innermost, so request_id is already set when it logs.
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
