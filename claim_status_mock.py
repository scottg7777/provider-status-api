"""Mock Stedi claim status backend - synthetic data only, never touches the network.

Enabled with CLAIM_STATUS_MOCK=1 (server) or --mock (CLI), and used by the tests.
The scenario is picked from a keyword in the synthetic member ID (e.g. ZZPAID001,
ZZDENIED002). Unknown member IDs return a simple paid claim.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date, timedelta
from typing import Any

import httpx

from clients.registry import STEDI_CLAIM_STATUS_URL, STEDI_ELIGIBILITY_URL, STEDI_ERA_URL, STEDI_PAYERS_BASE, STEDI_POLL_TRANSACTIONS_URL

MOCK_PAYERS = [
    {"stedi_payer_id": "MOCKA", "name": "Demo Health Plan", "primary_payer_id": "00999", "aliases": ["00999", "DEMOHP"], "names": ["Demo Health Plan"],
     "transaction_support": {"claimStatus": "SUPPORTED", "eligibilityCheck": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKB", "name": "Sample Mutual Insurance", "primary_payer_id": "SMI01", "aliases": ["SMI01"], "names": ["Sample Mutual"],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKC", "name": "Example Medicaid MCO", "primary_payer_id": "EXMCD", "aliases": ["EXMCD"], "names": ["Example Medicaid"],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKD", "name": "Paper Only Benefits", "primary_payer_id": "PAPR1", "aliases": ["PAPR1"], "names": ["Paper Only"],
     "transaction_support": {"claimStatus": "NOT_SUPPORTED"}},
    # Public payer-directory names/IDs (no patient data): the state-suffixed BCBS ambiguity case.
    {"stedi_payer_id": "MOCKBCMI", "name": "Blue Cross Blue Shield of Michigan", "primary_payer_id": "00710", "aliases": ["00710", "BCBSMI"], "names": ["BCBS Michigan"],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKBCCMI", "name": "Blue Cross Complete of Michigan", "primary_payer_id": "32002", "aliases": ["32002"], "names": [],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKCCMI", "name": "CareCentrix Blue Cross Blue Shield Michigan", "primary_payer_id": "11349", "aliases": ["11349"], "names": [],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKANMO", "name": "Anthem Blue Cross Blue Shield Missouri", "primary_payer_id": "241", "aliases": ["241"], "names": [],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
    {"stedi_payer_id": "MOCKBCTX", "name": "Blue Cross Blue Shield of Texas", "primary_payer_id": "84980", "aliases": ["84980", "BCBSTX"], "names": [],
     "transaction_support": {"claimStatus": "SUPPORTED"}},
]


def mock_payer_search(query: str) -> list[dict[str, Any]]:
    q = "".join(ch for ch in (query or "").lower() if ch.isalnum())
    out = []
    from claim_status_enrich import parse_payer_name

    qtoks = set(parse_payer_name(query)[0])
    for p in MOCK_PAYERS:
        hay = [p["name"], p["primary_payer_id"], p["stedi_payer_id"], *p["aliases"], *p["names"]]
        if any(q and q in "".join(ch for ch in h.lower() if ch.isalnum()) for h in hay):
            out.append(p)
        elif len(qtoks) >= 3 and len(qtoks & set(parse_payer_name(p["name"])[0])) >= 0.5 * len(qtoks) + 0.5:
            out.append(p)  # like the real directory, a fuzzy name search can return several plans
    return out


def _stat(cat: str, code: str, cat_v: str, code_v: str, eff: str, entity: str | None = None) -> dict[str, Any]:
    s = {"statusCategoryCode": cat, "statusCategoryCodeValue": cat_v, "statusCode": code, "statusCodeValue": code_v, "effectiveDate": eff}
    if entity:
        s["entityCode"] = entity
    return s


def _line(proc: str, billed: str, paid: str, cat: str, code: str, eff: str) -> dict[str, Any]:
    return {"service": {"procedureId": proc, "serviceIdQualifierCode": "HC", "submittedAmount": billed, "amountPaid": paid, "submittedUnits": "1"},
            "status": [_stat(cat, code, "", "", eff)]}


def _claim(cs: dict[str, Any], lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = {"claimStatus": cs}
    if lines:
        out["serviceDetails"] = lines
    return out


SCENARIOS = ["PAID", "SEEREMIT", "PARTIAL", "UNDERPAID", "DENIED", "ZEROPAY", "PENDING", "AGED", "INFO", "NOTFOUND",
             "RETRY", "TINONLY", "MULTI", "RELMISMATCH", "REJECT", "ERROR", "UNSUPPORTED", "RATELIMIT"]


def scenario_for(member_id: str) -> str:
    m = (member_id or "").upper()
    for s in sorted(SCENARIOS, key=len, reverse=True):
        if s in m:
            return s
    return "PAID"


def build_response(body: dict[str, Any], state: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    sub = body.get("subscriber") or {}
    dep = body.get("dependent")
    enc = body.get("encounter") or {}
    provider = (body.get("providers") or [{}])[0]
    sc = scenario_for(sub.get("memberId", ""))
    begin = enc.get("beginningDateOfService", "20260101")
    eff = (date.today() - timedelta(days=5)).isoformat()
    paid_date = (date.today() - timedelta(days=7)).isoformat()
    member = sub.get("memberId", "")
    key = member + begin
    state.setdefault("calls", {}).setdefault(key, 0)
    state["calls"][key] += 1
    head = {"id": "csc_mock-" + str(len(state["calls"])), "meta": {"applicationMode": "mock"},
            "payer": {"organizationName": "DEMO HEALTH PLAN", "payerIdentification": body.get("tradingPartnerServiceId")},
            "tradingPartnerServiceId": body.get("tradingPartnerServiceId"),
            "subscriber": {"memberId": member, "firstName": (sub.get("firstName") or "").upper(), "lastName": (sub.get("lastName") or "").upper()}}
    if dep:
        head["dependent"] = {"firstName": (dep.get("firstName") or "").upper(), "lastName": (dep.get("lastName") or "").upper()}
    amt = enc.get("submittedAmount") or "250.00"
    pcn = "MOCK" + member[-6:].upper() + "01"

    def found(cs: dict[str, Any], lines=None, extra: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        base_cs = {"submittedAmount": amt, "tradingPartnerClaimNumber": pcn, "claimServiceDate": begin, "effectiveDate": eff,
                   "trackingNumber": "MOCKTRK1"}
        return 200, {**head, **(extra or {}), "claims": [_claim({**base_cs, **cs}, lines)]}

    not_found = (200, {**head, "claims": [_claim({"statusCategoryCode": "D0", "statusCode": "35", "entityCode": "IN", "amountPaid": "0",
                                                   "submittedAmount": "0", "effectiveDate": eff})]})
    if sc == "RATELIMIT" and state["calls"][key] == 1:
        return 429, {"message": "Too many requests"}
    if sc == "PAID" or sc == "RATELIMIT":
        return found({"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "182.40", "paidDate": paid_date, "checkIssueDate": paid_date,
                      "checkNumber": "EFT-MOCK-1001"}, [_line("90837", amt, "182.40", "F1", "107", eff)])
    if sc == "SEEREMIT":
        return found({"statusCategoryCode": "F0", "statusCode": "1", "amountPaid": "96.12", "paidDate": paid_date, "checkIssueDate": paid_date,
                      "checkNumber": "EFT-MOCK-1002"}, [_line("90834", amt, "96.12", "F1", "107", eff)])
    if sc == "PARTIAL":
        return found({"statusCategoryCode": "F1", "statusCode": "65", "submittedAmount": "300.00", "amountPaid": "120.00", "paidDate": paid_date,
                      "checkNumber": "EFT-MOCK-1003", "checkIssueDate": paid_date},
                     [_line("90837", "200.00", "120.00", "F1", "107", eff), _line("90785", "100.00", "0", "F2", "585", eff)])
    if sc == "UNDERPAID":
        return found({"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "61.50", "paidDate": paid_date, "checkNumber": "EFT-MOCK-1004",
                      "checkIssueDate": paid_date}, [_line("90834", amt, "61.50", "F1", "107", eff)])
    if sc == "DENIED":
        return found({"statusCategoryCode": "F2", "statusCode": "84", "amountPaid": "0", "paidDate": paid_date},
                     [_line("90837", amt, "0", "F2", "84", eff)])
    if sc == "ZEROPAY":
        return found({"statusCategoryCode": "F0", "statusCode": "1", "amountPaid": "0", "paidDate": paid_date, "checkIssueDate": paid_date,
                      "checkNumber": "0"})
    if sc == "PENDING":
        return found({"statusCategoryCode": "P1", "statusCode": "20", "amountPaid": "0"})
    if sc == "AGED":
        return found({"statusCategoryCode": "P2", "statusCode": "46", "amountPaid": "0"})
    if sc == "INFO":
        return found({"statusCategoryCode": "R4", "statusCode": "294", "amountPaid": "0"})
    if sc == "NOTFOUND":
        return not_found
    if sc == "RETRY":
        if not enc.get("submittedAmount"):
            return not_found
        return found({"statusCategoryCode": "F1", "statusCode": "65", "amountPaid": "140.00", "paidDate": paid_date, "checkNumber": "EFT-MOCK-1005",
                      "checkIssueDate": paid_date})
    if sc == "TINONLY":
        if "taxId" not in provider:
            return 200, {**head, "errorResponse": {"errors": [
                {"code": "D0", "field": "STC", "description": "Provider information requires correction", "followupAction": "Please Correct and Resubmit", "location": "Loop 2200C"},
                {"code": "562", "field": "STC", "description": "Provider information requires correction", "followupAction": "Please Correct and Resubmit", "location": "Loop 2200C"},
                {"code": "85", "field": "STC", "description": "Provider information requires correction", "followupAction": "Please Correct and Resubmit", "location": "Loop 2200C"}]}}
        return found({"statusCategoryCode": "P1", "statusCode": "20", "amountPaid": "0"})
    if sc == "MULTI":
        a = _claim({"statusCategoryCode": "F1", "statusCode": "65", "submittedAmount": amt, "amountPaid": "150.00", "tradingPartnerClaimNumber": pcn,
                    "claimServiceDate": begin, "effectiveDate": eff, "paidDate": paid_date, "checkNumber": "EFT-MOCK-1006"})
        b = _claim({"statusCategoryCode": "F2", "statusCode": "54", "submittedAmount": amt, "amountPaid": "0", "tradingPartnerClaimNumber": pcn[:-2] + "02",
                    "claimServiceDate": begin, "effectiveDate": eff})
        return 200, {**head, "claims": [a, b]}
    if sc == "RELMISMATCH":
        extra = {"subscriber": {"memberId": member, "firstName": "PAT", "lastName": "HOLDER"},
                 "dependent": {"firstName": (sub.get("firstName") or "").upper(), "lastName": (sub.get("lastName") or "").upper()}}
        return found({"statusCategoryCode": "F0", "statusCode": "1", "amountPaid": "64.00", "paidDate": paid_date, "checkIssueDate": paid_date,
                      "checkNumber": "EFT-MOCK-1007"}, [_line("90834", amt, "64.00", "F1", "107", eff)], extra)
    if sc == "REJECT":
        return found({"statusCategoryCode": "A7", "statusCode": "562", "entityCode": "82", "amountPaid": "0"})
    if sc == "ERROR":
        return 200, {**head, "errorResponse": {"errors": [
            {"code": "E1", "field": "STC", "description": "Payer system unavailable", "followupAction": "Resubmission Allowed"},
            {"code": "484", "field": "STC", "description": "Payer system unavailable", "followupAction": "Resubmission Allowed"}]}}
    if sc == "UNSUPPORTED":
        return 200, {**head, "errorResponse": {"errors": [
            {"code": "E0", "field": "STC", "description": "Not supported", "followupAction": "Do Not Resubmit"},
            {"code": "667", "field": "STC", "description": "Not supported", "followupAction": "Do Not Resubmit"}]}}
    return not_found


# ---------------------------------------------------------------- synthetic 835 ERAs and 271 eligibility
def _cas(group: str, items: list[tuple[str, float]]) -> dict[str, Any]:
    out: dict[str, Any] = {"claimAdjustmentGroupCode": group}
    for i, (code, amt) in enumerate(items, start=1):
        out["adjustmentReasonCode" + str(i)] = code
        out["adjustmentAmount" + str(i)] = f"{amt:.2f}"
    return out


def make_era(txid: str, scenario: str, trace: str, pcn: str, acct: str, billed: float, paid: float, pay_date: str) -> dict[str, Any]:
    """A synthetic 835 (Stedi JSON shape) whose numbers reconcile with the mock 277 claim."""
    diff = round(billed - paid, 2)
    claim_adj: list[dict[str, Any]]
    lines: list[dict[str, Any]] = []
    pr = 0.0
    status = "1"
    if scenario == "SEEREMIT":
        pr = round(diff * 0.25, 2)
        pr1 = round(pr * 0.6, 2)
        claim_adj = [_cas("CO", [("45", round(diff - pr, 2))]), _cas("PR", [("1", pr1), ("2", round(pr - pr1, 2))])]
    elif scenario == "RELMISMATCH":
        pr = round(diff * 0.25, 2)
        claim_adj = [_cas("CO", [("45", round(diff - pr, 2))]), _cas("PR", [("3", pr)])]
    elif scenario == "PARTIAL":
        claim_adj = [_cas("CO", [("45", 80.0), ("97", 100.0)])]
        lines = [{"servicePaymentInformation": {"adjudicatedProcedureCode": "90837", "lineItemChargeAmount": "200.00", "lineItemProviderPaymentAmount": "120.00"},
                  "serviceAdjustments": [_cas("CO", [("45", 80.0)])]},
                 {"servicePaymentInformation": {"adjudicatedProcedureCode": "90785", "lineItemChargeAmount": "100.00", "lineItemProviderPaymentAmount": "0.00"},
                  "serviceAdjustments": [_cas("CO", [("97", 100.0)])],
                  "healthCareCheckRemarkCodes": [{"remarkCode": "M15"}]}]
    elif scenario == "DENIED":
        status = "4"
        claim_adj = [_cas("CO", [("50", billed)])]
    elif scenario == "ZEROPAY":
        pr = billed
        claim_adj = [_cas("PR", [("1", billed)])]
    else:  # PAID / UNDERPAID / anything else: a plain contractual write-off
        claim_adj = [_cas("CO", [("45", diff)])]
    return {"meta": {"applicationMode": "test", "transactionId": txid},
            "transactions": [{"financialInformation": {"checkIssueOrEFTEffectiveDate": pay_date, "totalActualProviderPaymentAmount": f"{paid:.2f}"},
                              "paymentAndRemitReassociationDetails": {"checkOrEFTTraceNumber": trace},
                              "detailInfo": [{"paymentInfo": [{"claimPaymentInfo": {
                                  "patientControlNumber": acct, "payerClaimControlNumber": pcn, "claimStatusCode": status,
                                  "totalClaimChargeAmount": f"{billed:.2f}", "claimPaymentAmount": f"{paid:.2f}",
                                  "patientResponsibilityAmount": f"{pr:.2f}"}, "claimAdjustments": claim_adj, "serviceLines": lines}]}]}]}


def register_era(state: dict[str, Any], scenario: str, body: dict[str, Any], payload: dict[str, Any]) -> None:
    claims = payload.get("claims") or []
    if not claims:
        return
    cs = claims[0].get("claimStatus") or {}
    if scenario not in {"PAID", "SEEREMIT", "PARTIAL", "UNDERPAID", "DENIED", "ZEROPAY", "RELMISMATCH"}:
        return
    trace = cs.get("checkNumber") or "EFT-MOCK-" + scenario
    if trace == "0":
        trace = "EFT-MOCK-ZERO"
    txid = "00000000-0000-4000-8000-" + format(len(state.setdefault("eras", {})) + 1, "012d")
    pcn = cs.get("tradingPartnerClaimNumber") or ""
    if any(e["pcn"] == pcn for e in state["eras"].values()):
        return
    state["eras"][txid] = {"pcn": pcn, "json": make_era(txid, scenario, trace, pcn, "MOCKACCT", float(cs.get("submittedAmount") or 0),
                                                         float(cs.get("amountPaid") or 0), (cs.get("paidDate") or date.today().isoformat())[:10].replace("-", ""))}


def build_eligibility(body: dict[str, Any]) -> dict[str, Any]:
    sub = body.get("subscriber") or {}
    deps = body.get("dependents") or []
    sc = scenario_for(sub.get("memberId", ""))
    out: dict[str, Any] = {"meta": {"applicationMode": "mock"}, "payer": {"name": "DEMO HEALTH PLAN"},
                           "subscriber": {"memberId": sub.get("memberId"), "firstName": (sub.get("firstName") or "").upper(),
                                          "lastName": (sub.get("lastName") or "").upper(), "dateOfBirth": "19800101", "groupNumber": "MOCKGRP1"},
                           "planStatus": [{"statusCode": "1", "status": "Active Coverage", "serviceTypeCodes": ["30"]}],
                           "benefitsInformation": [{"code": "1", "name": "Active Coverage", "serviceTypeCodes": ["30"]}]}
    if sc == "NOTFOUND" or (sc == "RELMISMATCH" and not deps):
        out["planStatus"], out["benefitsInformation"] = [], []
        out["subscriber"]["aaaErrors"] = [{"code": "75", "description": "Subscriber/Insured Not Found", "followupAction": "Please Correct and Resubmit"}]
    elif sc == "RELMISMATCH":
        d = deps[0]
        out["dependents"] = [{"firstName": (d.get("firstName") or "").upper(), "lastName": (d.get("lastName") or "").upper(), "dateOfBirth": "20120615",
                              "relationToSubscriber": "Child", "relationToSubscriberCode": "19"}]
    return out


def poll_page(state: dict[str, Any]) -> dict[str, Any]:
    items = [{"transactionId": txid, "processedAt": "2099-01-01T00:00:00Z", "mode": "test",
              "x12": {"metadata": {"transaction": {"transactionSetIdentifier": "835"}}}} for txid in (state.get("eras") or {})]
    items.append({"transactionId": "00000000-0000-4000-8000-ffffffffffff", "mode": "test", "x12": {"metadata": {"transaction": {"transactionSetIdentifier": "277"}}}})
    return {"items": items, "nextPageToken": "mock-token"}


def mock_transport(state: dict[str, Any] | None = None) -> httpx.MockTransport:
    state = state if state is not None else {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == STEDI_CLAIM_STATUS_URL and request.method == "POST":
            body = json.loads(request.content or b"{}")
            state.setdefault("bodies", []).append(body)
            status, payload = build_response(body, state)
            if status == 200:
                register_era(state, scenario_for((body.get("subscriber") or {}).get("memberId", "")), body, payload)
            return httpx.Response(status, json=payload)
        if url == STEDI_ELIGIBILITY_URL and request.method == "POST":
            body = json.loads(request.content or b"{}")
            state.setdefault("eligibility_calls", []).append({"providers": body.get("provider"), "dependents": bool(body.get("dependents"))})
            return httpx.Response(200, json=build_eligibility(body))
        if url.startswith(STEDI_POLL_TRANSACTIONS_URL) and request.method == "GET":
            state["polls"] = state.get("polls", 0) + 1
            return httpx.Response(200, json=poll_page(state))
        if request.method == "GET" and url.startswith(STEDI_ERA_URL.split("{")[0]) and url.endswith("/835"):
            txid = url.split("/")[-2]
            era = (state.get("eras") or {}).get(txid)
            return httpx.Response(200, json=era["json"]) if era else httpx.Response(404, json={"message": "not found"})
        if url.startswith(f"{STEDI_PAYERS_BASE}/payers/search"):
            q = request.url.params.get("query", "")
            return httpx.Response(200, json={"items": [{"payer": {"stediId": p["stedi_payer_id"], "displayName": p["name"],
                                                                  "primaryPayerId": p["primary_payer_id"], "aliases": p["aliases"],
                                                                  "names": p["names"], "transactionSupport": p["transaction_support"]}}
                                                       for p in mock_payer_search(q)]})
        return httpx.Response(404, json={"message": "mock: unexpected URL"})

    return httpx.MockTransport(handler)


_FIRST = ["Avery", "Blake", "Casey", "Drew", "Emery", "Finley", "Gray", "Harper", "Indy", "Jules", "Kai", "Lane", "Morgan", "Noel", "Oakley", "Parker", "Quinn", "Reese"]
_LAST = ["Testcase", "Sampleton", "Mockford", "Fakely", "Demoson", "Fixture", "Synthwell", "Placeholt"]


def demo_rows() -> list[dict[str, str]]:
    """A synthetic batch that exercises every scenario (made-up names, IDs and NPIs)."""
    today = date.today()
    payers = ["Demo Health Plan", "Sample Mutual Insurance", "Example Medicaid MCO"]
    rows = []
    for i, sc in enumerate(SCENARIOS):
        dos = today - timedelta(days=(90 if sc == "AGED" else 20 + i))
        rel_dep = sc in {"PARTIAL", "INFO"}
        first, last = _FIRST[i % len(_FIRST)], _LAST[i % len(_LAST)]
        row = {
            "payer_name": payers[i % 3],
            "payer_id": "",
            "billing_npi": "1999999984",
            "billing_tin": "009999999",
            "rendering_npi": "",
            "member_id": f"ZZ{sc}{i:03d}",
            "subscriber_first_name": "Pat" if rel_dep else first,
            "subscriber_last_name": last,
            "subscriber_dob": "1980-01-01",
            "subscriber_gender": "F" if i % 2 else "M",
            "patient_is_subscriber": "N" if rel_dep else "Y",
            "patient_first_name": first if rel_dep else "",
            "patient_last_name": last if rel_dep else "",
            "patient_dob": "2012-06-15" if rel_dep else "",
            "patient_gender": "M" if rel_dep else "",
            "dos_from": dos.isoformat(),
            "dos_to": dos.isoformat(),
            "billed_amount": "300.00" if sc == "PARTIAL" else "250.00",
            "expected_amount": "110.00" if sc == "UNDERPAID" else "",
            "patient_account_number": f"DEMO-{1000 + i}",
            "payer_claim_number": "",
            "cpt_codes": "90837",
        }
        rows.append(row)
    rows.append({**rows[0], "member_id": "ZZPAID999", "payer_name": "Paper Only Benefits", "patient_account_number": "DEMO-1090"})
    rows.append({**rows[0], "member_id": "", "billing_npi": "1234567890", "patient_account_number": "DEMO-1091"})
    return rows


def demo_csv() -> str:
    from claim_status_input import COLUMNS

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[1] for c in COLUMNS])
    for r in demo_rows():
        w.writerow([r.get(c[0], "") for c in COLUMNS])
    return buf.getvalue()
