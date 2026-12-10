"""Service-token auth alongside Google SSO, per-row re-run, and plain payer-timeout wording. Synthetic data + mocked Stedi only."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

import auth
import claim_status as cs
from test_claim_status_actions import _demo_batch, _wait

TOKEN = "unit-test-service-token-0123456789abcdef"


@pytest.fixture
def prod(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.setattr(auth, "_oauth", None)
    from app import app

    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def _login(client, monkeypatch):
    async def fake(_request):
        return {"iss": "https://accounts.google.com", "email": "user@drcred.com", "email_verified": True, "hd": "drcred.com"}

    monkeypatch.setattr(auth, "fetch_userinfo", fake)
    client.get("/auth/callback?code=x&state=y")


@pytest.fixture
def mock_app(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    from app import app

    with TestClient(app) as client:
        yield client


# ------------------------------------------------------------------ service token
def test_valid_service_token_allows_claim_status_and_health(prod, monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    for headers in ({"Authorization": f"Bearer {TOKEN}"}, {"X-Service-Token": TOKEN}):
        assert prod.get("/claim-status/batches", headers=headers).status_code == 200
        assert prod.get("/health", headers=headers).status_code == 200


def test_wrong_or_missing_service_token_is_401(prod, monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    assert prod.get("/claim-status/batches").status_code == 401
    assert prod.get("/claim-status/batches", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    assert prod.get("/health", headers={"X-Service-Token": "nope"}).status_code == 401


def test_unset_service_token_disables_token_auth(prod, monkeypatch):
    monkeypatch.delenv("SERVICE_TOKEN", raising=False)
    assert prod.get("/claim-status/batches", headers={"Authorization": "Bearer "}).status_code == 401
    assert prod.get("/claim-status/batches", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401


def test_service_token_does_not_open_other_routes(prod, monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    assert prod.get("/payers", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401


def test_sso_session_still_works_with_service_token_configured(prod, monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    _login(prod, monkeypatch)
    assert prod.get("/claim-status/batches").status_code == 200


def test_service_token_actions_are_logged_as_service_bot_without_member_data(prod, monkeypatch, caplog):
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    with caplog.at_level("INFO", logger="auth"):
        assert prod.get("/claim-status/batches", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    text = caplog.text
    assert "actor=service:bot" in text
    assert TOKEN not in text


# ------------------------------------------------------------------ per-row re-run
def test_row_rerun_rechecks_only_that_row(mock_app):
    b = _demo_batch(mock_app)
    bid = b["id"]
    before = {r["row"]: r.get("checked_at") for r in b["results"] if r}
    target = 16  # synthetic demo row that comes back payer-unavailable
    res = mock_app.post(f"/claim-status/batch/{bid}/rows/{target}/rerun")
    assert res.status_code == 200, res.text
    for _ in range(150):
        after = mock_app.get(f"/claim-status/batch/{bid}").json()
        if target not in (after.get("rerunning_rows") or []):
            break
        time.sleep(0.1)
    assert target not in (after.get("rerunning_rows") or [])
    assert after["status"] == "done"
    now = {r["row"]: r.get("checked_at") for r in after["results"] if r}
    assert now[target] != before[target]
    for row, ts in before.items():
        if row != target:
            assert now[row] == ts


def test_row_rerun_unknown_row_is_404(mock_app):
    b = _demo_batch(mock_app)
    assert mock_app.post(f"/claim-status/batch/{b['id']}/rows/999/rerun").status_code == 404


# ------------------------------------------------------------------ wording
def _flags(*codes):
    return [{"code": c, "detail": "x"} for c in codes]


def test_payer_timeout_wording_uses_payer_name():
    res = {"payer_name": "Priority Health", "flags": _flags("PAYER_UNAVAILABLE"), "root_cause": "The payer is not responding. The payer timed out.",
           "recommended_action": "Retry later (Re-run unresolved).", "actions": ["Retry later (Re-run unresolved)."],
           "steps": ["The payer is not responding. The payer timed out.", "If the cause is the Stedi API key (401), ask an admin to update STEDI_API_KEY in Render; otherwise use Re-run unresolved in a few minutes."],
           "next_action": {"kind": "retry", "headline": "Re-run this claim (the check itself failed)"}}
    out = cs.apply_plain_wording(res)
    assert out["root_cause"] == "Priority Health's system timed out and didn't return a status."
    assert out["recommended_action"] == "Check this claim by calling Priority Health or using Priority Health's provider portal. You can also try 'Re-run this row' later."
    assert out["flags"][0]["label"] == "Payer system timed out"
    assert out["next_action"]["headline"] == "Call or check the Priority Health provider portal"
    blob = json.dumps(out)
    assert "401" not in blob and "API key" not in blob and "E1/E2" not in blob
    assert "not responding" not in blob


def test_401_wording_only_when_auth_failed():
    auth_res = {"payer_name": "Demo Health Plan", "flags": [{"code": "API_ERROR", "detail": "Stedi authentication failed"}],
                "root_cause": "Stedi rejected the API key.", "recommended_action": "Fix STEDI_API_KEY and re-run."}
    out = cs.apply_plain_wording(auth_res)
    assert out["root_cause"] == "Our connection to the claim status service needs attention; contact an admin."
    other = {"payer_name": "Demo Health Plan", "flags": [{"code": "API_ERROR", "detail": "HTTP 500"}], "root_cause": "Stedi or the payer could not process the request."}
    assert cs.apply_plain_wording(dict(other))["root_cause"] == other["root_cause"]


def test_demo_batch_timeout_row_has_plain_wording(mock_app):
    b = _demo_batch(mock_app)
    rows = [r for r in b["results"] if r and any(f.get("code") == "PAYER_UNAVAILABLE" for f in r.get("flags") or [])]
    assert rows
    r = rows[0]
    assert r["root_cause"] == f"{r['payer_name']}'s system timed out and didn't return a status."
    assert "401" not in json.dumps(r.get("steps"))
