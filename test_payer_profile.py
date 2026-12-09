"""Payer profile tests. No live network: all HTTP is mocked."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import carveouts
import payer_profile as pp
from clients import stedi_public


def P(sid, name, pid, *, aliases=(), names=(), programs=(), states=None, cov=("medical",), web=None, score=100, tx=None):
    payer = {"stediId": sid, "displayName": name, "primaryPayerId": pid, "aliases": list(aliases) or [pid],
             "names": list(names), "programs": list(programs), "coverageTypes": list(cov),
             "transactionSupport": tx or {"eligibilityCheck": "SUPPORTED", "claimPayment": "ENROLLMENT_REQUIRED",
                                           "dentalClaimSubmission": "NOT_SUPPORTED"},
             "enrollment": {"ptanRequired": False, "transactionEnrollmentProcesses": {"claimPayment": {"type": "MULTI_STEP", "timeframe": "DAYS"}}},
             "urls": {"website": web} if web else {}}
    if states is not None:
        payer["operatingStates"] = list(states)
    return {"payer": payer, "score": score}


BCBST = P("EZKYS", "BlueCross BlueShield of Tennessee", "SB890", names=["BCBS Tennessee", "Blue Cross Blue Shield of Tennessee"],
          programs=["COMMERCIAL", "MEDICARE", "MEDICAID"], states=["TN"], cov=("dental", "medical", "vision"), web="https://www.bcbst.com", score=231)
BCBST_HMO = P("MPOJX", "BlueCross BlueShield of Tennessee (Chattanooga HMO Plans)", "SB891", states=["TN"], web="https://www.bcbst.com", score=200)
BLUECARE = P("FTZUM", "Medicaid Tennessee BlueCare TennCare Select", "MC390", names=["Tennessee Medicaid (BlueCare/TennCare)"],
             programs=["MEDICAID"], states=["TN"], cov=("dental", "medical", "vision"), web="https://bluecare.bcbst.com", score=2304)
DAVIS = P("QKZWY", "Davis Vision", "00157", aliases=["00157", "5702", "V0QJA"], names=["GE Vision Care Benefits", "Versant Health"],
          cov=("medical", "vision"), web="https://davisvision.com", score=500)
SUPERIOR = P("IPUKT", "Superior Vision", "13305", names=["Superior Vision Services", "Versant Health"], cov=("medical", "vision"), score=231)
CIGNA = P("HGJLR", "Cigna", "62308", aliases=["62308", "CIGNA"], names=["Cigna Behavioral Health", "Cigna Dental DPPO"],
          states=["NATIONAL"], cov=("dental", "medical", "vision"), web="https://www.cigna.com", score=32954)


def page(objs: list[dict[str, Any]]) -> str:
    """Build a page shaped like Stedi's Next.js flight payload."""
    body = '23:["$","$L24",null,{"state":{"queries":[{"state":{"data":{"pages":[{"items":' + json.dumps(objs) + "}]}}}]}}]\n"
    half = len(body) // 2
    chunks = [json.dumps([1, body[:half]]), json.dumps([1, body[half:]])]
    return "<html><body>" + "".join(f"<script>self.__next_f.push({c})</script>" for c in chunks) + "</body></html>"


