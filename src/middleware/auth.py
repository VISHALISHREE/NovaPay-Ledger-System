"""Authenticated identity for the API.

MODES (NOVAPAY_AUTH_MODE)
  header  Development / behind a trusted gateway. `X-User-Id` is taken at face
          value. NOT authentication: anyone who can reach the service can claim
          to be any user, including `ADMIN:*`. Refused in production unless
          NOVAPAY_TRUST_GATEWAY_HEADERS=true, which asserts that the network
          only allows the authenticating gateway to reach this service AND that
          the gateway overwrites X-User-Id.
  jwt     The service verifies a Bearer JWT itself (HS256, stdlib only) and
          OVERWRITES X-User-Id from the verified claims; any client-supplied
          X-User-Id is discarded. Required claims: sub, exp; `iss`/`aud` are
          enforced when NOVAPAY_JWT_ISSUER / NOVAPAY_JWT_AUDIENCE are set.
          Administrative rights come ONLY from the roles claim
          (NOVAPAY_JWT_ADMIN_ROLE -> actor "ADMIN:<sub>"), never from the
          subject text, so a subject such as "ADMIN:x" cannot self-escalate.

Not supported here: RS256/ES256 or JWKS discovery. For an asymmetric IdP,
terminate OIDC at the gateway (header mode + trust flag) or add a vetted JWT
library; the verification interface (`verify_jwt`) is the single seam to change.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import uuid

from src import config

PUBLIC_PATHS = ("/", "/api/v1/health")
_SUBJECT_OK = re.compile(r"^[A-Za-z0-9_.@\-]{1,64}$")


class AuthError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _b64url(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def verify_jwt(token: str, secret: str, now: float | None = None) -> dict:
    """Verify an HS256 JWT and return its claims. Raises AuthError (generic
    message; the reason is not leaked to the caller)."""

    now = time.time() if now is None else now
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64url(head_b64))
        claims = json.loads(_b64url(body_b64))
        signature = _b64url(sig_b64)
    except Exception:
        raise AuthError("Malformed token.")
    if header.get("alg") != "HS256" or header.get("typ", "JWT") != "JWT":
        raise AuthError("Unsupported token algorithm.")        # blocks alg=none / confusion
    expected = hmac.new(secret.encode(), f"{head_b64}.{body_b64}".encode(),
                        hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise AuthError("Invalid token signature.")

    leeway = config.JWT_LEEWAY_SECONDS
    exp, nbf = claims.get("exp"), claims.get("nbf")
    if not isinstance(exp, (int, float)) or now > exp + leeway:
        raise AuthError("Token expired.")
    if nbf is not None and (not isinstance(nbf, (int, float)) or now < nbf - leeway):
        raise AuthError("Token not yet valid.")
    if config.JWT_ISSUER and claims.get("iss") != config.JWT_ISSUER:
        raise AuthError("Invalid issuer.")
    if config.JWT_AUDIENCE:
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if config.JWT_AUDIENCE not in auds:
            raise AuthError("Invalid audience.")
    return claims


def actor_from_claims(claims: dict) -> str:
    sub = claims.get("sub")
    if not isinstance(sub, str) or not _SUBJECT_OK.match(sub):
        raise AuthError("Invalid subject.")
    if sub.upper().startswith(config.PRIVILEGED_ACTOR_PREFIXES):
        raise AuthError("Invalid subject.")                      # no self-escalation by name
    if sub.upper() == "NOVAPAY_SYSTEM":
        raise AuthError("Invalid subject.")                      # would match the owner of every system account
    roles = claims.get("roles", [])
    roles = roles if isinstance(roles, list) else []
    if config.JWT_ADMIN_ROLE in roles:
        return f"ADMIN:{sub}"
    if config.JWT_SYSTEM_ROLE in roles:
        return f"SYSTEM:{sub}"
    return sub


def validate_security_config(env=None, mode=None, secret=None, trust=None,
                             cors=None):
    """Fail fast at start-up on an unsafe production configuration."""

    env = config.ENVIRONMENT if env is None else env
    mode = config.AUTH_MODE if mode is None else mode
    secret = config.JWT_SECRET if secret is None else secret
    trust = config.TRUST_GATEWAY_HEADERS if trust is None else trust
    cors = config.CORS_ORIGINS if cors is None else cors

    if mode not in ("header", "jwt"):
        raise RuntimeError("NOVAPAY_AUTH_MODE must be 'header' or 'jwt'.")
    if mode == "jwt" and len(secret.encode()) < 32:
        raise RuntimeError("NOVAPAY_JWT_SECRET must be at least 32 bytes in jwt mode.")
    if env == "production":
        if mode == "header" and not trust:
            raise RuntimeError(
                "Refusing to start: production requires NOVAPAY_AUTH_MODE=jwt, or "
                "NOVAPAY_AUTH_MODE=header with NOVAPAY_TRUST_GATEWAY_HEADERS=true "
                "behind an authenticating gateway.")
        if "*" in cors:
            raise RuntimeError("Wildcard CORS origins are not allowed in production.")


class AuthMiddleware:
    """Pure-ASGI middleware for jwt mode: verifies the Bearer token and rewrites
    X-User-Id. Public: /, /api/v1/health, and documentation when enabled."""

    def __init__(self, app, secret: str, public_paths=PUBLIC_PATHS):
        self.app, self.secret, self.public = app, secret, tuple(public_paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.public:
            return await self.app(scope, receive, send)

        headers = [(k, v) for k, v in scope["headers"] if k != b"x-user-id"]   # never trust
        auth = next((v for k, v in headers if k == b"authorization"), b"").decode("latin-1")
        try:
            scheme, _, token = auth.partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise AuthError("Bearer token required.")
            actor = actor_from_claims(verify_jwt(token.strip(), self.secret))
        except AuthError as exc:
            return await self._reject(scope, send, exc.message)

        headers.append((b"x-user-id", actor.encode()))
        await self.app({**scope, "headers": headers}, receive, send)

    async def _reject(self, scope, send, message):
        request_id = f"req_{uuid.uuid4().hex}"
        body = json.dumps({"error": {
            "type": "AUTHENTICATION_ERROR", "code": "TXN_4010", "message": message,
            "request_id": request_id, "details": {}}}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", b"Bearer"),
            (b"x-request-id", request_id.encode())]})
        await send({"type": "http.response.body", "body": body})
