"""Google sign-in gate tests. OAuth is mocked: auth.fetch_userinfo returns canned id_token claims (no network, no real accounts)."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from app import app

HTTPS = "https://testserver"
GOOD = {"iss": "https://accounts.google.com", "email": "brigette@drcred.com", "email_verified": True, "hd": "drcred.com", "name": "B Test"}


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://status.example.test")
    monkeypatch.delenv("ALLOWED_EMAILS", raising=False)
    monkeypatch.setattr(auth, "_oauth", None)
    return TestClient(app, base_url=HTTPS, follow_redirects=False)


def _login(client, monkeypatch, claims):
    async def fake(_request):
        return dict(claims)

    monkeypatch.setattr(auth, "fetch_userinfo", fake)
    return client.get("/auth/callback?code=x&state=y")


GATED_GET = ["/payers", "/health", "/claim-status/config", "/claim-status/batches", "/claim-status/template",
             "/claim-status/demo.csv", "/docs", "/redoc", "/openapi.json", "/static/app.js", "/static/claims.js",
             "/payer-profile/carve-out-table", "/eligibility-readiness/mock-requests", "/auth/me"]


def test_unauthenticated_browser_is_redirected_to_login(prod):
    r = prod.get("/", headers={"accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 302 and r.headers["location"] == "/login"


@pytest.mark.parametrize("path", GATED_GET)
def test_api_and_static_blocked_without_session(prod, path):
    r = prod.get(path)
    assert r.status_code == 401
    assert "email" not in r.text


def test_post_and_delete_blocked_without_session(prod):
    assert prod.post("/claim-status/parse", files={"files": ("a.csv", b"x")}).status_code == 401
    assert prod.post("/claim-status/batch", json={}).status_code == 401
    assert prod.delete("/claim-status/batch/cs_20260101_000000_abcdef").status_code == 401
    assert prod.post("/provider-status/batch", json={"items": []}).status_code == 401
    assert prod.post("/eligibility-readiness", json={}).status_code == 401


def test_public_paths_open(prod):
    assert prod.get("/healthz").json() == {"status": "ok"}
    login = prod.get("/login")
    assert login.status_code == 200 and "Sign in with Google" in login.text
    assert "no-store" in login.headers["cache-control"]
    assert prod.get("/logout").status_code == 302


def test_login_redirect_to_google_with_hd_hint_state_nonce_pkce(prod):
    r = prod.get("/login?go=1")
    assert r.status_code == 302
    loc = urlsplit(r.headers["location"])
    q = parse_qs(loc.query)
    assert loc.netloc == "accounts.google.com"
    assert q["hd"] == ["drcred.com"] and q["response_type"] == ["code"]
    assert q["redirect_uri"] == ["https://status.example.test/auth/callback"]
    assert q["state"][0] and q["nonce"][0] and q["code_challenge_method"] == ["S256"]
    assert "openid" in q["scope"][0] and "email" in q["scope"][0]


def test_drcred_verified_accepted(prod, monkeypatch):
    r = _login(prod, monkeypatch, GOOD)
    assert r.status_code == 302 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert prod.get("/auth/me").json() == {"auth": True, "email": "brigette@drcred.com"}
    assert prod.get("/payers").status_code == 200
    assert prod.get("/", headers={"accept": "text/html"}).status_code == 200
    assert prod.get("/docs").status_code == 200
    assert prod.get("/login").headers["location"] == "/"


def test_email_is_case_normalised(prod, monkeypatch):
    r = _login(prod, monkeypatch, {**GOOD, "email": "Brigette@DrCred.com"})
    assert r.status_code == 302
    assert prod.get("/auth/me").json()["email"] == "brigette@drcred.com"


@pytest.mark.parametrize(
    "claims",
    [
        {**GOOD, "email": "someone@gmail.com"},                       # wrong domain, even with hd hint
        {**GOOD, "email": "someone@gmail.com", "hd": None},
        {**GOOD, "email": "x@drcred.com.evil.test"},
        {**GOOD, "email": "x@evildrcred.com"},
        {**GOOD, "email": "x@sub.drcred.com"},
        {**GOOD, "email": "a@evil.test@drcred.com"},
        {**GOOD, "hd": None},                                         # drcred address but no hosted-domain claim
        {**GOOD, "hd": "other.com"},
        {**GOOD, "iss": "https://evil.test"},
        {**GOOD, "iss": None},
    ],
)
def test_wrong_domain_or_hd_rejected(prod, monkeypatch, claims):
    r = _login(prod, monkeypatch, claims)
    assert r.status_code == 403
    assert prod.get("/payers").status_code == 401


@pytest.mark.parametrize("verified", [False, "false", None, 0, "yes"])
def test_unverified_email_rejected(prod, monkeypatch, verified):
    claims = {**GOOD}
    if verified is None:
        claims.pop("email_verified")
    else:
        claims["email_verified"] = verified
    r = _login(prod, monkeypatch, claims)
    assert r.status_code == 403
    assert prod.get("/payers").status_code == 401


def test_string_true_is_accepted_only_as_exact_true(prod, monkeypatch):
    assert _login(prod, monkeypatch, {**GOOD, "email_verified": "true"}).status_code == 302


def test_allowed_emails_override_requires_verified(prod, monkeypatch):
    monkeypatch.setenv("ALLOWED_EMAILS", "partner@example.org")
    ok = _login(prod, monkeypatch, {"email": "partner@example.org", "email_verified": True, "iss": "accounts.google.com"})
    assert ok.status_code == 302
    prod.get("/logout")
    bad = _login(prod, monkeypatch, {"email": "partner@example.org", "email_verified": False})
    assert bad.status_code == 403


def test_failed_token_exchange_blocks(prod, monkeypatch):
    async def boom(_request):
        raise ValueError("bad state")

    monkeypatch.setattr(auth, "fetch_userinfo", boom)
    r = prod.get("/auth/callback?code=x&state=bad")
    assert r.status_code == 400
    assert prod.get("/payers").status_code == 401


def test_logout_ends_session(prod, monkeypatch):
    _login(prod, monkeypatch, GOOD)
    assert prod.get("/payers").status_code == 200
    r = prod.post("/logout")
    assert r.status_code == 302 and r.headers["location"] == "/login"
    assert prod.get("/payers").status_code == 401


def test_session_expires_after_12_hours(prod, monkeypatch):
    _login(prod, monkeypatch, GOOD)
    assert prod.get("/payers").status_code == 200
    real = time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + auth.SESSION_MAX_AGE + 60)
    assert prod.get("/payers").status_code == 401


def test_forged_cookie_rejected(prod):
    prod.cookies.set("chs_session", "eyJ1c2VyIjogeyJlbWFpbCI6ICJ4QGRyY3JlZC5jb20ifX0.aaaaaa.bbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert prod.get("/payers").status_code == 401


def test_fail_closed_when_google_credentials_missing(monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(auth, "_oauth", None)
    c = TestClient(app, base_url=HTTPS, follow_redirects=False)
    assert c.get("/healthz").status_code == 200
    page = c.get("/login")
    assert page.status_code == 503 and "Login not configured" in page.text
    assert c.get("/login?go=1").status_code == 503
    assert c.get("/", headers={"accept": "text/html"}).status_code == 503
    for path in GATED_GET:
        assert c.get(path).status_code == 503, path
    assert c.post("/claim-status/parse").status_code == 503
    # even a (forged-by-test) callback cannot create a session
    assert c.get("/auth/callback?code=x&state=y").status_code == 503
    assert c.get("/payers").status_code == 503


def test_local_dev_unchanged_without_auth_required(monkeypatch):
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    c = TestClient(app, follow_redirects=False)
    assert c.get("/payers").status_code == 200
    assert c.get("/").status_code == 200
    assert c.get("/auth/me").json() == {"auth": False}
    assert c.get("/login").status_code == 302


def test_cookie_flags_secure_httponly_lax_in_production(monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("SESSION_SECRET", "unit-test-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    mini = FastAPI()
    auth.install(mini)

    async def fake(_request):
        return dict(GOOD)

    monkeypatch.setattr(auth, "fetch_userinfo", fake)
    c = TestClient(mini, base_url=HTTPS, follow_redirects=False)
    cookie = c.get("/auth/callback?code=x&state=y").headers["set-cookie"].lower()
    for flag in ("httponly", "samesite=lax", "secure", "max-age=43200"):
        assert flag in cookie


def test_index_html_script_tags_are_well_formed():
    """A backslash-escaped closing tag (<\\/script>) swallows the page body and renders it blank."""
    from pathlib import Path

    html_text = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "<\\/script>" not in html_text
    assert html_text.count("<script") == html_text.count("</script>")
    body = html_text[html_text.index("<body"):]
    assert "CHS Provider Status Lookup" in body


def test_oauth_error_detail_logs_code_and_masks_long_tokens():
    class E(Exception):
        error = "invalid_client"
        description = "client not found " + "A" * 40

    detail = auth._oauth_error_detail(E())
    assert "error=invalid_client" in detail and "[redacted]" in detail and "A" * 40 not in detail
