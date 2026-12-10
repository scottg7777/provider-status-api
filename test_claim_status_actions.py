"""Claim Status action engine: auto-performed actions, manual steps, priority. Synthetic data + mocked Stedi only."""

from __future__ import annotations

import io
import json
import time
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import claim_status as cs
import claim_status_actions as act
import claim_status_input as cin
import claim_status_mock as cmock
from clients.registry import STEDI_ELIGIBILITY_URL, STEDI_ERA_URL, STEDI_POLL_TRANSACTIONS_URL
from test_claim_status import NPI, SYN, TODAY, _nosleep, row


async def _run(rows: list[dict[str, Any]], transport: httpx.MockTransport | None = None, state: dict | None = None, **kw: Any) -> list[dict[str, Any]]:
    state = state if state is not None else {}
    async with httpx.AsyncClient(transport=transport or cmock.mock_transport(state)) as client:
        return await cs.run_rows(client, rows, mock=True, concurrency=1, sleep=_nosleep, today=kw.pop("today", date.today()), **kw)


def _r(member: str, **over: Any) -> dict[str, Any]:
    today = date.today()
    dos = (today - timedelta(days=20)).isoformat()
    return cin.validate_row({**SYN, "member_id": member, "dos_from": dos, "dos_to": dos, "billed_amount": "225.00", **over}, 1, today=today)


# ------------------------------------------------------------------ Scott's example: BCBS MI 00710, finalized F0/1, subscriber/relationship mismatch
SCOTT_BILLED, SCOTT_PAID = 225.00, 87.21


def scott_transport(state: dict[str, Any], *, era: bool = True, elig_status: int = 200, poll_status: int = 200) -> httpx.MockTransport:
    today = date.today()
    paid_date = (today - timedelta(days=6)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(cmock.STEDI_CLAIM_STATUS_URL):
            body = json.loads(request.content)
            member = body["subscriber"]["memberId"]
            state.setdefault("claim_calls", 0)
            state["claim_calls"] += 1
            cs_ = {"statusCategoryCode": "F0", "statusCode": "1", "submittedAmount": "225.00", "amountPaid": "87.21", "paidDate": paid_date,
                   "checkIssueDate": paid_date, "checkNumber": "EFT-SCOTT-1", "tradingPartnerClaimNumber": "PCN-NEW-1",
                   "claimServiceDate": body["encounter"]["beginningDateOfService"], "effectiveDate": paid_date}
            return httpx.Response(200, json={"id": "csc_x", "payer": {"organizationName": "BCBS MI"}, "tradingPartnerServiceId": "00710",
                                              "subscriber": {"memberId": member, "firstName": "PAT", "lastName": "HOLDER"},
                                              "dependent": {"firstName": "ZELDA", "lastName": "QUUXWORTH"}, "claims": [{"claimStatus": cs_}]})
        if url == STEDI_ELIGIBILITY_URL:
            state.setdefault("elig", []).append(json.loads(request.content))
            if elig_status != 200:
                return httpx.Response(elig_status, json={"message": "nope"})
            return httpx.Response(200, json=cmock.build_eligibility(json.loads(request.content)))
        if url.startswith(STEDI_POLL_TRANSACTIONS_URL):
            state["polls"] = state.get("polls", 0) + 1
            if poll_status != 200:
                return httpx.Response(poll_status, json={"message": "nope"})
            if not era:
                return httpx.Response(200, json={"items": [], "nextPageToken": "t"})
            return httpx.Response(200, json={"items": [{"transactionId": "00000000-0000-4000-8000-000000000001", "x12": {"metadata": {"transaction": {"transactionSetIdentifier": "835"}}}}],
                                              "nextPageToken": "t"})
        if url.endswith("/835"):
            return httpx.Response(200, json=cmock.make_era("00000000-0000-4000-8000-000000000001", "RELMISMATCH", "EFT-SCOTT-1", "PCN-NEW-1", "ACCT-1",
                                                           SCOTT_BILLED, SCOTT_PAID, paid_date.replace("-", "")))
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler)


