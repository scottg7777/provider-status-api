"""Look-up-and-fill tests (payer ID from name, provider name <-> NPI). Synthetic data and mocked sources only."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import claim_status as cs
import claim_status_enrich as enrich
import claim_status_input as cin
import claim_status_mock as cmock
import claim_status_ocr as ocr
from test_claim_status import NPI, NPI2, SYN, TODAY

BCBS_MI_NAME = "Blue Cross Blue Shield MI"


# ------------------------------------------------------------------ name normalization + scoring
def test_state_abbreviations_and_of_are_normalized():
    a = enrich.parse_payer_name("BCBS MI")
    b = enrich.parse_payer_name("Blue Cross Blue Shield MI")
    c = enrich.parse_payer_name("Blue Cross Blue Shield of Michigan")
    assert set(a[0]) == set(b[0]) == set(c[0]) == {"blue", "cross", "shield", "michigan"}
    assert a[1] == b[1] == c[1] == {"MI"}
    assert enrich.parse_payer_name("Aetna")[1] == set()
    # 'in' in the middle of a name is not Indiana; a trailing code and 'of XX' are states
    assert enrich.parse_payer_name("Plans in Motion Health")[1] == set()
    assert enrich.parse_payer_name("Anthem of NY")[1] == {"NY"}
    assert enrich.parse_payer_name("Empire New York Health")[1] == {"NY"}


def test_bcbs_mi_scores_michigan_plain_plan_first():
    cands = cmock.mock_payer_search(BCBS_MI_NAME)
    pick = enrich.choose_payer(BCBS_MI_NAME, cands)
    assert pick["reasonable"] and pick["best"]["id"] == "00710"
    order = [s["id"] for s in pick["scored"]]
    assert order[0] == "00710"
    assert order.index("11349") < order.index("241")  # CareCentrix (carve-out, right state) still ranks below the plain plan
    assert {a["id"] for a in pick["alternates"]} >= {"32002", "11349", "241"}
    # specialty carve-outs lose to the plain payer, the wrong state loses most
    scores = {s["id"]: s["score"] for s in pick["scored"]}
    assert scores["00710"] > scores["11349"] > scores["241"]


def test_no_state_in_name_refuses_to_guess_without_billing_state():
    cands = cmock.mock_payer_search("Blue Cross Blue Shield")
    assert not enrich.choose_payer("Blue Cross Blue Shield", cands)["reasonable"]
    assert enrich.choose_payer("Blue Cross Blue Shield", cands, "MI")["best"]["id"] == "00710"
    tx = enrich.choose_payer("Blue Cross Blue Shield", cands, "TX")
    assert tx["reasonable"] and tx["best"]["id"] == "84980"


def test_unrelated_name_is_not_a_match():
    assert not enrich.choose_payer("Totally Different Insurance Co", cmock.mock_payer_search("Blue Cross Blue Shield"))["reasonable"]


def test_ocr_keeps_state_suffix_from_carrier_block_and_box_11c():
    lines = ["Blue Cross Blue Shield MI", "P.O. Box 7355", "London, KY 40742"]
    assert ocr.choose_payer_name(lines, 90, "Blue Cross Blue Shield MI", 88)[0] == BCBS_MI_NAME
    # carrier block lost the state, box 11c has it
    assert ocr.choose_payer_name(["Blue Cross Blue Shield", "P.O. Box 7355"], 90, "Blue Cross Blue Shield MI", 88)[0] == BCBS_MI_NAME
    # state code wrapped onto its own line / misread 'Ml'
    assert ocr.choose_payer_name(["Blue Cross Blue Shield", "MI", "P.O. Box 7355"], 90, "", 0)[0] == BCBS_MI_NAME
    assert ocr.choose_payer_name(["Blue Cross Blue Shield Ml", "P.O. Box 7355"], 90, "", 0)[0] == BCBS_MI_NAME
    # an unrelated 11c plan name never replaces the carrier name
    assert ocr.choose_payer_name(["Demo Health Plan", "P.O. Box 1"], 99, "Open Choice PPO", 90)[0] == "Demo Health Plan"


# ------------------------------------------------------------------ API: payer ID auto-fill (mock payer directory)
@pytest.fixture()
def mock_client(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    from app import app

    with TestClient(app) as c:
        yield c


def _csv_row(**over: Any) -> dict[str, Any]:
    return {**SYN, "payer_name": BCBS_MI_NAME, "payer_id": "", "member_id": "ZZPAID001", **over}


def test_csv_row_gets_bcbs_mi_payer_id_filled_flagged_and_gated(mock_client):
    r = mock_client.post("/claim-status/validate", json={"rows": [_csv_row()]}).json()["rows"][0]
    assert r["data"]["payer_id"] == "00710" and r["data"]["payer_name"] == BCBS_MI_NAME
    f = r["autofill"]["fields"]["payer_id"]
    assert f["reason"] == "Filled in Blue Cross Blue Shield of Michigan (00710) from the payer name \u2013 confirm"
    assert {a["id"] for a in f["alternates"]} >= {"32002", "11349", "241"}
    assert r["autofill"]["confirmed"] is False
    # the confirm gate: not sendable until a person confirms the filled-in value
    assert mock_client.post("/claim-status/batch", json={"rows": [r]}).status_code == 400
    r["autofill"]["confirmed"] = True
    ok = mock_client.post("/claim-status/batch", json={"rows": [r]})
    assert ok.status_code == 200


def test_recheck_keeps_confirmation_and_an_edit_drops_the_flag(mock_client):
    r = mock_client.post("/claim-status/validate", json={"rows": [_csv_row()]}).json()["rows"][0]
    r["autofill"]["confirmed"] = True
    again = mock_client.post("/claim-status/validate", json={"rows": [r]}).json()["rows"][0]
    assert again["data"]["payer_id"] == "00710" and again["autofill"]["confirmed"] is True
    again["data"]["payer_id"] = "32002"  # biller switches to an alternate
    edited = mock_client.post("/claim-status/validate", json={"rows": [again]}).json()["rows"][0]
    assert edited["data"]["payer_id"] == "32002" and "autofill" not in edited
    # clearing the ID re-resolves it
    edited["data"]["payer_id"] = ""
    back = mock_client.post("/claim-status/validate", json={"rows": [edited]}).json()["rows"][0]
    assert back["data"]["payer_id"] == "00710" and back["autofill"]["confirmed"] is False


def test_exact_payer_name_fills_without_a_gate_and_unknown_stays_blank(mock_client):
    r = mock_client.post("/claim-status/validate", json={"rows": [_csv_row(payer_name="Demo Health Plan"), _csv_row(payer_name="Zzz Unlisted Plan")]}).json()["rows"]
    assert r[0]["data"]["payer_id"] == "00999" and "autofill" not in r[0]
    assert r[1]["data"]["payer_id"] == ""
    assert mock_client.post("/claim-status/batch", json={"rows": [r[0]]}).status_code == 200


def test_state_less_ambiguous_name_stays_blank_with_options(mock_client):
    r = mock_client.post("/claim-status/validate", json={"rows": [_csv_row(payer_name="Blue Cross Blue Shield")]}).json()["rows"][0]
    assert r["data"]["payer_id"] == ""
    f = r["autofill"]["fields"].get("payer_id")
    assert f is None or not r["data"]["payer_id"]
    assert any("several payers match" in w.lower() for w in r["warnings"])


def test_scanned_form_bcbs_mi_fills_00710_flagged(mock_client):
    import synthetic_cms1500 as syn

    pdf = syn.make_pdf({"payer": [BCBS_MI_NAME, "P.O. Box 7355", "London, KY 40742"]})
    r = mock_client.post("/claim-status/parse", files={"files": ("scan.pdf", pdf, "application/pdf")}).json()["rows"][0]
    assert r["data"]["payer_name"] == BCBS_MI_NAME and r["data"]["payer_id"] == "00710"
    f = r["ocr"]["fields"]["payer_id"]
    assert f["flagged"] and "payer_id" in r["ocr"]["flagged"] and r["ocr"]["confirmed"] is False
    assert f["reason"].startswith("Filled in Blue Cross Blue Shield of Michigan (00710)") and f["reason"].endswith("confirm")
    assert {a["id"] for a in f["alternates"]} >= {"32002", "11349", "241"}
    # Re-check must not undo a confirmation
    r["ocr"]["confirmed"] = True
    again = mock_client.post("/claim-status/validate", json={"rows": [r]}).json()["rows"][0]
    assert again["ocr"]["confirmed"] is True and again["data"]["payer_id"] == "00710"


def test_csv_upload_rows_are_enriched_too(mock_client):
    csv_text = ",".join(cin.KEYS) + "\n" + ",".join(
        [BCBS_MI_NAME, "", NPI, "", "", "", "ZZPAID777", "Csv", "Person", "1980-01-01", "F", "Y", "", "", "", "", "2026-11-20", "2026-11-20", "100.00", "", "", "", "90837", "", ""]) + "\n"
    parsed = mock_client.post("/claim-status/parse", files={"files": ("c.csv", csv_text.encode(), "text/csv")}).json()
    row = parsed["rows"][0]
    assert row["data"]["payer_id"] == "00710" and row["autofill"]["fields"]["payer_id"]["source"] == "payer_lookup"


# ------------------------------------------------------------------ NPPES fills (injected fakes, no network)
class FakeResolver:
    def __init__(self, result: dict[str, Any]):
        self.result, self.calls = result, []

    async def resolve(self, name, pid, *, fuzzy=False, context_state=None):
        self.calls.append((name, context_state))
        return self.result


def _run(rows, *, resolver=None, payers=False, nppes=True):
    asyncio.run(enrich.enrich_rows(rows, resolver=resolver, nppes_client=None, payers=payers, nppes=nppes,
                                   validate=cin.validate_row, valid_npi=__import__("clients.npi_util", fromlist=["x"]).validate_npi))


def _vrow(**over):
    return cin.validate_row({**SYN, **over}, 1, today=TODAY)


def test_provider_name_filled_from_npi(monkeypatch):
    async def fake_lookup(_c, npi):
        return {"npi": npi, "found": True, "name": "SYNTHETIC CLINIC LLC" if npi == NPI else "Pat Rendering", "practice_addresses": [{"state": "TX"}]}

    monkeypatch.setattr(enrich, "lookup_npi", fake_lookup)
    rows = [_vrow(payer_id="00999")]
    _run(rows)
    r = rows[0]
    assert r["data"]["billing_provider_name"] == "SYNTHETIC CLINIC LLC" and r["data"]["rendering_provider_name"] == "Pat Rendering"
    f = r["autofill"]["fields"]["billing_provider_name"]
    assert "NPPES" in f["reason"] and f["reason"].endswith("confirm") and r["autofill"]["confirmed"] is False
    assert enrich.pending_autofill(r) == ["billing_provider_name", "rendering_provider_name"]


def test_npi_filled_from_name_only_when_one_registry_match(monkeypatch):
    async def fake_lookup(_c, npi):
        return {"npi": npi, "found": True, "name": "x", "practice_addresses": []}

    def entry(npi, name):
        return {"npi": npi, "type": "organization", "name": name, "active": True, "practice_address": {"state": "OH"}}

    async def fake_search(_c, name, *, kind, state):
        if name == "Synthetic Clinic LLC":
            return [entry(NPI, "SYNTHETIC CLINIC LLC"), entry(NPI2, "OTHER CLINIC")]
        return [entry(NPI, "DUPLICATE NAME INC"), entry(NPI2, "Duplicate Name Inc.")]

    monkeypatch.setattr(enrich, "lookup_npi", fake_lookup)
    monkeypatch.setattr(enrich, "search_provider_name", fake_search)
    rows = [_vrow(payer_id="00999", billing_npi="", billing_tin="009999999", rendering_npi="", billing_provider_name="Synthetic Clinic LLC"),
            _vrow(payer_id="00999", billing_npi="", billing_tin="009999999", rendering_npi="", billing_provider_name="Duplicate Name Inc")]
    _run(rows)
    assert rows[0]["data"]["billing_npi"] == NPI and rows[0]["autofill"]["fields"]["billing_npi"]["reason"].endswith("confirm")
    assert rows[1]["data"]["billing_npi"] == ""  # two registry entries match: not guessed
    alts = rows[1]["autofill"]["fields"]["billing_npi"]["alternates"]
    assert {a["id"] for a in alts} == {NPI, NPI2}


def test_name_npi_mismatch_and_unknown_npi_are_noted_not_changed(monkeypatch):
    async def fake_lookup(_c, npi):
        if npi == NPI:
            return {"npi": npi, "found": True, "name": "REAL CLINIC", "practice_addresses": []}
        return {"npi": npi, "found": False, "name": None, "practice_addresses": []}

    monkeypatch.setattr(enrich, "lookup_npi", fake_lookup)
    rows = [_vrow(payer_id="00999", billing_provider_name="Some Other Practice", rendering_npi=NPI2)]
    _run(rows)
    r = rows[0]
    assert r["data"]["billing_provider_name"] == "Some Other Practice"
    assert any("registered to REAL CLINIC" in w for w in r["warnings"]) and any("not found in the NPPES" in w for w in r["warnings"])


def test_billing_state_breaks_a_state_less_payer_tie(monkeypatch):
    async def fake_lookup(_c, npi):
        return {"npi": npi, "found": True, "name": "TX CLINIC", "practice_addresses": [{"state": "TX"}]}

    monkeypatch.setattr(enrich, "lookup_npi", fake_lookup)
    seen = {}

    class R:
        async def resolve(self, name, pid, *, fuzzy=False, context_state=None):
            seen["ctx"] = context_state
            return {"payer_id": "84980", "name": "Blue Cross Blue Shield of Texas", "claim_status_support": "SUPPORTED", "error": None, "auto_filled": True,
                    "fill_reason": "from the payer name and the billing provider's state (TX)", "alternates": [{"id": "00710", "name": "BCBS MI"}]}

    rows = [_vrow(payer_name="Blue Cross Blue Shield", payer_id="")]
    _run(rows, resolver=R(), payers=True)
    assert seen["ctx"] == "TX" and rows[0]["data"]["payer_id"] == "84980"
    assert "billing provider's state (TX)" in rows[0]["autofill"]["fields"]["payer_id"]["reason"]


def test_lookup_failures_never_raise_or_block(monkeypatch):
    async def boom(*_a, **_k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(enrich, "lookup_npi", boom)
    rows = [_vrow(payer_id="00999")]
    _run(rows)
    assert rows[0]["errors"] == [] and "autofill" not in rows[0]


def test_batch_run_never_fuzzy_matches(monkeypatch):
    """check_claim keeps the strict resolver: an ambiguous payer name stays PAYER_UNRESOLVED at run time."""
    async def go():
        async with httpx.AsyncClient(transport=cmock.mock_transport()) as client:
            res = await cs.check_claim(client, _vrow(payer_name="Blue Cross Blue Shield", payer_id="", member_id="ZZPAID001"),
                                       cs.PayerResolver(client, mock=True), mock=True, today=TODAY)
            return res

    res = asyncio.run(go())
    assert res["flags"][0]["code"] == "PAYER_UNRESOLVED"