SEARCHES = {
    "bluecare tennessee": [BLUECARE, BCBST, BCBST_HMO],
    "blue cross blue shield of tennessee": [BCBST, BCBST_HMO, BLUECARE],
    "versant health": [DAVIS, SUPERIOR],
    "davis vision": [DAVIS, SUPERIOR],
    "cigna": [CIGNA],
    "cigna behavioral health": [CIGNA],
    "zzz unknown plan": [],
}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(stedi_public, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(stedi_public, "MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.delenv("STEDI_API_KEY", raising=False)


def public_handler(calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "www.stedi.com" and request.url.path == "/healthcare/network":
            q = request.url.params.get("search", "").lower()
            return httpx.Response(200, text=page(SEARCHES.get(q, [])))
        if request.url.host == "www.stedi.com":
            return httpx.Response(404, text="nope")
        if request.url.host == "davisvision.com":
            if request.url.path in {"", "/"}:
                return httpx.Response(200, text='<a href="/providers/">For providers</a> eye care')
            return httpx.Response(200, text="<p>Behavioral health questions? Our partner Magellan can help.</p>")
        return httpx.Response(404)
    return handler


async def profile(name, state=None, live=False, calls=None):
    calls = [] if calls is None else calls
    async with httpx.AsyncClient(transport=httpx.MockTransport(public_handler(calls))) as client:
        return await pp.payer_profile(client, name, state, live=live)


def test_parse_payer_objects_dedupes() -> None:
    objs = stedi_public.parse_payer_objects(page([BCBST, BLUECARE, BCBST]))
    assert [o["payer"]["stediId"] for o in objs] == ["EZKYS", "FTZUM"]
    assert stedi_public.parse_payer_objects("<html>nothing</html>") == []


async def test_public_search_is_cached() -> None:
    calls: list[str] = []
    first = await profile("Cigna", "TN", calls=calls)
    n = len(calls)
    second = await profile("Cigna", "TN", calls=calls)
    assert n == 1 and len(calls) == n
    assert first["payer"]["primary_payer_id"] == second["payer"]["primary_payer_id"] == "62308"
    assert first["source"]["type"] == "stedi_public"


async def test_bluecare_is_line_of_business_of_bcbst() -> None:
    r = await profile("BlueCare Tennessee", "TN")
    rel = r["relationship"]
    assert r["payer"]["stedi_payer_id"] == "FTZUM"
    assert rel["kind"] == "line_of_business"
    assert rel["parent"]["name"] == "BlueCross BlueShield of Tennessee"
    assert rel["parent"]["primary_payer_id"] == "SB890"
    assert any("subsidiary" in e for e in rel["parent"]["evidence"])
    assert r["states"]["requested_state_covered"] is True
    assert r["carve_outs"]["behavioral_health"]["status"] == "no"
    assert r["carve_outs"]["dental"]["status"] == "yes"
    assert "Renaissance" in r["carve_outs"]["dental"]["vendor"]
    assert r["carve_outs"]["physical_therapy"]["status"] == "unknown"


async def test_bcbst_is_payer_and_chattanooga_hmo_is_lob() -> None:
    r = await profile("Blue Cross Blue Shield of Tennessee", "TN")
    assert r["payer"]["stedi_payer_id"] == "EZKYS"
    assert r["relationship"]["kind"] == "payer"
    assert r["carve_outs"]["behavioral_health"]["status"] == "no"
    hmo = pp.normalize_payer(BCBST_HMO)
    parent = pp.find_parent(hmo, [pp.normalize_payer(BCBST), hmo], "BCBST Chattanooga HMO")
    assert parent and parent["stedi_payer_id"] == "EZKYS"


async def test_other_name_ambiguous() -> None:
    r = await profile("Versant Health", "TN")
    rel = r["relationship"]
    assert rel["kind"] == "other_name_ambiguous"
    assert rel["has_own_payer_id"] is False
    assert rel["also_listed_under"][0]["name"] == "Superior Vision"


async def test_no_states_listed_is_not_confirmed() -> None:
    r = await profile("Davis Vision", "TN")
    assert r["relationship"]["kind"] == "payer"
    assert r["states"]["requested_state_covered"] is None
    assert "does not list" in r["states"]["plain"]
    assert r["coverage"]["vision"] and not r["coverage"]["dental"]
    assert all(v["status"] == "unknown" and v["evidence"] == [] for v in r["carve_outs"].values())
    assert r["transactions"]["enrollment_required"] == ["835 ERA"]


async def test_live_check_gives_leads_only() -> None:
    r = await profile("Davis Vision", "TN", live=True)
    live = r["live_check"]
    assert live["ran"] and live["confidence"] == "low"
    assert any(i["vendor"] == "Magellan" and i["category"] == "behavioral_health" for i in live["indicators"])
    assert r["carve_outs"]["behavioral_health"]["status"] == "unknown"


async def test_not_found() -> None:
    r = await profile("zzz unknown plan")
    assert r["relationship"]["kind"] == "not_found"
    assert r["payer"] is None


async def test_invalid_state() -> None:
    with pytest.raises(ValueError):
        await profile("Cigna", "ZZ")


def test_carveout_state_rules() -> None:
    cigna = carveouts.family_for("Cigna", stedi_id="HGJLR")
    tn = carveouts.lookup_carveouts(cigna, "TN")
    assert tn["behavioral_health"]["status"] == "yes" and "Evernorth" in tn["behavioral_health"]["vendor"]
    assert tn["physical_therapy"]["status"] == "yes" and tn["physical_therapy"]["evidence"]
    assert carveouts.lookup_carveouts(cigna, "ID")["physical_therapy"]["status"] == "unknown"
    aetna = carveouts.family_for("Aetna", stedi_id="HPQRS")
    assert carveouts.lookup_carveouts(aetna, "TN")["physical_therapy"]["status"] == "unknown"
    fb = carveouts.family_for("Florida Blue")
    assert carveouts.lookup_carveouts(fb, "FL")["behavioral_health"]["status"] == "yes"
    assert carveouts.lookup_carveouts(fb, "TN")["behavioral_health"]["status"] == "unknown"
    assert carveouts.family_for("UnitedHealthcare Community Plan of Tennessee")["id"] == "uhc_cp_tn"
    assert carveouts.family_for("Aetna Better Health of Florida") is None


def test_every_table_row_is_sourced() -> None:
    for e in carveouts.ENTRIES:
        assert e["sources"], e
        for s in e["sources"]:
            assert carveouts.S[s]["url"].startswith("https://")
        assert e["status"] in {"yes", "no", "partial"}
    assert carveouts.table_rows()


async def test_stedi_api_used_when_key_set_and_key_not_leaked(monkeypatch) -> None:
    secret = "test-key-should-never-appear"
    monkeypatch.setenv("STEDI_API_KEY", secret)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        assert request.headers.get("Authorization") == secret
        return httpx.Response(200, json={"items": [CIGNA]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await pp.payer_profile(client, "Cigna", "TN")
    assert seen == ["payers.us.stedi.com"]
    assert r["source"]["type"] == "stedi_api"
    assert secret not in json.dumps(r)


async def test_stedi_api_failure_falls_back_to_public(monkeypatch) -> None:
    monkeypatch.setenv("STEDI_API_KEY", "bad-key")
    pub = public_handler([])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "payers.us.stedi.com":
            return httpx.Response(401)
        return pub(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await pp.payer_profile(client, "Cigna", "TN")
    assert r["source"]["type"] == "stedi_public" and "PermissionError" in r["source"]["note"]
    assert "bad-key" not in json.dumps(r)


def test_api_endpoints(monkeypatch) -> None:
    import app as app_module

    async def fake(client, name, state=None, live=False):
        if state == "ZZ":
            raise ValueError("state must be a 2-letter US state code")
        return {"query": {"name": name, "state": state, "live": live}, "relationship": {"kind": "payer"}}

    monkeypatch.setattr(pp, "payer_profile", fake)
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with TestClient(app_module.app) as c:
        r = c.get("/payer-profile", params={"name": "Cigna", "state": "TN"})
        assert r.status_code == 200 and r.json()["query"] == {"name": "Cigna", "state": "TN", "live": False}
        assert c.get("/payer-profile", params={"name": "Cigna", "state": "ZZ"}).status_code == 400
        assert c.get("/payer-profile").status_code in {400, 422}
        t = c.get("/payer-profile/carve-out-table").json()
        assert t["rows"] and t["last_verified"] == carveouts.LAST_VERIFIED


def test_cli_accepts_payer_profile() -> None:
    import cli

    assert cli._normalize_argv(["payer-profile", "Cigna", "--state", "TN"])[0] == "payer-profile"