def scott_row(**over: Any) -> dict[str, Any]:
    return _r("ZZRELMISMATCH100", payer_id="00710", payer_name="Blue Cross Blue Shield of Michigan", payer_claim_number="PCN-OLD-9", **over)


async def test_scott_example_runs_eligibility_and_era_and_gives_specific_steps():
    state: dict[str, Any] = {}
    res = (await _run([scott_row()], scott_transport(state)))[0]
    codes = {f["code"] for f in res["flags"]}
    assert {"RELATIONSHIP_MISMATCH", "SEE_REMITTANCE", "PAYER_CLAIM_MISMATCH"} <= codes
    autos = {a["key"]: a for a in res["auto_actions"]}
    assert autos["eligibility"]["status"] == "done" and autos["era"]["status"] == "done"
    # The 271 was sent with the payer's subscriber and the patient as the dependent (claim's own data only).
    assert state["elig"][0]["subscriber"]["lastName"] == "HOLDER" and state["elig"][0]["dependents"][0]["lastName"] == "Quuxworth"
    boxes = {c["box"]: c for c in res["corrections"]}
    assert boxes["Box 6"]["payer"] == "Child (19)" and boxes["Box 4"]["payer"] == "PAT HOLDER"
    steps = " ".join(res["steps"])
    assert "replacement claim" in steps and "box 22" in steps and "CLM05-3 = 7" in steps and "PCN-NEW-1" in steps
    assert "web-DENIS" in steps and "Submit by" in steps
    assert res["next_action"]["kind"] == "corrected_claim" and "relationship" in res["next_action"]["headline"].lower()
    # ERA: billed vs paid is explained and reconciles.
    assert res["era"]["paid"] == SCOTT_PAID and res["era"]["charged"] == SCOTT_BILLED and res["era"]["verdict"] == "balanced"
    assert any("reconciles" in line for line in res["era"]["explanation"])
    # Priority: P2 (data fix on a paid claim), exposure = the payment already made.
    assert res["priority"]["tier"] == 2 and res["priority"]["at_risk"] == SCOTT_PAID
    assert res["priority"]["due_by"] and res["priority"]["days_left"] > 0


async def test_scott_example_masks_phi_outside_corrections():
    res = (await _run([scott_row()], scott_transport({})))[0]
    rest = json.dumps({k: v for k, v in res.items() if k != "corrections"}, ensure_ascii=False)
    for v in ("HOLDER", "PAT HOLDER", "ZELDA", "QUUXWORTH", "Quuxworth", "ZZRELMISMATCH100", "1971-01-01"):
        assert v not in rest, v
    assert "\u2022\u2022\u2022\u2022H100" in rest  # masked member ID only


async def test_eligibility_failure_falls_back_to_manual_steps_with_reason():
    state: dict[str, Any] = {}
    res = (await _run([scott_row()], scott_transport(state, elig_status=401)))[0]
    elig = next(a for a in res["auto_actions"] if a["key"] == "eligibility")
    assert elig["status"] == "failed" and "needs attention" in elig["summary"]
    assert any("Run an eligibility check" in s and "didn't work" in s for s in res["steps"])
    assert res["corrections"]  # still derived from the payer's 277 response
    assert res["corrections"][0]["source"].startswith("the payer's claim-status")
    assert cs.is_unresolved(res)


async def test_era_not_found_says_so_and_gives_portal_steps():
    res = (await _run([scott_row()], scott_transport({}, era=False)))[0]
    era = next(a for a in res["auto_actions"] if a["key"] == "era")
    assert era["status"] == "none" and "ERA delivery may not be enrolled" in era["summary"]
    assert any("Get the 835/ERA" in s and "EFT-SCOTT-1" in s for s in res["steps"])
    assert "era" not in res


