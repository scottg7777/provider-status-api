"""Batch claim status tests. Synthetic data + mocked HTTP only - no network, no real members."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import stat
import time
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import claim_status as cs
import claim_status_input as cin
import claim_status_mock as cmock
from clients.registry import STEDI_CLAIM_STATUS_URL, STEDI_PAYERS_BASE

TODAY = date(2026, 12, 8)
NPI = "1999999984"  # Stedi's documented test NPI (passes the Luhn check)
NPI2 = "1234567893"
SYN = {
    "payer_name": "Demo Health Plan", "payer_id": "00999", "billing_npi": NPI, "billing_tin": "009999999",
    "billing_etin": "", "rendering_npi": NPI2, "member_id": "QQSYN12345", "subscriber_first_name": "Zelda", "subscriber_last_name": "Quuxworth",
    "subscriber_dob": "1971-01-01", "subscriber_gender": "F", "patient_is_subscriber": "Y", "patient_first_name": "",
    "patient_last_name": "", "patient_dob": "", "patient_gender": "", "dos_from": "2026-11-20", "dos_to": "2026-11-20",
    "billed_amount": "180.00", "expected_amount": "", "patient_account_number": "ACCT-1", "payer_claim_number": "", "cpt_codes": "90837",
}
PHI_VALUES = ("QQSYN12345", "Zelda", "ZELDA", "Quuxworth", "QUUXWORTH", "1971-01-01", "19710101")


def row(**over: Any) -> dict[str, Any]:
    return cin.validate_row({**SYN, **over}, 1, today=TODAY)


def no_phi(obj: Any) -> None:
    dumped = json.dumps(obj)
    for v in PHI_VALUES:
        assert v not in dumped, v


async def _nosleep(_s: float) -> None:
    return None


# ------------------------------------------------------------------ parsing / validation
def test_csv_tolerant_headers_and_relationship():
    text = (
        "Insurance,Payor ID,Group NPI,Tax ID,Insured ID,Insured First Name,Insured Last Name,Insured DOB,Insured Sex,"
        "Relationship to Insured,Patient First Name,Patient Last Name,Patient DOB,Patient Sex,DOS,Charges,Acct #,ICN,Mystery\n"
        "Demo Health Plan,00999,1999999984,00-9999999,QQSYN12345,Zelda,Quuxworth,01/01/1971,F,Child,Kid,Quuxworth,6/15/2012,M,11/20/2026,\"$1,180.00\",ACCT-1,PCN1,x\n"
    )
    rows, mapped, unmapped = cin.parse_csv_text(text)
    assert unmapped == ["Mystery"]
    r = cin.validate_row(rows[0], 1, today=TODAY)
    assert r["errors"] == []
    d = r["data"]
    assert d["payer_id"] == "00999" and d["billing_tin"] == "009999999"
    assert d["patient_is_subscriber"] == "N" and d["patient_dob"] == "2012-06-15"
    assert d["dos_from"] == d["dos_to"] == "2026-11-20"
    assert d["billed_amount"] == "1180.00" and d["payer_claim_number"] == "PCN1"


def test_xlsx_template_roundtrip_keeps_leading_zeros():
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(cin.template_xlsx()))
    ws = wb["Claims"]
    ws.append([SYN[k] for k in cin.KEYS])
    out = io.BytesIO()
    wb.save(out)
    parsed = cin.parse_upload("claims.xlsx", out.getvalue())
    assert parsed["source"] == "xlsx" and parsed["count"] == 1
    assert parsed["rows"][0]["data"]["payer_id"] == "00999"
    assert "Instructions" in wb.sheetnames


def test_template_csv_has_all_columns():
    header = cin.template_csv().strip().split(",")
    assert len(header) == len(cin.COLUMNS) and header[0] == "Payer Name"


def test_header_row_required():
    with pytest.raises(ValueError):
        cin.parse_csv_text("a,b\n1,2\n")


def test_validation_errors_never_echo_values():
    r = row(billing_npi="1234567890", billing_tin="", member_id="", subscriber_dob="", dos_from="2027-01-01", billed_amount="abc",
            subscriber_gender="Q")
    msgs = " ".join(r["errors"])
    assert "Billing NPI" in msgs and "Member ID" in msgs and "future" in msgs and "Billed Amount" in msgs
    assert "Subscriber DOB" in msgs and "Subscriber Gender" in msgs
    assert "1234567890" not in msgs and "abc" not in msgs


def test_validation_dependent_rules_and_dos_order():
    r = row(patient_is_subscriber="N", patient_first_name="", patient_last_name="")
    assert any("Patient Name" in e for e in r["errors"])
    r = row(dos_from="2026-11-20", dos_to="2026-11-10")
    assert any("before" in e for e in r["errors"])
    r = row(patient_is_subscriber="", patient_first_name="Kid", patient_last_name="Quuxworth", patient_dob="2012-06-15")
    assert r["data"]["patient_is_subscriber"] == "N" and r["warnings"]


def test_max_rows():
    text = ",".join(h for _, h, _ in cin.COLUMNS) + "\n" + "\n".join(["Demo,00999"] * (cin.MAX_ROWS + 1))
    with pytest.raises(ValueError):
        cin.parse_csv_text(text)


# ------------------------------------------------------------------ request building
def test_build_request_self_base_window_and_leading_zeros():
    body = cs.build_request(row()["data"], "00999", 1, today=TODAY)
    assert body["tradingPartnerServiceId"] == "00999"
    assert body["providers"] == [{"providerType": "BillingProvider", "npi": NPI}]
    assert body["subscriber"] == {"memberId": "QQSYN12345", "firstName": "Zelda", "lastName": "Quuxworth", "dateOfBirth": "19710101", "gender": "F"}
    assert "dependent" not in body
    assert body["encounter"] == {"beginningDateOfService": "20261113", "endDateOfService": "20261127"}
    assert "organizationName" not in json.dumps(body)


def test_build_request_clamps_to_today():
    body = cs.build_request(row(dos_from="2026-12-05", dos_to="2026-12-06")["data"], "00999", 1, today=TODAY)
    assert body["encounter"]["endDateOfService"] == "20261208"
    assert body["encounter"]["beginningDateOfService"] == "20261128"


def test_build_request_dependent():
    d = row(patient_is_subscriber="N", patient_first_name="Kid", patient_last_name="Quuxworth", patient_dob="2012-06-15", patient_gender="M",
            subscriber_dob="", subscriber_gender="")["data"]
    body = cs.build_request(d, "00999", 1, today=TODAY)
    assert body["dependent"] == {"firstName": "Kid", "lastName": "Quuxworth", "dateOfBirth": "20120615", "gender": "M"}
    assert "dateOfBirth" not in body["subscriber"] and "gender" not in body["subscriber"]
    d2 = {**d, "subscriber_dob": "1971-01-01", "subscriber_gender": "U"}
    assert "dateOfBirth" not in cs.build_request(d2, "00999", 1, today=TODAY)["subscriber"]  # DOB/gender only as a pair


def test_build_request_attempt2_and_3():
    d = row()["data"]
    b2 = cs.build_request(d, "00999", 2, today=TODAY)
    assert b2["encounter"] == {"beginningDateOfService": "20261120", "endDateOfService": "20261120", "submittedAmount": "180.00"}
    assert {"providerType": "ServiceProvider", "npi": NPI2} in b2["providers"]
    b2n = cs.build_request({**d, "payer_claim_number": "PCN9"}, "00999", 2, today=TODAY, narrow=True)
    assert b2n["encounter"]["tradingPartnerClaimNumber"] == "PCN9"
    b3 = cs.build_request(d, "00999", 3, today=TODAY)
    assert b3["providers"] == [{"providerType": "BillingProvider", "taxId": "009999999"}]
    assert cs.build_request({**d, "billing_tin": ""}, "00999", 3, today=TODAY) is None


# ------------------------------------------------------------------ retry logic (mocked HTTP)
def _member_row(member: str, **over: Any) -> dict[str, Any]:
    return row(member_id=member, **over)


async def _check(r: dict[str, Any], *, transport: httpx.MockTransport | None = None, state: dict | None = None) -> dict[str, Any]:
    state = state if state is not None else {}
    async with httpx.AsyncClient(transport=transport or cmock.mock_transport(state)) as client:
        resolver = cs.PayerResolver(client, mock=True)
        return await cs.check_claim(client, r, resolver, mock=True, today=TODAY, sleep=_nosleep)


async def test_retry_matches_on_attempt_2():
    state: dict[str, Any] = {}
    res = await _check(_member_row("ZZRETRY001"), state=state)
    assert res["matched_attempt"].startswith("2") and res["bucket"] == "paid"
    assert [a["outcome"] for a in res["attempts"]] == ["not_found", "found"]
    assert "submittedAmount" not in state["bodies"][0]["encounter"] and state["bodies"][1]["encounter"]["submittedAmount"] == "180.00"


async def test_retry_matches_on_tin_attempt_3():
    state: dict[str, Any] = {}
    res = await _check(_member_row("ZZTINONLY001"), state=state)
    assert res["matched_attempt"].startswith("3")
    assert len(state["bodies"]) == 3 and "taxId" in state["bodies"][2]["providers"][0]


async def test_not_found_after_all_attempts():
    res = await _check(_member_row("ZZNOTFOUND001"))
    assert len(res["attempts"]) == 3 and res["bucket"] == "not_found" and res["problem"]
    assert "277CA" in " ".join(res["actions"])
    no_phi(res)


async def test_429_backoff_then_success():
    sleeps: list[float] = []

    async def rec(s: float) -> None:
        sleeps.append(s)

    async with httpx.AsyncClient(transport=cmock.mock_transport({})) as client:
        res = await cs.check_claim(client, _member_row("ZZRATELIMIT001"), cs.PayerResolver(client, mock=True), mock=True, today=TODAY, sleep=rec)
    assert res["bucket"] == "paid" and len(sleeps) == 1


async def test_5xx_exhausted_reports_error():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"message": "down"})

    res = await _check(row(), transport=httpx.MockTransport(handler))
    assert calls["n"] == cs.HTTP_MAX_RETRIES + 1
    assert res["bucket"] == "error" and res["attempts"][0]["http_status"] == 503


async def test_485_narrows_with_payer_claim_number():
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "tradingPartnerClaimNumber" not in body["encounter"]:
            return httpx.Response(200, json={"claims": [{"claimStatus": {"statusCategoryCode": "E0", "statusCode": "485"}}]})
        return httpx.Response(200, json={"claims": [{"claimStatus": {"statusCategoryCode": "P1", "statusCode": "20", "tradingPartnerClaimNumber": "PCN9"}}]})

    res = await _check(row(payer_claim_number="PCN9"), transport=httpx.MockTransport(handler))
    assert res["matched_attempt"].startswith("2") and seen[1]["encounter"]["tradingPartnerClaimNumber"] == "PCN9"


async def test_live_path_uses_payer_search_and_auth(monkeypatch):
    monkeypatch.setenv("STEDI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("PAYER_CACHE_DIR", "/nonexistent-cache-dir-for-tests")
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(f"{STEDI_PAYERS_BASE}/payers/search"):
            return httpx.Response(200, json={"items": [{"payer": {"stediId": "TSTPY", "displayName": "Test Payer", "primaryPayerId": "00777",
                                                                   "aliases": ["00777"], "transactionSupport": {"claimStatus": "SUPPORTED"}}}]})
        if url == STEDI_CLAIM_STATUS_URL:
            seen["auth"] = request.headers.get("Authorization")
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"claims": [{"claimStatus": {"statusCategoryCode": "P1", "statusCode": "20"}}]})
        return httpx.Response(404)

    from clients import stedi_public
    monkeypatch.setattr(stedi_public, "cache_get", lambda k: None)
    monkeypatch.setattr(stedi_public, "cache_put", lambda k, v: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await cs.check_claim(client, row(payer_id="", payer_name="Test Payer"), cs.PayerResolver(client), today=TODAY, sleep=_nosleep)
    assert seen["auth"] == "test-key-not-real" and seen["body"]["tradingPartnerServiceId"] == "00777"
    assert res["bucket"] == "pending" and res["payer_id"] == "00777"


async def test_payer_not_supported_skips_call():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500)

    res = await _check(row(payer_id="", payer_name="Paper Only Benefits"), transport=httpx.MockTransport(handler))
    assert calls["n"] == 0 and res["flags"][0]["code"] == "PAYER_NOT_SUPPORTED"


async def test_live_requires_key(monkeypatch):
    monkeypatch.delenv("STEDI_API_KEY", raising=False)
    async with httpx.AsyncClient(transport=cmock.mock_transport({})) as client:
        with pytest.raises(RuntimeError):
            await cs.run_rows(client, [row()], mock=False)


# ------------------------------------------------------------------ response parsing
FULL = {
    "claims": [{
        "claimStatus": {"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "120.00", "submittedAmount": "300.00",
                        "paidDate": "2026-11-30", "checkIssueDate": "2026-12-01", "checkNumber": "EFT1", "tradingPartnerClaimNumber": "PCN1",
                        "patientAccountNumber": "ACCT-1", "effectiveDate": "2026-12-01", "claimServiceDate": "20261120"},
        "serviceDetails": [
            {"service": {"procedureId": "90837", "submittedAmount": "200.00", "amountPaid": "120.00", "submittedUnits": "1"},
             "status": [{"statusCategoryCode": "F1", "statusCode": "107", "effectiveDate": "2026-12-01"}]},
            {"service": {"procedureId": "90785", "submittedAmount": "100.00", "amountPaid": "0"},
             "status": [{"statusCategoryCode": "F2", "statusCode": "585"}]}]}],
    "subscriber": {"memberId": "QQSYN12345", "firstName": "ZELDA", "lastName": "QUUXWORTH"},
    "payer": {"organizationName": "DEMO"},
    "x12": "ISA*...QUUXWORTH~",
}


def test_parse_single_claim_with_service_lines():
    p = cs.parse_response(FULL)
    c = p["claims"][0]
    assert c["category"] == "F1" and c["paid"] == 120.0 and c["billed"] == 300.0 and c["check_number"] == "EFT1"
    assert c["category_description"].startswith("Finalized/Payment")
    assert [ln["procedure"] for ln in c["service_lines"]] == ["90837", "90785"]
    assert c["service_lines"][1]["statuses"][0]["status_description"] == "Denied Charge or Non-covered Charge"


def test_parse_claimstatus_as_list_and_errors_scrubbed():
    scrub = cs.make_scrubber(row()["data"])
    p = cs.parse_response({"claims": [{"claimStatus": [{"statusCategoryCode": "P1", "statusCode": "20"}, {"statusCategoryCode": "P2", "statusCode": "46"}]}],
                           "errorResponse": {"errors": [{"code": "33", "field": "subscriber", "value": "QQSYN12345", "description": "bad QQSYN12345"}]}}, scrub)
    assert p["claims"][0]["category"] == "P1" and p["claims"][0]["additional_statuses"][0]["category"] == "P2"
    assert p["errors"][0]["value"] is None and "QQSYN12345" not in p["errors"][0]["description"]


def test_multiple_claims_choose_by_payer_claim_number():
    claims = cs.parse_response({"claims": [
        {"claimStatus": {"statusCategoryCode": "F2", "statusCode": "54", "tradingPartnerClaimNumber": "OLD1", "submittedAmount": "180.00"}},
        {"claimStatus": {"statusCategoryCode": "F1", "statusCode": "65", "tradingPartnerClaimNumber": "NEW2", "submittedAmount": "180.00"}}]})["claims"]
    chosen, resolved = cs.choose_claim(claims, {**row()["data"], "payer_claim_number": "NEW2"})
    assert chosen["payer_claim_number"] == "NEW2" and resolved
    chosen, resolved = cs.choose_claim(claims, row()["data"])
    assert not resolved


# ------------------------------------------------------------------ root-cause rules
def test_rule_codes_exist_in_official_lists():
    for code in cs.RULES["status_codes"]:
        assert code in cs.STATUS_CODES and not cs.STATUS_CODES[code].get("stopped"), code
    for code in cs.RULES["categories"]:
        assert code in cs.CATEGORY_CODES, code
    for code in cs.RULES["entity_hints"]:
        assert code in cs.ENTITY_CODES, code
    required = [f"A{i}" for i in range(9)] + ["D0"] + [f"E{i}" for i in range(5)] + [f"F{i}" for i in range(5)] + \
        [f"P{i}" for i in range(6)] + [f"R{i}" for i in range(17) if i != 2]
    assert not [c for c in required if c not in cs.RULES["categories"]]
    for b in {v["bucket"] for v in cs.RULES["categories"].values()}:
        assert b in cs.BUCKETS


def _analyze(payload: dict[str, Any], **over: Any) -> dict[str, Any]:
    d = row(**over)["data"]
    p = cs.parse_response(payload)
    claim, resolved = cs.choose_claim(p["claims"], d)
    return cs.analyze(d, p, claim, resolved=resolved, final_outcome=cs.outcome(p), today=TODAY)


def test_partial_payment_flagged():
    a = _analyze(FULL, billed_amount="300.00")
    assert a["bucket"] == "partial" and a["problem"] and any(f["code"] == "PARTIAL_PAYMENT" for f in a["flags"])
    assert "90785" in a["root_cause"]


def test_zero_pay_finalized_is_denial():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "F0", "statusCode": "1", "amountPaid": "0"}}]})
    assert a["bucket"] == "denied" and a["problem"] and "835" in a["recommended_action"]


def test_denied_uses_status_code_guidance():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "F2", "statusCode": "84", "amountPaid": "0"}}]})
    assert a["bucket"] == "denied" and "authorization" in a["recommended_action"].lower()


def test_paid_see_remittance_not_a_problem():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "F0", "statusCode": "1", "amountPaid": "64.00", "checkNumber": "EFT9"}}]})
    assert a["bucket"] == "paid" and not a["problem"] and any(f["code"] == "SEE_REMITTANCE" for f in a["flags"])


def test_underpaid_vs_expected():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "60.00"}}]}, expected_amount="110")
    assert a["bucket"] == "partial" and any(f["code"] == "UNDERPAID" for f in a["flags"])


def test_relationship_mismatch_self_vs_dependent():
    payload = {"claims": [{"claimStatus": {"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "64.00"}}],
               "subscriber": {"memberId": "QQSYN12345", "firstName": "PAT", "lastName": "HOLDER"},
               "dependent": {"firstName": "ZELDA", "lastName": "QUUXWORTH"}}
    a = _analyze(payload)
    assert a["problem"] and [f["code"] for f in a["flags"]] == ["RELATIONSHIP_MISMATCH"]
    assert "eligibility" in a["recommended_action"].lower()
    no_phi(a)


def test_member_id_and_dob_mismatch():
    payload = {"claims": [{"claimStatus": {"statusCategoryCode": "P1", "statusCode": "20"}}],
               "subscriber": {"memberId": "QQOTHER999", "firstName": "ZELDA", "lastName": "QUUXWORTH", "dateOfBirth": "19710102"}}
    codes = {f["code"] for f in _analyze(payload)["flags"]}
    assert {"MEMBER_ID_MISMATCH", "DOB_MISMATCH"} <= codes


def test_pending_info_requested_and_aged():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "P3", "statusCode": "294"}}]})
    assert a["bucket"] == "info_requested" and a["problem"]
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "P1", "statusCode": "20"}}]}, dos_from="2026-09-01", dos_to="2026-09-01")
    assert a["bucket"] == "pending" and any(f["code"] == "PENDING_AGED" for f in a["flags"])
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "P1", "statusCode": "20"}}]})
    assert not a["problem"]


def test_rejected_with_entity():
    a = _analyze({"claims": [{"claimStatus": {"statusCategoryCode": "A7", "statusCode": "562", "entityCode": "85"}}]})
    assert a["bucket"] == "rejected" and "billing provider" in a["root_cause"] and "NPI" in a["recommended_action"]


def test_error_outcomes():
    p = cs.parse_response({"errorResponse": {"errors": [{"code": "E1", "field": "STC"}, {"code": "484", "field": "STC"}]}})
    assert cs.outcome(p) == "transient"
    p = cs.parse_response({"errorResponse": {"errors": [{"code": "E0", "field": "STC"}, {"code": "667", "field": "STC"}]}})
    assert cs.outcome(p) == "unsupported"
    p = cs.parse_response({"claims": [{"claimStatus": {"statusCategoryCode": "D0", "statusCode": "35"}}]})
    assert cs.outcome(p) == "not_found"


def test_summary_buckets_and_dollars():
    results = [
        {"bucket": "paid", "problem": False, "billed_input": 100.0, "paid": 80.0, "payer_name": "A"},
        {"bucket": "denied", "problem": True, "billed_input": 50.0, "paid": 0.0, "payer_name": "A"},
        {"bucket": "pending", "problem": False, "billed_input": 70.0, "paid": None, "payer_name": "B"},
    ]
    s = cs.summarize(results)
    assert s["totals"] == {"count": 3, "problems": 1, "billed": 220.0, "paid": 80.0, "open": 120.0}
    assert [b["bucket"] for b in s["buckets"]] == ["paid", "denied", "pending"]


# ------------------------------------------------------------------ PHI-safe logging + batch run
async def test_run_rows_logs_no_phi(caplog):
    caplog.set_level(logging.DEBUG, logger="claim_status")
    rows = [cin.validate_row({**SYN, "member_id": m}, i + 1, today=TODAY) for i, m in enumerate(["ZZPAID001", "ZZDENIED002", "ZZNOTFOUND003"])]
    async with httpx.AsyncClient(transport=cmock.mock_transport({})) as client:
        results = await cs.run_rows(client, rows, mock=True, batch_id="cs_test", sleep=_nosleep, today=TODAY)
    assert [r["bucket"] for r in results] == ["paid", "denied", "not_found"]
    text = caplog.text
    for v in ("ZZPAID001", "Zelda", "Quuxworth", "1971", "ACCT-1"):
        assert v not in text
    assert "batch=cs_test" in text
    for r in results:
        assert r["member_masked"].endswith(r["member_masked"][-4:]) and "Zelda" not in json.dumps(r)


def test_pdf_text_parser_synthetic():
    from claim_status_pdf import parse_cms1500_text

    text = ("1a. INSURED'S I.D. NUMBER\n   QQSYN12345\n"
            "26. PATIENT'S ACCOUNT NO.\n   ACCT-1\n"
            " 11 20 26   11 20 26   11    90837   A   180 00  1   NPI 1234567893\n"
            "28. TOTAL CHARGE\n   $   180 00\n"
            "33a. NPI 1999999984\n")
    f = parse_cms1500_text(text)
    assert f["member_id"] == "QQSYN12345" and f["billing_npi"] == NPI and f["rendering_npi"] == NPI2
    assert f["dos_from"] == "2026-11-20" and f["billed_amount"] == "180.00" and f["cpt_codes"] == "90837"


# ------------------------------------------------------------------ HTTP API (mock mode)
@pytest.fixture()
def mock_app(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    from app import app

    with TestClient(app) as client:
        yield client, tmp_path / "csdata"


def _wait(client: TestClient, bid: str) -> dict[str, Any]:
    for _ in range(100):
        b = client.get(f"/claim-status/batch/{bid}").json()
        if b["status"] not in {"running", "queued"}:
            return b
        time.sleep(0.1)
    raise AssertionError("batch did not finish")


def test_api_end_to_end_mock(mock_app):
    client, data_dir = mock_app
    assert client.get("/claim-status/config").json()["mock"] is True
    assert client.get("/claim-status/template?format=xlsx").status_code == 200
    demo = client.get("/claim-status/demo.csv").text
    parsed = client.post("/claim-status/parse", files={"file": ("demo.csv", demo, "text/csv")}).json()
    assert parsed["count"] == len(cmock.demo_rows()) and parsed["error_count"] == 1
    created = client.post("/claim-status/batch", json={"name": "t", "rows": parsed["rows"]}).json()
    b = _wait(client, created["id"])
    assert b["status"] == "done" and len(b["results"]) == parsed["count"]
    by_acct = {r["patient_account_number"]: r for r in b["results"]}
    assert "RELATIONSHIP_MISMATCH" in {f["code"] for f in by_acct["DEMO-1013"]["flags"]}
    assert b["summary"]["totals"]["problems"] >= 10
    # files are owner-only
    assert stat.S_IMODE(os.stat(data_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(data_dir / f"{created['id']}.json").st_mode) == 0o600
    # API view never includes input rows / names
    assert "subscriber_first_name" not in json.dumps(b)
    # exports
    from openpyxl import load_workbook

    x = client.get(f"/claim-status/batch/{created['id']}/export?format=xlsx")
    wb = load_workbook(io.BytesIO(x.content))
    assert {"Summary", "Problems", "All claims"} <= set(wb.sheetnames)
    assert wb["All claims"].max_row == parsed["count"] + 1
    csv_text = client.get(f"/claim-status/batch/{created['id']}/export?format=csv").text
    assert "Root Cause" in csv_text.splitlines()[0]
    # history, rerun, purge
    assert client.get("/claim-status/batches").json()["batches"][0]["id"] == created["id"]
    rr = client.post(f"/claim-status/batch/{created['id']}/rerun").json()
    assert 0 < rr["rerun_count"] < parsed["count"]
    b2 = _wait(client, created["id"])
    assert b2["runs"] == 2 and any(r.get("previous_bucket") for r in b2["results"])
    assert client.delete(f"/claim-status/batch/{created['id']}").status_code == 200
    assert client.get(f"/claim-status/batch/{created['id']}").status_code == 404


def test_api_rejects_bad_batch_id(mock_app):
    client, _ = mock_app
    assert client.get("/claim-status/batch/..%2F..%2Fetc").status_code == 404


def test_live_mode_blocks_demo_members_and_requires_key(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAIM_STATUS_MOCK", raising=False)
    monkeypatch.delenv("STEDI_API_KEY", raising=False)
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "d"))
    from app import app

    with TestClient(app) as client:
        assert client.get("/claim-status/demo.csv").status_code == 404
        r = client.post("/claim-status/validate", json={"rows": [{**SYN, "member_id": "ZZPAID001"}]}).json()
        assert any("synthetic demo member" in e for e in r["rows"][0]["errors"])
        assert client.post("/claim-status/batch", json={"rows": [SYN]}).status_code == 400
