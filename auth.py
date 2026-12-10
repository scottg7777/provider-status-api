"""Google sign-in (OpenID Connect) for hosted deployments.

AUTH_REQUIRED=1 turns the gate on: every route needs a session except /login, /auth/callback,
/logout and /healthz. A session is only issued when Google's id_token (signature, audience,
issuer, expiry and nonce are verified by Authlib) has email_verified == true, an email ending
in "@drcred.com" and hd == "drcred.com". Missing GOOGLE_CLIENT_ID/SECRET => fail closed.
AUTH_REQUIRED unset/0 (local dev) leaves the app unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import re
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware

log = logging.getLogger("auth")

ALLOWED_DOMAIN = "drcred.com"
SESSION_MAX_AGE = 12 * 60 * 60  # seconds
PUBLIC_PATHS = frozenset({"/login", "/auth/callback", "/logout", "/healthz"})
ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

router = APIRouter()

# ------------------------------------------------------------------ service-token auth (for the bot / CLI), alongside Google SSO
SERVICE_TOKEN_PATHS_PREFIX = "/claim-status"
SERVICE_TOKEN_EXACT_PATHS = frozenset({"/health", "/claim-status"})


def service_token() -> str | None:
    value = (os.environ.get("SERVICE_TOKEN") or "").strip()
    return value or None


def _presented_service_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if header[:7].lower() == "bearer ":
        return header[7:].strip() or None
    alt = (request.headers.get("x-service-token") or "").strip()
    return alt or None


def service_token_path_allowed(path: str) -> bool:
    return path in SERVICE_TOKEN_EXACT_PATHS or path.startswith(SERVICE_TOKEN_PATHS_PREFIX + "/")


def service_token_matches(presented: str | None, expected: str | None) -> bool:
    """Constant-time comparison (hash both sides so lengths don't leak through compare_digest)."""
    if not presented or not expected:
        return False
    return hmac.compare_digest(hashlib.sha256(presented.encode()).digest(), hashlib.sha256(expected.encode()).digest())



_CODE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _oauth_error_detail(exc: Exception) -> str:
    """OAuth error code + short description for logs. Never includes tokens, codes or secrets:
    only a short code-like 'error' value and a description with anything token-like masked."""
    code = getattr(exc, "error", None)
    desc = getattr(exc, "description", None)
    out = ""
    if isinstance(code, str) and _CODE_RE.match(code):
        out += f" error={code}"
    if isinstance(desc, str) and desc.strip():
        clean = re.sub(r"[A-Za-z0-9_\-./+=]{20,}", "[redacted]", desc.strip())
        clean = " ".join(clean.split())[:200]
        out += f" description={clean}"
    return out


# ---- configuration (read at request time so tests / env changes apply) -------------------------

def auth_required() -> bool:
    return os.environ.get("AUTH_REQUIRED", "").strip().lower() in {"1", "true", "yes", "on"}


def oauth_configured() -> bool:
    return bool(os.environ.get("GOOGLE_CLIENT_ID", "").strip() and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip())


def session_secret() -> str:
    secret = os.environ.get("SESSION_SECRET", "").strip()
    if secret:
        return secret
    if auth_required():
        # Fail closed: a random per-process secret keeps nothing guessable (sessions just don't survive restarts).
        return os.urandom(32).hex()
    return "local-dev-only-not-a-secret"


def allowed_emails() -> set[str]:
    raw = os.environ.get("ALLOWED_EMAILS", "")
    return {e.strip().lower() for e in raw.replace(";", ",").split(",") if e.strip()}


def public_base_url(request: Request) -> str:
    base = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if base:
        return base
    return str(request.base_url).rstrip("/")


def redirect_uri(request: Request) -> str:
    return public_base_url(request) + "/auth/callback"


# ---- identity policy -------------------------------------------------------------------------

def _truthy(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def evaluate_identity(claims: dict[str, Any]) -> tuple[bool, str]:
    """Return (admitted, reason). Reason is a short code, never a claim value."""
    email = str(claims.get("email") or "").strip().lower()
    if not email or email.count("@") != 1:
        return False, "no_email"
    if not _truthy(claims.get("email_verified")):
        return False, "email_not_verified"
    if claims.get("iss") not in ISSUERS:
        return False, "bad_issuer"
    if email in allowed_emails():
        return True, "allow_list"
    if not email.endswith("@" + ALLOWED_DOMAIN):
        return False, "wrong_domain"
    if str(claims.get("hd") or "").strip().lower() != ALLOWED_DOMAIN:
        return False, "wrong_hosted_domain"
    return True, "ok"


# ---- OAuth client ----------------------------------------------------------------------------

_oauth = None


def _client():
    global _oauth
    from authlib.integrations.starlette_client import OAuth

    if _oauth is None:
        _oauth = OAuth()
        _oauth.register(
            name="google",
            client_id=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
            client_secret=os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            access_token_url="https://oauth2.googleapis.com/token",
            jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
            userinfo_endpoint="https://openidconnect.googleapis.com/v1/userinfo",
            client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
        )
    return _oauth.google


async def fetch_userinfo(request: Request) -> dict[str, Any]:
    """Exchange the authorization code and return the verified id_token claims.

    Authlib verifies the id_token signature (Google JWKS), aud, exp and nonce. Tests replace this function.
    """
    token = await _client().authorize_access_token(request)
    claims = token.get("userinfo")
    if not claims:
        raise ValueError("no id_token claims")
    return dict(claims)


# ---- pages -----------------------------------------------------------------------------------

_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><meta name="robots" content="noindex">
<style>body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b3a4a;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#10222b}}
.card{{background:#fff;border-radius:14px;padding:36px 40px;max-width:420px;width:calc(100% - 48px);box-shadow:0 12px 40px rgba(0,0,0,.3)}}
h1{{font-size:20px;margin:0 0 6px}}p{{color:#425a66;line-height:1.5;margin:8px 0}}
a.btn{{display:block;text-align:center;margin-top:22px;padding:12px 16px;background:#0b3a4a;color:#fff;border-radius:8px;text-decoration:none;font-weight:600}}
.err{{color:#a12a2a;font-weight:600}}</style></head><body><main class="card">{body}</main></body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status, headers={"Cache-Control": "no-store"})


def login_page() -> HTMLResponse:
    if not oauth_configured():
        return _page(
            "Login not configured",
            "<h1>Login not configured</h1><p>Google sign-in has not been set up for this site yet, so access is locked. "
            "Ask the administrator to finish the setup.</p>",
            503,
        )
    return _page(
        "Sign in",
        "<h1>CHS Provider Status</h1><p>Sign in with your drcred.com Google account to continue.</p>"
        + '<a class="btn" href="/login?go=1">Sign in with Google</a>',
    )


# ---- routes ----------------------------------------------------------------------------------

@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/login", include_in_schema=False)
async def login(request: Request):
    if not auth_required():
        return RedirectResponse("/", status_code=302)
    if _session_user(request):
        return RedirectResponse("/", status_code=302)
    if oauth_configured() and request.query_params.get("go") == "1":
        return await _client().authorize_redirect(
            request, redirect_uri(request), hd=ALLOWED_DOMAIN, prompt="select_account"
        )
    return login_page()


@router.get("/auth/callback", include_in_schema=False)
async def auth_callback(request: Request):
    if not auth_required():
        return RedirectResponse("/", status_code=302)
    if not oauth_configured():
        return login_page()
    try:
        claims = await fetch_userinfo(request)
    except Exception as exc:  # state/nonce mismatch, bad code, bad signature, network
        log.warning("oauth callback failed: %s%s", exc.__class__.__name__, _oauth_error_detail(exc))
        request.session.clear()
        return _page("Sign-in failed", '<h1>Sign-in failed</h1><p class="err">Google sign-in could not be completed. Please try again.</p><a class="btn" href="/login">Back to sign in</a>', 400)
    admitted, reason = evaluate_identity(claims)
    request.session.clear()
    if not admitted:
        log.warning("sign-in rejected: %s", reason)
        return _page(
            "Access denied",
            '<h1>Access denied</h1><p class="err">This site is only available to verified drcred.com Google accounts.</p><a class="btn" href="/login">Back to sign in</a>',
            403,
        )
    request.session["user"] = {
        "email": str(claims["email"]).strip().lower(),
        "name": str(claims.get("name") or "")[:80],
        "iat": int(time.time()),
    }
    return RedirectResponse("/", status_code=302)


@router.api_route("/logout", methods=["GET", "POST"], include_in_schema=False)
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login" if auth_required() else "/", status_code=302)


@router.get("/auth/me", include_in_schema=False)
async def auth_me(request: Request) -> dict[str, Any]:
    if not auth_required():
        return {"auth": False}
    user = _session_user(request)
    return {"auth": True, "email": user["email"] if user else None}


# ---- gate ------------------------------------------------------------------------------------

def _session_user(request: Request) -> dict[str, Any] | None:
    try:
        user = request.session.get("user")
    except Exception:
        return None
    if not isinstance(user, dict) or not user.get("email"):
        return None
    if time.time() - int(user.get("iat") or 0) > SESSION_MAX_AGE:
        return None
    return user


def _wants_html(request: Request) -> bool:
    return request.method == "GET" and "text/html" in request.headers.get("accept", "")


async def auth_gate(request: Request, call_next):
    if not auth_required():
        return await call_next(request)
    path = request.url.path
    if path in PUBLIC_PATHS:
        if path != "/healthz" and not oauth_configured():
            return login_page()  # 503 "login not configured"
        return await call_next(request)
    if oauth_configured() and _session_user(request):
        return await call_next(request)
    expected = service_token()
    if expected and service_token_path_allowed(path):
        presented = _presented_service_token(request)
        if presented is not None:
            if service_token_matches(presented, expected):
                request.state.actor = "service:bot"
                response = await call_next(request)
                log.info("service_auth actor=service:bot method=%s path=%s status=%s", request.method, path, response.status_code)
                return response
            log.warning("service_auth actor=service:bot rejected method=%s path=%s", request.method, path)
            return JSONResponse({"detail": "Invalid service token"}, status_code=401)
    if not oauth_configured():
        if _wants_html(request):
            return login_page()
        return JSONResponse({"detail": "Login not configured"}, status_code=503)
    if _wants_html(request):
        return RedirectResponse("/login", status_code=302)
    return JSONResponse({"detail": "Authentication required"}, status_code=401)


def install(app) -> None:
    """Register routes + gate. Call after other middleware so SessionMiddleware ends up outermost."""
    app.include_router(router)
    app.middleware("http")(auth_gate)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(),
        session_cookie="chs_session",
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=auth_required(),
    )