async def test_era_listing_error_is_reported_not_raised():
    res = (await _run([scott_row()], scott_transport({}, poll_status=403)))[0]
    era = next(a for a in res["auto_actions"] if a["key"] in {"era"})
    assert era["status"] == "failed"
    assert res["bucket"] in {"paid", "finalized"} and res["steps"]


async def test_actions_can_be_switched_off():
    state: dict[str, Any] = {}
    res = (await _run([scott_row()], scott_transport(state), auto_actions=False))[0]
    assert res["auto_actions"] == [] and "elig" not in state and "polls" not in state
    assert res["steps"] and res["priority"]  # plan + priority still computed
    ctx = act.ActionContext(mock=True, eligibility=False, era=False)
    async with httpx.AsyncClient(transport=scott_transport(state)) as client:
        res2 = await cs.check_claim(client, scott_row(), cs.PayerResolver(client, mock=True), mock=True, today=date.today(), sleep=_nosleep, actions=ctx)
    assert [a["status"] for a in res2["auto_actions"]] == ["skipped", "skipped"]
    assert "elig" not in state


# ------------------------------------------------------------------ the demo batch: ordering and kinds
async def test_demo_batch_is_prioritized_and_actioned():
    rows = cin.validate_rows([dict(r) for r in cmock.demo_rows()])
    state: dict[str, Any] = {}
    res = await _run(rows, state=state)
    ordered = act.rank_results(res)
    tiers = [r["priority"]["tier"] for r in ordered]
    assert tiers == sorted(tiers) and [r["priority"]["rank"] for r in ordered] == list(range(1, len(ordered) + 1))
    by_bucket = {r["bucket"]: r for r in ordered}
    assert by_bucket["denied"]["priority"]["tier"] <= 2 or any(r["next_action"]["kind"] == "bill_patient" for r in ordered)
    assert by_bucket["rejected"]["priority"]["tier"] == 1 and by_bucket["rejected"]["next_action"]["kind"] == "rejected_resubmit"
    assert ordered[-1]["next_action"]["kind"] == "none" and ordered[-1]["priority"]["tier"] == 5
    # within a tier: soonest deadline first
    for a, b in zip(ordered, ordered[1:]):
        if a["priority"]["tier"] == b["priority"]["tier"] and a["priority"]["days_left"] is not None and b["priority"]["days_left"] is not None:
            assert a["priority"]["days_left"] <= b["priority"]["days_left"]
    # ERA-aware: a $0 finalized claim that is all patient responsibility is billed to the patient, not appealed
    zero = next(r for r in res if "ZERO_PAY" in {f["code"] for f in r["flags"]})
    assert zero["next_action"]["kind"] == "bill_patient" and zero["era"]["verdict"] == "patient_balance"
    # partial: unpaid line named with its CARC and what to do
    part = next(r for r in res if "PARTIAL_PAYMENT" in {f["code"] for f in r["flags"]})
    assert part["next_action"]["kind"] == "work_denied_lines" and any("CO-97" in s for s in part["steps"])
    under = next(r for r in res if "UNDERPAID" in {f["code"] for f in r["flags"]})
    assert under["next_action"]["kind"] == "dispute_underpayment" and under["priority"]["at_risk"] == pytest.approx(110.0 - 61.5)
    denied = next(r for r in res if r["bucket"] == "denied" and "ZERO_PAY" not in {f["code"] for f in r["flags"]})
    assert denied["next_action"]["kind"] == "appeal" and any("CO-50" in s for s in denied["steps"])
    # eligibility is only run for claims with an identity/relationship problem or not found - never for clean claims
    assert len(state["eligibility_calls"]) == 2  # the relationship-mismatch row (payer's subscriber + dependent) and the not-found row
    paid = next(r for r in res if r["bucket"] == "paid" and not r["flags"])
    assert paid["auto_actions"] == [] and paid["next_action"]["kind"] == "none"


async def test_every_non_trivial_result_has_numbered_steps_and_who_where():
    rows = cin.validate_rows([dict(r) for r in cmock.demo_rows()])
    for r in await _run(rows):
        assert r["next_action"]["headline"] and r["next_action"]["who"] is not None and r["steps"], r["bucket"]
        assert r["priority"]["label"].startswith("P")


async def test_auth_failure_rows_still_get_a_plan():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "bad key"})

    res = (await _run([_r("ZZPAID001")], httpx.MockTransport(handler)))[0]
    assert res["bucket"] == "error" and res["next_action"]["kind"] == "retry"
    assert any("needs attention; contact an admin" in s for s in res["steps"]) and not any("STEDI_API_KEY" in s for s in res["steps"]) and res["priority"]["tier"] == 2


# ------------------------------------------------------------------ pure functions
def test_deadline_proximity_makes_a_denial_overdue_and_critical():
    today = date(2026, 12, 9)
    res = {"bucket": "denied", "bucket_label": "Denied", "billed_input": 200.0, "paid": 0.0, "paid_date": (today - timedelta(days=190)).isoformat(), "flags": []}
    p = act.compute_priority("appeal", res, {"dos_from": "2026-05-01", "dos_to": "2026-05-01"}, None, today)
    assert p["tier"] == 1 and p["overdue"] and p["days_left"] < 0 and p["at_risk"] == 200.0
    soon = act.compute_priority("dispute_underpayment", {"bucket": "partial", "billed_input": 200.0, "paid": 50.0, "expected_amount": 120.0, "paid_date": (today - timedelta(days=160)).isoformat(), "flags": []},
                                {"dos_from": "2026-06-01", "dos_to": "2026-06-01"}, None, today)
    assert soon["tier"] == 1 and 0 <= soon["days_left"] <= 30 and soon["at_risk"] == 70.0  # near the appeal deadline outranks the usual P3
    later = act.compute_priority("dispute_underpayment", {"bucket": "partial", "billed_input": 200.0, "paid": 50.0, "expected_amount": 120.0, "paid_date": today.isoformat(), "flags": []},
                                 {"dos_from": "2026-12-01", "dos_to": "2026-12-01"}, None, today)
    assert later["tier"] == 3


def test_deadline_windows_are_configurable(monkeypatch):
    monkeypatch.setenv("CLAIM_STATUS_TIMELY_FILING_DAYS", "90")
    d = act.compute_deadline("rejected_resubmit", {"bucket": "rejected"}, {"dos_from": "2026-11-01", "dos_to": "2026-11-01"}, None, date(2026, 12, 9))
    assert d["due_by"] == "2027-01-30" and d["days_left"] == 52


def test_era_summary_reconciles_and_classifies_codes():
    era = cmock.make_era("t", "SEEREMIT", "EFT1", "P1", "A1", 250.0, 96.12, "20261201")
    entry = act.index_era(era, "t")[0]
    s = act.summarize_era(entry, 250.0, None)
    assert s["paid"] == 96.12 and s["verdict"] == "balanced" and abs(s["unexplained"]) < 0.01
    assert s["patient_responsibility"] == pytest.approx(38.47, abs=0.01) and s["contractual"] > 0
    assert {c["code"] for c in s["codes"]} == {"45", "1", "2"}
    den = act.summarize_era(act.index_era(cmock.make_era("t", "DENIED", "EFT2", "P2", "A2", 250.0, 0.0, "20261201"), "t")[0], 250.0, None)
    assert den["verdict"] == "denied" and den["codes"][0]["kind"] == "appeal"


def test_build_eligibility_body_uses_only_the_claims_own_fields():
    d = cin.validate_row({**SYN, "patient_is_subscriber": "N", "patient_first_name": "Kid", "patient_last_name": "Quuxworth", "patient_dob": "2012-06-15"}, 1, today=TODAY)["data"]
    b = act.build_eligibility_body(d, "00710", {"npi": NPI}, variant="claim")
    assert b["subscriber"]["memberId"] == "QQSYN12345" and b["dependents"] == [{"firstName": "Kid", "lastName": "Quuxworth", "dateOfBirth": "20120615"}]
    assert set(b) == {"tradingPartnerServiceId", "provider", "subscriber", "encounter", "dependents"}
    assert b["encounter"]["dateOfService"] == "20261120"


# ------------------------------------------------------------------ API: sorted results, action list, exports
@pytest.fixture()
def mock_app(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    from app import app

    with TestClient(app) as client:
        yield client


def _wait(client: TestClient, bid: str) -> dict[str, Any]:
    for _ in range(150):
        b = client.get(f"/claim-status/batch/{bid}").json()
        if b["status"] not in {"running", "queued"}:
            return b
        time.sleep(0.1)
    raise AssertionError("batch did not finish")


def _demo_batch(client: TestClient) -> dict[str, Any]:
    parsed = client.post("/claim-status/parse", files={"file": ("demo.csv", client.get("/claim-status/demo.csv").content, "text/csv")}).json()
    r = client.post("/claim-status/batch", json={"name": "t", "rows": parsed["rows"]})
    assert r.status_code == 200, r.text
    return _wait(client, r.json()["id"])


def test_api_results_sorted_with_action_list_and_problems_filter_data(mock_app):
    b = _demo_batch(mock_app)
    ranks = [r["priority"]["rank"] for r in b["results"]]
    assert ranks == list(range(1, len(ranks) + 1))
    assert [r["priority"]["tier"] for r in b["results"]] == sorted(r["priority"]["tier"] for r in b["results"])
    al = b["action_list"]
    assert al and al[0]["rank"] == 1 and all(a["action"] and a["who"] is not None for a in al)
    assert [a["rank"] for a in al] == sorted(a["rank"] for a in al)
    assert not any(a["kind"] == "none" for a in al)
    problem_rows = {r["row"] for r in b["results"] if r["problem"]}
    assert problem_rows and problem_rows <= {r["row"] for r in b["results"]}
    assert b["summary"]["priorities"][0]["tier"] == 1


def test_api_exports_include_priority_and_action_columns(mock_app):
    b = _demo_batch(mock_app)
    csv_text = mock_app.get(f"/claim-status/batch/{b['id']}/export?format=csv").text
    head = csv_text.splitlines()[0]
    for col in ("Priority #", "Priority", "Due By", "$ At Risk", "What To Do", "Who / Where", "Done For You (automatic)", "Steps"):
        assert col in head
    assert "1. " in csv_text and "replacement claim" in csv_text
    for leak in ("PAT HOLDER", "ZZRELMISMATCH", "NOEL", "Fixture"):
        assert leak.lower() not in csv_text.lower()
    only = mock_app.get(f"/claim-status/batch/{b['id']}/export?format=csv&problems_only=true").text
    assert len(only.splitlines()) < len(csv_text.splitlines())
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(mock_app.get(f"/claim-status/batch/{b['id']}/export?format=xlsx").content))
    assert wb.sheetnames[:2] == ["Summary", "Action list"] and "Problems" in wb.sheetnames
    ws = wb["Action list"]
    assert [c.value for c in ws[1]][:3] == ["#", "Priority", "Claim (patient / account #)"] and ws.max_row > 3
    assert wb["All claims"]["A1"].value == "Priority #"


def test_api_rerun_retries_claims_whose_actions_failed(mock_app):
    b = _demo_batch(mock_app)
    bad = dict(b["results"][0])
    bad["auto_actions"] = [{"key": "era", "status": "failed", "title": "x", "summary": "y"}]
    bad["bucket"], bad["problem"] = "paid", False
    assert cs.is_unresolved(bad)
