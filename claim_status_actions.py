"""Claim Status: act on each result - run what can be run, spell out what can't, and rank the batch.

For every checked claim this module
  1. runs the recommended action when a data source can do it (eligibility 270/271 for subscriber / relationship /
     name / DOB / member-ID problems, the 835 ERA via Stedi for "see remittance" / partial / denied claims, NPPES for
     provider problems, the payer list for payer-ID problems) and records what was done and the result,
  2. writes numbered, specific manual steps for everything it could not do (which CMS-1500 box / 837P loop to
     change, where to call or log in, what to ask for, corrected-claim frequency code 7 vs a new claim, deadlines),
  3. computes a priority (denials/rejections and filing/appeal deadlines first, then dollars at risk, then underpaid,
     then pending, paid last) with a due-by date.

PHI safety: nothing here logs member data or request/response bodies. The stored/returned result keeps names,
DOBs and member IDs masked, except the "corrections" list: the corrected subscriber / member ID / relationship the
payer has on file, which is exactly what the biller must key in. Those live only in the (mode 600) batch file and the
signed-in API view; exports mask them.
Eligibility is only ever called with the claim's own data, and never in mock mode against the real API.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from clients import stedi as stedi_client

log = logging.getLogger("claim_status")

ERA_POLL_PAGES = 4
ERA_FETCH_CAP = 60
ERA_SLACK_DAYS = 4
ERA_MAX_REPOLLS = 5  # re-list ERAs when a claim misses (the ERA may have arrived since the last listing)


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _env_on(name: str) -> bool:
    return os.environ.get(name, "1").strip().lower() not in {"0", "false", "no", "off"}


def timely_filing_days() -> int:
    return _env_int("CLAIM_STATUS_TIMELY_FILING_DAYS", 365)


def appeal_days() -> int:
    return _env_int("CLAIM_STATUS_APPEAL_DAYS", 180)


FOLLOWUP_DAYS = 7
URGENT_WINDOW_DAYS = 30

PAYER_PORTALS = {
    "00710": "the BCBSM provider portal (web-DENIS)",
}
DEFAULT_PORTAL = "the payer's provider portal (most commercial payers use Availity)"

REL_NAMES = {"01": "Spouse", "18": "Self", "19": "Child", "20": "Employee", "21": "Unknown", "39": "Organ donor",
             "40": "Cadaver donor", "53": "Life partner", "G8": "Other relationship"}
BOX6 = {"18": "Self", "01": "Spouse", "19": "Child"}  # everything else is "Other" on a CMS-1500

# Group code descriptions (CAS01).
GROUPS = {"CO": "Contractual obligation", "PR": "Patient responsibility", "OA": "Other adjustment",
          "PI": "Payer-initiated reduction", "CR": "Correction/reversal"}

# CARC -> (short meaning, kind, what to do). kind: contract | patient | fix | appeal | otherpayer | info
CARC: dict[str, tuple[str, str, str]] = {
    "1": ("Deductible", "patient", "Bill the patient for the deductible."),
    "2": ("Coinsurance", "patient", "Bill the patient for the coinsurance."),
    "3": ("Copayment", "patient", "Bill the patient for the copay."),
    "4": ("Procedure code inconsistent with the modifier or a required modifier is missing", "fix", "Fix the modifier and send a corrected claim."),
    "5": ("Procedure code inconsistent with the place of service", "fix", "Fix the place of service (box 24B) and send a corrected claim."),
    "11": ("Diagnosis inconsistent with the procedure", "fix", "Check the diagnosis pointer (box 24E) against the CPT and send a corrected claim."),
    "15": ("Authorization number missing, invalid or doesn't apply", "fix", "Get the authorization number (box 23) and send a corrected claim."),
    "16": ("Claim lacks information or has billing errors", "fix", "Read the RARC on the ERA for the missing/invalid item, correct it and send a corrected claim."),
    "18": ("Exact duplicate claim/service", "info", "Don't resubmit. Find the original claim the payer paid or denied and work that one."),
    "22": ("Another payer is primary (coordination of benefits)", "otherpayer", "Confirm the primary payer with the patient, bill that payer first, then send this payer the primary EOB."),
    "23": ("Impact of prior payer adjudication", "info", "Payment reflects the primary payer's adjudication; compare with the primary EOB."),
    "24": ("Covered under a capitation/managed-care arrangement", "otherpayer", "Bill the capitated entity/medical group, not this payer."),
    "26": ("Service before coverage began", "appeal", "Verify the coverage effective date; if the patient was covered, appeal with eligibility proof."),
    "27": ("Service after coverage ended", "otherpayer", "Verify coverage dates; ask the patient for current/other insurance and bill that payer."),
    "29": ("Timely filing limit expired", "appeal", "Appeal with proof of timely filing (clearinghouse acceptance/277CA report dated inside the limit)."),
    "31": ("Patient can't be identified as an insured", "fix", "Verify member ID, name and DOB with an eligibility check and send a corrected claim."),
    "45": ("Charge exceeds the contracted/fee-schedule amount", "contract", "Contractual write-off - post the adjustment; nothing to collect."),
    "50": ("Not medically necessary", "appeal", "Appeal with the clinical notes/treatment plan supporting medical necessity."),
    "58": ("Service rendered in an inappropriate place of service", "fix", "Fix the place of service and send a corrected claim."),
    "59": ("Reduced under multiple-procedure rules", "contract", "Payment rule applied - post the adjustment; check it against your contract."),
    "96": ("Non-covered charge", "appeal", "Check the benefit with the payer; appeal if the service should be covered."),
    "97": ("Bundled into the payment for another service", "fix", "Check NCCI edits; if separately billable, add the right modifier (e.g. 25/59) and send a corrected claim or appeal."),
    "109": ("Not covered by this payer - belongs to another payer", "otherpayer", "Find the correct payer (eligibility/patient) and bill them."),
    "119": ("Benefit maximum for the period reached", "patient", "Verify the visit/dollar limit; patient may owe, or appeal if the count is wrong."),
    "129": ("Prior processing information appears incorrect", "fix", "Fix the prior-claim reference and send a corrected claim."),
    "140": ("Patient/insured ID and name don't match", "fix", "Verify the member ID and name with an eligibility check and send a corrected claim."),
    "151": ("Payer doesn't think the documentation supports this many services", "appeal", "Appeal with notes supporting the frequency/units."),
    "167": ("Diagnosis not covered", "appeal", "Appeal if the diagnosis is correct and should be covered, otherwise correct the diagnosis."),
    "170": ("Not payable to this type of provider", "appeal", "Check the provider's credentialing/specialty with the payer."),
    "185": ("Rendering provider not eligible for this service", "fix", "Check the rendering NPI (box 24J) and enrollment; correct and resubmit."),
    "197": ("Precertification/authorization absent", "appeal", "Request a retro-authorization or appeal with the auth proof."),
    "204": ("Service not covered under the patient's current benefit plan", "appeal", "Verify the benefit; appeal if the plan should cover it."),
    "242": ("Service not provided by a network provider", "appeal", "Check the provider's network status/contract with the payer and appeal."),
    "243": ("Service not authorized by a network provider", "appeal", "Get the referral/authorization and appeal."),
    "252": ("An attachment/documentation is required", "fix", "Send the requested documentation (see the RARC) with a corrected claim or appeal."),
    "253": ("Sequestration reduction", "contract", "Federal sequestration - post the adjustment."),
    "B7": ("Provider not certified/eligible for this procedure on this date", "fix", "Verify the provider's enrollment/credentialing date with the payer."),
    "B9": ("Patient is enrolled in a hospice", "otherpayer", "Verify the hospice election; bill the correct payer."),
}


def carc_info(code: str) -> tuple[str, str, str]:
    return CARC.get(str(code).upper(), (f"Adjustment reason {code}", "info", "Look up the code on the payer's remit guide (X12 CARC list) and work it accordingly."))


# ------------------------------------------------------------------ small helpers
def _date(value: Any) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    raw = raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw) else raw
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw[:10] if fmt == "%Y-%m-%d" else raw, fmt).date()
        except ValueError:
            continue
    return None


def _fmt(d: date | None) -> str:
    return f"{d:%b} {d.day}, {d.year}" if d else ""


def _money(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(str(value).replace(",", "").replace("$", "")), 2)
    except ValueError:
        return None


def usd(value: float | None) -> str:
    return "unknown" if value is None else f"${value:,.2f}"


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _initials(first: str | None, last: str | None) -> str:
    return ".".join(x[:1].upper() for x in (first, last) if x) + "." if (first or last) else ""


def _mask_id(value: str | None) -> str:
    v = str(value or "")
    return ("\u2022" * 4 + v[-4:]) if len(v) > 4 else "\u2022" * 4


def _flag_codes(res: dict[str, Any]) -> set[str]:
    return {f.get("code") for f in res.get("flags") or []}


# ------------------------------------------------------------------ 835 ERA
def _adjustments(items: Any) -> list[dict[str, Any]]:
    """CAS segments -> [{group, code, reason, amount}] (up to six reason/amount pairs per segment)."""
    out: list[dict[str, Any]] = []
    for adj in items or []:
        if not isinstance(adj, dict):
            continue
        group = str(adj.get("claimAdjustmentGroupCode") or "").upper()
        for i in range(1, 7):
            code = adj.get("adjustmentReasonCode" + str(i))
            amount = _money(adj.get("adjustmentAmount" + str(i)))
            if code in (None, "") or amount is None:
                continue
            out.append({"group": group, "code": str(code).upper(), "amount": amount,
                        "reason": adj.get("adjustmentReason" + str(i)) or carc_info(str(code))[0]})
    return out


def index_era(era: dict[str, Any], transaction_id: str) -> list[dict[str, Any]]:
    """Flatten a Stedi 835 JSON into one entry per claim payment. Keeps amounts/codes only (no patient names)."""
    entries: list[dict[str, Any]] = []
    for txn in era.get("transactions") or []:
        fin = txn.get("financialInformation") or {}
        trace = (txn.get("paymentAndRemitReassociationDetails") or {}).get("checkOrEFTTraceNumber")
        pay_date = fin.get("checkIssueOrEFTEffectiveDate")
        for detail in txn.get("detailInfo") or []:
            for pay in detail.get("paymentInfo") or []:
                cp = pay.get("claimPaymentInfo") or {}
                lines = []
                for ln in pay.get("serviceLines") or []:
                    sp = ln.get("servicePaymentInformation") or {}
                    lines.append({
                        "procedure": sp.get("adjudicatedProcedureCode") or sp.get("submittedAdjudicatedProcedureCode"),
                        "charged": _money(sp.get("lineItemChargeAmount")),
                        "paid": _money(sp.get("lineItemProviderPaymentAmount")),
                        "adjustments": _adjustments(ln.get("serviceAdjustments")),
                        "remarks": [str(r.get("remarkCode")) for r in ln.get("healthCareCheckRemarkCodes") or [] if r.get("remarkCode")],
                    })
                entries.append({
                    "transaction_id": transaction_id,
                    "trace": trace,
                    "payment_date": pay_date,
                    "payer_claim_number": cp.get("payerClaimControlNumber"),
                    "patient_control_number": cp.get("patientControlNumber"),
                    "claim_status_code": str(cp.get("claimStatusCode") or ""),
                    "charged": _money(cp.get("totalClaimChargeAmount")),
                    "paid": _money(cp.get("claimPaymentAmount")),
                    "patient_responsibility": _money(cp.get("patientResponsibilityAmount")),
                    "adjustments": _adjustments(pay.get("claimAdjustments")),
                    "lines": lines,
                })
    return entries


def _all_adjustments(entry: dict[str, Any]) -> list[dict[str, Any]]:
    adjs = list(entry.get("adjustments") or [])
    if not adjs:  # some payers only report adjustments per service line
        for ln in entry.get("lines") or []:
            adjs += ln.get("adjustments") or []
    return adjs


def summarize_era(entry: dict[str, Any], billed: float | None, expected: float | None) -> dict[str, Any]:
    """Explain billed vs paid from one ERA claim entry."""
    adjs = _all_adjustments(entry)
    charged = entry.get("charged") if entry.get("charged") is not None else billed
    paid = entry.get("paid") or 0.0
    by_group: dict[str, float] = {}
    for a in adjs:
        by_group[a["group"]] = round(by_group.get(a["group"], 0.0) + a["amount"], 2)
    co = by_group.get("CO", 0.0)
    pr = by_group.get("PR", 0.0)
    if entry.get("patient_responsibility") is not None and not pr:
        pr = entry["patient_responsibility"]
    other = round(sum(v for k, v in by_group.items() if k not in {"CO", "PR"}), 2)
    pr_parts = {c: round(sum(a["amount"] for a in adjs if a["group"] == "PR" and a["code"] == c), 2) for c in ("1", "2", "3")}
    unexplained = round((charged or 0.0) - paid - co - pr - other, 2) if charged is not None else None
    # Distinct codes, largest dollars first, with what each means and what to do.
    codes: dict[str, dict[str, Any]] = {}
    for a in adjs:
        e = codes.setdefault(a["group"] + "-" + a["code"], {"group": a["group"], "code": a["code"], "amount": 0.0})
        e["amount"] = round(e["amount"] + a["amount"], 2)
    code_rows = []
    for e in sorted(codes.values(), key=lambda x: -abs(x["amount"])):
        meaning, kind, todo = carc_info(e["code"])
        if e["group"] == "PR" and e["code"] not in {"1", "2", "3"}:
            kind, todo = "patient", "Patient owes this amount per the payer; bill the patient after verifying."
        code_rows.append({**e, "meaning": meaning, "kind": kind, "todo": todo})
    remarks = sorted({r for ln in entry.get("lines") or [] for r in ln.get("remarks") or []})
    workable = [c for c in code_rows if c["kind"] in {"fix", "appeal", "otherpayer"} and c["amount"] > 0]
    denied_lines = [ln for ln in entry.get("lines") or [] if (ln.get("paid") or 0) == 0 and (ln.get("charged") or 0) > 0]
    if entry.get("claim_status_code") in {"4"} or (paid == 0 and workable):
        verdict = "denied"
    elif expected is not None and paid < expected * 0.98:
        verdict = "underpaid"
    elif workable or denied_lines:
        verdict = "lines_denied"
    elif unexplained is not None and abs(unexplained) >= 0.01:
        verdict = "unexplained"
    elif paid == 0 and pr > 0:
        verdict = "patient_balance"
    else:
        verdict = "balanced"
    lines = [f"Billed {usd(charged)}; the payer paid {usd(paid)}"
             + (f" (check/EFT {entry['trace']}" + (f", {_fmt(_date(entry['payment_date']))}" if _date(entry.get("payment_date")) else "") + ")" if entry.get("trace") else "") + "."]
    if co:
        cos = [c for c in code_rows if c["group"] == "CO"]
        lines.append(f"Contractual write-off (CO) {usd(co)}: " + "; ".join(f"CO-{c['code']} {c['meaning']} {usd(c['amount'])}" for c in cos) + ".")
    if pr:
        bits = [f"{n} {usd(pr_parts[c])}" for c, n in (("1", "deductible"), ("2", "coinsurance"), ("3", "copay")) if pr_parts[c]]
        lines.append(f"Patient responsibility (PR) {usd(pr)}" + (": " + ", ".join(bits) if bits else "") + " - bill the patient this amount.")
    if other:
        lines.append(f"Other adjustments (OA/PI/CR) {usd(other)}.")
    if unexplained is not None and abs(unexplained) >= 0.01:
        lines.append(f"{usd(abs(unexplained))} of the billed amount is not explained by the paid amount and adjustments.")
    elif unexplained is not None:
        lines.append("Billed = paid + adjustments + patient responsibility, so the payment reconciles.")
    return {
        "source": "835", "transaction_id": entry.get("transaction_id"), "check_number": entry.get("trace"),
        "payment_date": entry.get("payment_date"), "payer_claim_number": entry.get("payer_claim_number"),
        "charged": charged, "paid": paid, "contractual": co, "patient_responsibility": pr, "other_adjustments": other,
        "unexplained": unexplained, "codes": code_rows, "remarks": remarks, "verdict": verdict, "explanation": lines,
        "lines": [{"procedure": ln.get("procedure"), "charged": ln.get("charged"), "paid": ln.get("paid"),
                   "codes": [f"{a['group']}-{a['code']} {usd(a['amount'])}" for a in ln.get("adjustments") or []],
                   "remarks": ln.get("remarks")} for ln in entry.get("lines") or []],
    }


class ActionContext:
    """Per-run state: the 835 ERAs discovered so far (shared across claims), and API-health short-circuits."""

    def __init__(self, *, mock: bool = False, eligibility: bool | None = None, era: bool | None = None, nppes: bool | None = None):
        self.mock = mock
        self.eligibility = _env_on("CLAIM_STATUS_AUTO_ELIGIBILITY") if eligibility is None else eligibility
        self.era = _env_on("CLAIM_STATUS_AUTO_ERA") if era is None else era
        self.nppes = (not mock and _env_on("CLAIM_STATUS_NPPES_LOOKUP")) if nppes is None else nppes
        self.auth_failed = False
        self.entries: list[dict[str, Any]] = []
        self.seen: set[str] = set()
        self.window_start: date | None = None
        self.listed = 0
        self.repolls = 0
        self.fetch_failures = 0
        self.era_error: str | None = None
        self.lock = asyncio.Lock()
        self.npi_cache: dict[str, dict[str, Any]] = {}

    async def load_eras(self, client: httpx.AsyncClient, start: date, *, force: bool = False) -> None:
        """Make sure the ERAs processed since `start` are indexed (incremental; errors are remembered, not retried)."""
        async with self.lock:
            if self.era_error or self.auth_failed or (self.window_start and start >= self.window_start and not force):
                return
            if force:
                if self.repolls >= ERA_MAX_REPOLLS:
                    return
                self.repolls += 1
                start = min(start, self.window_start or start)
            today = date.today()
            start = min(start, today - timedelta(days=1))
            token: str | None = None
            candidates: list[str] = []
            try:
                for _ in range(ERA_POLL_PAGES):
                    page = await stedi_client.poll_transactions(
                        client, start=None if token else f"{start.isoformat()}T00:00:00Z", page_token=token, mock=self.mock)
                    items = page.get("items") or []
                    for it in items:
                        tx = ((it.get("x12") or {}).get("metadata") or {}).get("transaction") or {}
                        tid = it.get("transactionId")
                        if tx.get("transactionSetIdentifier") == "835" and tid and tid not in self.seen:
                            candidates.append(tid)
                    token = page.get("nextPageToken")
                    self.listed += len(items)
                    if not token or len(items) < 500:
                        break
                for tid in candidates[:ERA_FETCH_CAP]:
                    self.seen.add(tid)
                    try:
                        self.entries += index_era(await stedi_client.get_era_835(client, tid, mock=self.mock), tid)
                    except stedi_client.StediReportHTTPError:
                        self.fetch_failures += 1
                self.window_start = min(start, self.window_start or start)
            except PermissionError:
                self.auth_failed = True
                raise
            except stedi_client.StediReportHTTPError as exc:
                self.era_error = f"HTTP {exc.status_code}"
            except (httpx.HTTPError, ValueError) as exc:
                self.era_error = exc.__class__.__name__

    def find(self, res: dict[str, Any], data: dict[str, Any]) -> dict[str, Any] | None:
        check = _norm(res.get("check_number"))
        pcns = {_norm(res.get("payer_claim_number")), _norm(data.get("payer_claim_number"))} - {""}
        acct = _norm(data.get("patient_account_number"))
        paid = res.get("paid")
        best, best_score = None, 0
        for e in self.entries:
            score = 0
            if check and check not in {"0"} and _norm(e.get("trace")) == check:
                score += 2
            if pcns and _norm(e.get("payer_claim_number")) in pcns:
                score += 3
            if acct and _norm(e.get("patient_control_number")) == acct:
                score += 2
            if paid is not None and e.get("paid") is not None and abs(e["paid"] - paid) < 0.01:
                score += 1
            if score > best_score:
                best, best_score = e, score
        return best if best_score >= 3 else None



# ------------------------------------------------------------------ eligibility (270/271)
def _ymd(value: Any) -> str | None:
    d = _date(value)
    return d.strftime("%Y%m%d") if d else None


def _person(obj: dict[str, Any]) -> dict[str, Any]:
    plan = obj.get("planInformation") or {}
    return {
        "first": str(obj.get("firstName") or "").strip(), "last": str(obj.get("lastName") or "").strip(),
        "member_id": str(obj.get("memberId") or "").strip(), "dob": _date(obj.get("dateOfBirth")),
        "group": str(obj.get("groupNumber") or plan.get("groupNumber") or "").strip(),
        "relation_code": str(obj.get("relationToSubscriberCode") or "").strip(),
        "relation": str(obj.get("relationToSubscriber") or "").strip(),
    }


def build_eligibility_body(data: dict[str, Any], payer_id: str, provider: dict[str, Any], *, variant: str,
                           payer_subscriber: dict[str, Any] | None = None) -> dict[str, Any]:
    """270 from the claim's own data. variant 'claim': as billed. variant 'payer': the payer's subscriber (from the 277)
    with the claim's patient as the dependent."""
    is_self = (data.get("patient_is_subscriber") or "Y") == "Y"
    dos = _ymd(data.get("dos_from"))
    encounter: dict[str, Any] = {"serviceTypeCodes": ["30"]}
    if dos:
        encounter["dateOfService"] = dos
    if variant == "payer" and payer_subscriber:
        sub: dict[str, Any] = {"memberId": payer_subscriber.get("memberId") or data.get("member_id"),
                               "firstName": payer_subscriber.get("firstName"), "lastName": payer_subscriber.get("lastName")}
        if payer_subscriber.get("dateOfBirth"):
            sub["dateOfBirth"] = _ymd(payer_subscriber["dateOfBirth"])
        pat = {"firstName": data.get("subscriber_first_name") if is_self else data.get("patient_first_name"),
               "lastName": data.get("subscriber_last_name") if is_self else data.get("patient_last_name"),
               "dateOfBirth": _ymd(data.get("subscriber_dob") if is_self else data.get("patient_dob"))}
        dependents = [{k: v for k, v in pat.items() if v}]
    else:
        sub = {"memberId": data.get("member_id"), "firstName": data.get("subscriber_first_name"), "lastName": data.get("subscriber_last_name"),
               "dateOfBirth": _ymd(data.get("subscriber_dob"))}
        dependents = []
        if not is_self:
            pat = {"firstName": data.get("patient_first_name"), "lastName": data.get("patient_last_name"), "dateOfBirth": _ymd(data.get("patient_dob"))}
            dependents = [{k: v for k, v in pat.items() if v}]
    body: dict[str, Any] = {"tradingPartnerServiceId": payer_id, "provider": provider,
                            "subscriber": {k: v for k, v in sub.items() if v}, "encounter": encounter}
    if dependents and dependents[0]:
        body["dependents"] = dependents
    return body


def parse_eligibility(resp: dict[str, Any]) -> dict[str, Any]:
    from eligibility import _coverage_summary, _extract_errors, classify_errors

    errors = _extract_errors(resp)
    deps = [_person(d) for d in resp.get("dependents") or [] if isinstance(d, dict)]
    cov = _coverage_summary(resp)
    return {"subscriber": _person(resp.get("subscriber") or {}), "dependent": deps[0] if deps else None, "errors": errors,
            "classification": classify_errors(errors), "coverage_active": cov.get("coverage_active"), "plan_names": cov.get("plan_names") or []}


async def _provider_for_270(client: httpx.AsyncClient, data: dict[str, Any], ctx: ActionContext) -> dict[str, Any]:
    npi = data.get("billing_npi") or data.get("rendering_npi")
    provider: dict[str, Any] = {"npi": npi} if npi else {}
    name = data.get("billing_provider_name") or data.get("rendering_provider_name")
    if not name and npi:
        if ctx.mock:
            name = "MOCK PRACTICE"
        elif ctx.nppes:
            try:
                rec = ctx.npi_cache.get(npi) or await __import__("clients.nppes", fromlist=["lookup_nppes"]).lookup_nppes(client, npi)
                ctx.npi_cache[npi] = rec
                name = rec.get("organization_name") or rec.get("name")
            except Exception:  # NPPES is a convenience here; the payer can usually answer with the NPI alone
                name = None
    if name:
        provider["organizationName"] = name
    return provider


def _differs(a: str | None, b: str | None) -> bool:
    return bool(_norm(a) and _norm(b) and _norm(a) != _norm(b))


def _person_label(p: dict[str, Any]) -> str:
    return (p.get("first", "") + " " + p.get("last", "")).strip()


def build_corrections(data: dict[str, Any], flags: set[str], elig: dict[str, Any] | None, resp: dict[str, Any] | None) -> list[dict[str, Any]]:
    """What the claim should say, from the payer's own records (271 first, else the 277's demographics)."""
    is_self = (data.get("patient_is_subscriber") or "Y") == "Y"
    psub: dict[str, Any] = {}
    pdep: dict[str, Any] = {}
    source = ""
    if elig and (elig["subscriber"]["last"] or elig["subscriber"]["member_id"]):
        psub, pdep, source = elig["subscriber"], elig["dependent"] or {}, "eligibility (271)"
    if not psub and resp:
        s, d = resp.get("subscriber") or {}, resp.get("dependent") or {}
        psub = {"first": s.get("firstName") or "", "last": s.get("lastName") or "", "member_id": s.get("memberId") or "", "dob": _date(s.get("dateOfBirth")), "group": ""}
        pdep = {"first": d.get("firstName") or "", "last": d.get("lastName") or "", "dob": _date(d.get("dateOfBirth")), "relation_code": "", "relation": ""} if (d.get("firstName") or d.get("lastName")) else {}
        source = "the payer's claim-status response (277)"
    if not psub:
        return []
    out: list[dict[str, Any]] = []

    def add(box: str, loop: str, field: str, claim_val: str, payer_val: str, claim_masked: str, payer_masked: str) -> None:
        out.append({"box": box, "loop": loop, "field": field, "claim": claim_val, "payer": payer_val,
                    "claim_masked": claim_masked, "payer_masked": payer_masked, "source": source})

    claim_sub_first = data.get("subscriber_first_name") or ""
    claim_sub_last = data.get("subscriber_last_name") or ""
    if "RELATIONSHIP_MISMATCH" in flags:
        if is_self and pdep:
            code = pdep.get("relation_code") or ""
            label = REL_NAMES.get(code) or (pdep.get("relation") or "")
            b6 = BOX6.get(code, "Other" if code else "")
            claim_rel = "Self"
            payer_rel = (b6 + (" (" + code + ")" if code else "")) if b6 else "the dependent relationship (confirm: Spouse / Child / Other)"
            add("Box 6", "2000B SBR02 / 2000C PAT01", "Patient relationship to insured", claim_rel, payer_rel, claim_rel, payer_rel)
            add("Box 4", "2010BA NM1", "Insured's name", (claim_sub_first + " " + claim_sub_last).strip(), _person_label(psub),
                _initials(claim_sub_first, claim_sub_last), _initials(psub.get("first"), psub.get("last")))
            if _differs(psub.get("member_id"), data.get("member_id")):
                add("Box 1a", "2010BA NM109", "Insured's ID number", data.get("member_id") or "", psub.get("member_id") or "",
                    _mask_id(data.get("member_id")), _mask_id(psub.get("member_id")))
            if psub.get("dob") and psub["dob"] != _date(data.get("subscriber_dob")):
                add("Box 11a", "2010BA DMG02", "Insured's date of birth", data.get("subscriber_dob") or "", psub["dob"].isoformat(), "", "year " + str(psub["dob"].year))
            if psub.get("group"):
                add("Box 11", "2000B SBR03", "Insured's group number", "", psub["group"], "", psub["group"])
            if pdep.get("first") and _differs(_person_label(pdep), (claim_sub_first + " " + claim_sub_last).strip()):
                add("Box 2", "2010CA NM1", "Patient name (the patient moves to the dependent loop)",
                    (claim_sub_first + " " + claim_sub_last).strip(), _person_label(pdep),
                    _initials(claim_sub_first, claim_sub_last), _initials(pdep.get("first"), pdep.get("last")))
        elif not is_self:
            add("Box 6", "2000B SBR02", "Patient relationship to insured", "Dependent", "Self (18)", "Dependent", "Self (18)")
            add("Box 4", "2010BA NM1", "Insured's name", "the policyholder", "same as the patient (box 4 = the patient)", "", "")
            if psub.get("member_id") and _differs(psub["member_id"], data.get("member_id")):
                add("Box 1a", "2010BA NM109", "Insured's ID number", data.get("member_id") or "", psub["member_id"], _mask_id(data.get("member_id")), _mask_id(psub["member_id"]))
    elif psub and "MEMBER_ID_MISMATCH" in flags and psub.get("member_id"):
        add("Box 1a", "2010BA NM109", "Insured's ID number", data.get("member_id") or "", psub["member_id"], _mask_id(data.get("member_id")), _mask_id(psub["member_id"]))
    if "NAME_MISMATCH" in flags and "RELATIONSHIP_MISMATCH" not in flags and psub.get("last"):
        add("Box 4", "2010BA NM1", "Insured's name", (claim_sub_first + " " + claim_sub_last).strip(), _person_label(psub),
            _initials(claim_sub_first, claim_sub_last), _initials(psub.get("first"), psub.get("last")))
    if "DOB_MISMATCH" in flags and psub.get("dob"):
        add("Box 11a / 3", "2010BA DMG02", "Date of birth", data.get("subscriber_dob") or data.get("patient_dob") or "", psub["dob"].isoformat(), "", "year " + str(psub["dob"].year))
    return out


async def run_eligibility(client: httpx.AsyncClient, res: dict[str, Any], data: dict[str, Any], flags: set[str],
                          resp: dict[str, Any] | None, ctx: ActionContext) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """One or two 270s. Returns (action record, parsed 271 or None). Never logs member data."""
    rec: dict[str, Any] = {"key": "eligibility", "title": "Eligibility check (270/271)"}
    if not ctx.eligibility:
        return {**rec, "status": "skipped", "summary": "Automatic eligibility checks are turned off on this server (CLAIM_STATUS_AUTO_ELIGIBILITY=0)."}, None
    if ctx.auth_failed:
        return {**rec, "status": "failed", "summary": "Not run: Stedi rejected the API key earlier in this batch."}, None
    payer_id = res.get("payer_id")
    if not payer_id:
        return {**rec, "status": "skipped", "summary": "Not run: the payer ID isn't resolved yet."}, None
    provider = await _provider_for_270(client, data, ctx)
    if not provider.get("npi"):
        return {**rec, "status": "skipped", "summary": "Not run: the claim has no billing/rendering NPI to send the inquiry under."}, None
    psub = (resp or {}).get("subscriber") or {}
    is_self = (data.get("patient_is_subscriber") or "Y") == "Y"
    can_payer_variant = bool(psub.get("firstName") or psub.get("lastName"))
    order = ["payer", "claim"] if ("RELATIONSHIP_MISMATCH" in flags and is_self and can_payer_variant) else ["claim", "payer"]
    if not can_payer_variant:
        order = ["claim"]
    last_summary = ""
    for variant in order[:2]:
        body = build_eligibility_body(data, payer_id, provider, variant=variant, payer_subscriber=psub)
        try:
            raw = await stedi_client.eligibility_check(client, body) if not ctx.mock else await _mock_eligibility(client, body)
        except PermissionError:
            ctx.auth_failed = True
            return {**rec, "status": "failed", "summary": "Stedi rejected the API key (401/403), so the eligibility check could not run. Fix STEDI_API_KEY and use Re-run unresolved."}, None
        except stedi_client.StediEligibilityHTTPError as exc:
            last_summary = f"Stedi/the payer returned HTTP {exc.status_code} for the eligibility request."
            continue
        except (httpx.HTTPError, ValueError) as exc:
            last_summary = f"The eligibility request failed ({exc.__class__.__name__})."
            continue
        parsed = parse_eligibility(raw)
        if parsed["errors"] and parsed["classification"] in {"PATIENT_ISSUE", "PROVIDER_NOT_RECOGNIZED", "PAYER_UNAVAILABLE", "INCONCLUSIVE"} and not (parsed["subscriber"]["last"] or parsed["dependent"]):
            codes = ", ".join(sorted({e["code"] + " " + str(e["description"]) for e in parsed["errors"]})[:3])
            last_summary = f"The payer answered with an error: {codes}."
            continue
        return {**rec, "status": "done", "variant": variant,
                "summary": _elig_summary(parsed, data)}, parsed
    return {**rec, "status": "failed", "summary": (last_summary or "No usable eligibility response.") + " Do it by hand with the steps below."}, None


async def _mock_eligibility(client: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    from clients.registry import STEDI_ELIGIBILITY_URL

    response = await client.post(STEDI_ELIGIBILITY_URL, json=body, headers={"Authorization": "mock-no-key"})
    if response.status_code in {401, 403}:
        raise PermissionError("mock auth failure")
    if response.status_code != 200:
        raise stedi_client.StediEligibilityHTTPError(response.status_code, None)
    return response.json()


def _elig_summary(e: dict[str, Any], data: dict[str, Any]) -> str:
    sub, dep = e["subscriber"], e["dependent"]
    who = "subscriber " + (_initials(sub["first"], sub["last"]) or "on file") + (" (ID " + _mask_id(sub["member_id"]) + ")" if sub["member_id"] else "")
    cov = {True: "Coverage is active", False: "Coverage is NOT active", None: "Coverage status wasn't returned"}[e["coverage_active"]]
    if dep and (dep["first"] or dep["last"]):
        rel = REL_NAMES.get(dep["relation_code"]) or dep["relation"] or "dependent"
        return f"The payer has {who} and the patient ({_initials(dep['first'], dep['last'])}) as a dependent ({rel}). {cov}. Corrected values are listed below."
    return f"The payer has {who} with the patient as the subscriber (Self). {cov}. Corrected values are listed below."



# ------------------------------------------------------------------ what to do, who/where, deadline, priority
DEADLINE_KINDS = {"appeal", "rejected_resubmit", "corrected_claim", "dispute_underpayment", "work_denied_lines", "resolve_not_found"}
KIND_TIER = {"appeal": 1, "rejected_resubmit": 1, "corrected_claim": 2, "fix_input": 2, "resolve_not_found": 2, "provide_info": 2,
             "retry": 2, "resolve_multiple": 3, "dispute_underpayment": 3, "work_denied_lines": 3, "call_payer": 3,
             "post_payment": 4, "bill_patient": 4, "wait": 4, "none": 5}
TIER_LABEL = {1: "P1 Critical", 2: "P2 High", 3: "P3 Medium", 4: "P4 Low", 5: "P5 No action"}


def choose_kind(res: dict[str, Any], flags: set[str], era: dict[str, Any] | None) -> str:
    bucket = res.get("bucket")
    verdict = (era or {}).get("verdict")
    kinds = {c["kind"] for c in (era or {}).get("codes") or [] if c["amount"] > 0 and c["group"] != "PR"}
    if bucket == "invalid" or "PAYER_UNRESOLVED" in flags:
        return "fix_input"
    if "PAYER_NOT_SUPPORTED" in flags:
        return "call_payer"
    if bucket == "error":
        return "retry"
    if bucket == "rejected":
        return "rejected_resubmit"
    if bucket == "not_found":
        return "resolve_not_found"
    if bucket == "info_requested":
        return "provide_info"
    if flags & {"RELATIONSHIP_MISMATCH", "MEMBER_ID_MISMATCH", "NAME_MISMATCH", "DOB_MISMATCH"}:
        return "corrected_claim"
    if bucket == "multiple":
        return "resolve_multiple"
    if bucket in {"denied", "partial"}:
        if "UNDERPAID" in flags or verdict == "underpaid":
            return "dispute_underpayment"
        if era and verdict in {"patient_balance"}:
            return "bill_patient"
        if era and verdict == "balanced":
            return "post_payment"
        if era and kinds == {"fix"}:
            return "corrected_claim"
        return "appeal" if bucket == "denied" else "work_denied_lines"
    if bucket in {"pending", "acknowledged"}:
        return "call_payer" if "PENDING_AGED" in flags else "wait"
    if flags & {"SEE_REMITTANCE", "BILLED_MISMATCH", "PAYER_CLAIM_MISMATCH", "MULTIPLE_RESOLVED"}:
        if era and verdict in {"denied", "lines_denied", "underpaid"}:
            return {"denied": "appeal", "lines_denied": "work_denied_lines", "underpaid": "dispute_underpayment"}[verdict]
        return "post_payment"
    return "none"


def compute_deadline(kind: str, res: dict[str, Any], data: dict[str, Any], era: dict[str, Any] | None, today: date) -> dict[str, Any]:
    dos = _date(data.get("dos_to")) or _date(data.get("dos_from"))
    filing = dos + timedelta(days=timely_filing_days()) if dos else None
    final = res.get("bucket") in {"denied", "partial", "paid", "finalized"} or bool(era)
    remit = _date((era or {}).get("payment_date")) or (_date(res.get("check_issue_date")) or _date(res.get("paid_date")) or (_date(res.get("effective_date")) if final else None))
    appeal = remit + timedelta(days=appeal_days()) if remit else None
    due, reason = None, ""
    if kind in {"rejected_resubmit", "resolve_not_found", "corrected_claim", "fix_input"}:
        due, reason = filing, f"timely filing ({timely_filing_days()} days from the date of service, assumed)"
        if kind == "corrected_claim" and appeal and filing and appeal < filing and res.get("bucket") in {"denied", "partial"}:
            due, reason = appeal, f"appeal/corrected-claim window ({appeal_days()} days from the remit, assumed)"
    elif kind in {"appeal", "dispute_underpayment", "work_denied_lines"}:
        due, reason = (appeal, f"appeal window ({appeal_days()} days from the remit, assumed)") if appeal else (filing, "timely filing (assumed; no remit date on file)")
        if filing and due and filing < due:
            due, reason = filing, "timely filing (assumed)"
    elif kind in {"call_payer", "provide_info", "retry"}:
        due, reason = today + timedelta(days=FOLLOWUP_DAYS if kind != "provide_info" else 3), "follow-up date"
        if filing and filing < due:
            due, reason = filing, "timely filing (assumed)"
    elif kind == "wait":
        due, reason = today + timedelta(days=FOLLOWUP_DAYS * 2), "re-check date"
    out: dict[str, Any] = {"due_by": due.isoformat() if due else None, "due_basis": reason,
                           "days_left": (due - today).days if due else None,
                           "timely_filing_date": filing.isoformat() if filing else None, "appeal_date": appeal.isoformat() if appeal else None}
    return out


def compute_at_risk(res: dict[str, Any], data: dict[str, Any], era: dict[str, Any] | None, kind: str) -> tuple[float, str]:
    billed = res.get("billed_input") if res.get("billed_input") is not None else (res.get("billed") or 0.0)
    billed = billed or 0.0
    paid = res.get("paid") or 0.0
    expected = res.get("expected_amount")
    if kind in {"none", "bill_patient", "post_payment"} and not (era and era.get("unexplained") and abs(era["unexplained"]) >= 0.01):
        if kind == "bill_patient" and era:
            return round(era.get("patient_responsibility") or 0.0, 2), "patient balance to collect (not a payer loss)"
        return 0.0, ""
    if era:
        if expected is not None and kind == "dispute_underpayment":
            return round(max(expected - paid, 0.0), 2), "expected amount minus paid"
        workable = sum(c["amount"] for c in era["codes"] if c["group"] != "PR" and c["kind"] in {"fix", "appeal", "otherpayer"} and c["amount"] > 0)
        gap = max(era.get("unexplained") or 0.0, 0.0)
        risk = round(workable + gap, 2) if (workable or gap) else round(max(billed - paid - era["contractual"] - era["patient_responsibility"], 0.0), 2)
        if kind == "corrected_claim" and not risk and paid:
            return round(paid, 2), "the payment already made - the payer may reverse or recoup it until the subscriber/relationship is corrected (the ERA accounts for the rest as contractual write-off and patient responsibility)"
        if risk or kind not in {"corrected_claim"}:
            return risk, "from the 835 ERA: billed - paid - contractual write-off - patient responsibility"
    if expected is not None and res.get("bucket") == "partial":
        return round(max(expected - paid, 0.0), 2), "expected amount minus paid"
    risk = round(max(billed - paid, 0.0), 2)
    return risk, "billed minus paid (upper bound: expected patient responsibility isn't known yet)" if paid else "billed amount"


def compute_priority(kind: str, res: dict[str, Any], data: dict[str, Any], era: dict[str, Any] | None, today: date) -> dict[str, Any]:
    dl = compute_deadline(kind, res, data, era, today)
    at_risk, risk_note = compute_at_risk(res, data, era, kind)
    paid = res.get("paid") or 0.0
    tier = KIND_TIER.get(kind, 4)
    days_left = dl["days_left"]
    urgent = days_left is not None and days_left <= URGENT_WINDOW_DAYS and kind in DEADLINE_KINDS and (at_risk > 0 or paid > 0 or res.get("bucket") in {"rejected", "denied"})
    if urgent:
        tier = 1
    why = []
    if res.get("bucket") in {"denied", "rejected"}:
        why.append(res.get("bucket_label", "").lower())
    if urgent:
        why.append("overdue by " + str(-days_left) + " day(s)" if days_left < 0 else "deadline in " + str(days_left) + " day(s)")
    if at_risk:
        why.append(usd(at_risk) + " at risk")
    return {"tier": tier, "label": TIER_LABEL[tier], "rank": None, **dl, "at_risk": at_risk, "at_risk_note": risk_note,
            "overdue": bool(days_left is not None and days_left < 0 and kind in DEADLINE_KINDS), "why": ", ".join(why) or "no action needed"}


def sort_key(res: dict[str, Any]) -> tuple[Any, ...]:
    p = res.get("priority") or {}
    dl = p.get("days_left")
    return (p.get("tier", 9), dl if dl is not None else 99999, -(p.get("at_risk") or 0.0), res.get("row") or 0)


def rank_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Most urgent first; stamps priority.rank (1 = do this first). Results without a priority sort last."""
    ordered = sorted(results, key=sort_key)
    for i, r in enumerate(ordered, start=1):
        if r.get("priority"):
            r["priority"]["rank"] = i
    return ordered


def action_list(ordered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One line per claim that needs something done (rank order)."""
    out = []
    for r in ordered:
        p, na = r.get("priority") or {}, r.get("next_action") or {}
        if not p or na.get("kind") == "none":
            continue
        out.append({"rank": p.get("rank"), "row": r.get("row"), "tier": p.get("tier"), "label": p.get("label"), "patient": r.get("patient_initials"),
                    "patient_account_number": r.get("patient_account_number"), "payer": r.get("payer_name"), "kind": na.get("kind"),
                    "action": na.get("headline"), "who": na.get("who"), "where": na.get("where"), "due_by": p.get("due_by"),
                    "due_basis": p.get("due_basis"), "days_left": p.get("days_left"), "overdue": p.get("overdue"),
                    "at_risk": p.get("at_risk"), "why": p.get("why"), "auto_done": [a["title"] for a in r.get("auto_actions") or [] if a.get("status") == "done"]})
    return out



# ------------------------------------------------------------------ the plan (numbered manual steps)
def _portal(res: dict[str, Any]) -> str:
    return PAYER_PORTALS.get(str(res.get("payer_id") or ""), DEFAULT_PORTAL)


def _deadline_step(prio: dict[str, Any], verb: str) -> str:
    due = _date(prio.get("due_by"))
    if not due:
        return ""
    dl = prio.get("days_left")
    when = "OVERDUE by " + str(-dl) + " day(s) - do it today and ask the payer for a late-filing/appeal exception" if dl is not None and dl < 0 else f"{dl} day(s) left"
    return f"{verb} by {_fmt(due)} ({when}; {prio.get('due_basis')}). Confirm the actual limit in the payer contract."


def _corr_line(corrections: list[dict[str, Any]]) -> str:
    return "; ".join(f"{c['box']} {c['field']}: {c['claim_masked'] or 'current value'} -> {c['payer_masked'] or c['payer']}" for c in corrections)


def _era_steps(era: dict[str, Any], res: dict[str, Any]) -> list[str]:
    steps = []
    co, pr = era.get("contractual") or 0.0, era.get("patient_responsibility") or 0.0
    if era.get("paid") or co or pr:
        post = f"Post the ERA (check/EFT {era.get('check_number') or res.get('check_number') or '-'}): payment {usd(era.get('paid'))}"
        if co:
            post += f", contractual write-off {usd(co)}"
        if pr:
            post += f", move {usd(pr)} to patient responsibility and send the patient a statement"
        steps.append(post + ".")
    for c in era.get("codes") or []:
        if c["kind"] in {"fix", "appeal", "otherpayer"} and c["amount"] > 0 and c["group"] != "PR":
            steps.append(f"{c['group']}-{c['code']} ({c['meaning']}, {usd(c['amount'])}): {c['todo']}")
    if era.get("remarks"):
        steps.append("Read the remark codes on the ERA (RARC " + ", ".join(era["remarks"]) + ") - they name the exact item the payer wants fixed.")
    return steps


def _get_era_steps(res: dict[str, Any], era_rec: dict[str, Any] | None) -> list[str]:
    check = res.get("check_number")
    why = (" (automatic lookup: " + era_rec["summary"] + ")") if era_rec and era_rec.get("status") in {"failed", "none"} else ""
    where = _portal(res)
    return [f"Get the 835/ERA: log in to {where} -> Remittance/ERA -> search check/EFT # {check or '(none returned - search by payer claim # ' + str(res.get('payer_claim_number') or '?') + ')'}"
            + (f", paid {_fmt(_date(res.get('paid_date') or res.get('check_issue_date')))}" if _date(res.get("paid_date") or res.get("check_issue_date")) else "")
            + ". Or open Stedi -> 835 ERAs if ERA delivery is enrolled for this payer." + why]


def build_plan(kind: str, res: dict[str, Any], data: dict[str, Any], flags: set[str], era: dict[str, Any] | None,
               auto: list[dict[str, Any]], corrections: list[dict[str, Any]], prio: dict[str, Any]) -> dict[str, Any]:
    pcn = res.get("payer_claim_number") or res.get("payer_claim_number_input") or ""
    paid = res.get("paid") or 0.0
    portal = _portal(res)
    payer = res.get("payer_name") or "the payer"
    by_key = {a["key"]: a for a in auto}
    era_rec = by_key.get("era")
    elig_rec = by_key.get("eligibility")
    steps: list[str] = []
    who, where = "Billing team", "Practice-management system, then the clearinghouse"
    headline = res.get("recommended_action") or "Review this claim"

    if kind == "corrected_claim":
        mism = [m for m in ("RELATIONSHIP_MISMATCH", "MEMBER_ID_MISMATCH", "NAME_MISMATCH", "DOB_MISMATCH") if m in flags]
        headline = {"RELATIONSHIP_MISMATCH": "Fix the subscriber and patient relationship, then send a corrected claim (frequency 7)",
                    "MEMBER_ID_MISMATCH": "Fix the member ID, then send a corrected claim (frequency 7)",
                    "NAME_MISMATCH": "Fix the name to match the payer, then send a corrected claim (frequency 7)",
                    "DOB_MISMATCH": "Fix the date of birth to match the payer, then send a corrected claim (frequency 7)"}.get(mism[0] if mism else "", "Correct the claim data and send a corrected claim (frequency 7)")
        if elig_rec and elig_rec["status"] == "done":
            steps.append("Done for you - eligibility check: " + elig_rec["summary"])
        else:
            steps.append(f"Run an eligibility check (270/271) for the date of service in {portal} and note the subscriber, member ID and relationship the payer returns"
                         + ((" (the automatic check didn't work: " + elig_rec["summary"] + ")") if elig_rec else "") + ".")
        if corrections:
            steps.append("In the patient's insurance record change: " + _corr_line(corrections) + ". Full corrected values are in the Corrections table on this claim.")
        else:
            steps.append("In the patient's insurance record set the insured (CMS-1500 box 4, 837P loop 2010BA), insured ID (box 1a), group (box 11) and relationship (box 6, loop 2000B SBR02) to exactly what the payer returned.")
        if res.get("bucket") in {"not_found", "rejected"} or not (pcn or paid):
            steps.append("Send as a NEW claim (frequency code 1): the payer has no adjudicated claim to replace.")
        else:
            steps.append(f"Send it as a replacement claim: CMS-1500 box 22 resubmission code 7 with original ref. no. {pcn or '(payer claim #)'}; in the 837P set CLM05-3 = 7 and loop 2300 REF*F8 = {pcn or '(payer claim #)'}. Keep the same patient account # (box 26) and every service line.")
        d = _deadline_step(prio, "Submit")
        if d:
            steps.append(d)
        if paid:
            steps.append(f"The payer already paid {usd(paid)} under the wrong subscriber/relationship. Call Provider Services ({portal} -> Contact us) and ask: will the payment move to the right member when the replacement claim processes, or will it be recouped? Don't refund until they confirm in writing.")
        steps.append("Re-run this claim in this tool 10-14 days after submitting; it should show the corrected subscriber and a new payer claim number.")
        where = "Practice-management system (insurance tab), then resubmit through the clearinghouse"
    elif kind == "appeal":
        headline = "Work the denial: " + ("fix and resubmit" if era and any(c["kind"] == "fix" for c in era["codes"] if c["group"] != "PR") else "appeal or request reconsideration")
        if era:
            steps.append("Done for you - 835 ERA pulled: " + " ".join(era["explanation"][:2]))
            steps += _era_steps(era, res)
        else:
            steps += _get_era_steps(res, era_rec)
            steps.append("Read the CARC/RARC codes on the ERA: they say why it was denied. Fixable data/coding errors (CARC 4, 5, 11, 16, 31, 140, 185) get a corrected claim; medical-necessity, authorization and coverage denials get an appeal.")
        steps.append(f"Call {payer} Provider Services (or use {portal} -> Claims -> Reconsideration/Appeal). Ask: the exact denial reason, whether a corrected claim or an appeal is required, the appeal address/fax/portal, and the appeal deadline. Write down the call reference number.")
        steps.append("Corrected claim = frequency code 7 with the original payer claim # " + (pcn or "(from the ERA)") + " in box 22. Appeal = a written letter with the denial/ERA, clinical notes and a corrected claim if data changed.")
        d = _deadline_step(prio, "File")
        if d:
            steps.append(d)
        where = f"{portal} / Provider Services phone line"
    elif kind == "work_denied_lines":
        headline = "Work the unpaid service lines (partial payment)"
        if era:
            steps.append("Done for you - 835 ERA pulled: " + " ".join(era["explanation"][:2]))
            steps += _era_steps(era, res)
        else:
            steps += _get_era_steps(res, era_rec)
        steps.append("For each unpaid line: fix the coding/modifier/auth problem named on the ERA and send a replacement claim (frequency 7, original ref. " + (pcn or "payer claim #") + ") with ALL lines, or appeal the line.")
        d = _deadline_step(prio, "File")
        if d:
            steps.append(d)
        where = f"Practice-management system / {portal}"
    elif kind == "dispute_underpayment":
        headline = "Dispute the underpayment (payment below the expected/contracted amount)"
        if era:
            steps.append("Done for you - 835 ERA pulled: " + " ".join(era["explanation"][:2]))
        else:
            steps += _get_era_steps(res, era_rec)
        exp = res.get("expected_amount")
        steps.append(f"Compare the allowed amount on the ERA with your contract fee schedule for the CPT code(s)" + (f" (expected {usd(exp)}, paid {usd(paid)})" if exp is not None else "") + ".")
        steps.append(f"If the allowed amount is below contract, file a payment dispute/reconsideration in {portal} (or call Provider Services): cite the contract rate, claim # {pcn or '?'}, check/EFT # {res.get('check_number') or '?'} and ask for reprocessing.")
        d = _deadline_step(prio, "File")
        if d:
            steps.append(d)
        where = f"{portal} / Provider Services phone line"
    elif kind == "rejected_resubmit":
        headline = "Fix the rejection and send a NEW claim (frequency 1)"
        steps.append("Read the rejection reason on this row (the STC status/entity). A rejected claim never reached adjudication, so a replacement (frequency 7) is wrong.")
        steps.append("Correct the item the rejection names (e.g. provider ID/taxonomy, member ID, diagnosis) in the billing system.")
        steps.append("Resubmit as a new claim (CMS-1500 box 22 left blank / 837P CLM05-3 = 1).")
        d = _deadline_step(prio, "Resubmit")
        if d:
            steps.append(d)
    elif kind == "resolve_not_found":
        headline = "Find out whether the payer ever received this claim"
        npi = by_key.get("nppes")
        if elig_rec and elig_rec["status"] == "done":
            steps.append("Done for you - eligibility check: " + elig_rec["summary"])
        if npi and npi["status"] == "done":
            steps.append("Done for you - provider check: " + npi["summary"])
        steps.append("Open Stedi (or your clearinghouse) -> Claims -> find this claim by patient account # and read the 277CA acceptance report: accepted by the payer, or rejected?")
        steps.append("If it was rejected or never sent: fix the reason and send a NEW claim (frequency 1) before the filing deadline.")
        steps.append(f"If it was accepted more than 10 days ago: call {payer} Provider Services, give the clearinghouse claim/trace #, and ask them to locate it; verify the payer ID and subscriber/dependent setup.")
        d = _deadline_step(prio, "Have it received")
        if d:
            steps.append(d)
        where = "Clearinghouse (Stedi) claims view, then the payer"
    elif kind == "provide_info":
        headline = "Send the payer the information it asked for"
        steps.append("Read the payer's request on this row (status text/code) to see what is missing (records, COB info, accident details, attachment).")
        steps.append(f"Send it through {portal} (attachments) or the fax/address the payer gives, quoting payer claim # {pcn or '?'}; call Provider Services if the status text doesn't say what's needed.")
        d = _deadline_step(prio, "Respond")
        if d:
            steps.append(d)
        where = f"{portal} / Provider Services phone line"
    elif kind == "resolve_multiple":
        headline = "Pick the right claim out of the several the payer returned"
        steps.append("Match on payer claim #, billed amount and DOS using the 'other claims' on this row; add the payer claim # to your claim record and re-run.")
        steps.append("If two are the same visit, one is a duplicate (status 54/78): don't resubmit, use a replacement claim for any change.")
    elif kind == "fix_input":
        headline = "Fix the claim input and re-run"
        why = "; ".join(str(f.get("detail")) for f in res.get("flags") or [] if f.get("code") in {"INVALID_INPUT", "PAYER_UNRESOLVED"})
        steps.append("Fix: " + (why or res.get("root_cause") or "see the row's error") + ".")
        steps.append("Correct it in the review table (or your source file) and use Re-check edits, then Re-run unresolved.")
        who, where = "Whoever entered the claim", "The Claim Status review table / source spreadsheet"
    elif kind == "retry":
        headline = "Re-run this claim (the check itself failed)"
        steps.append(res.get("root_cause") or "The check failed.")
        steps.append("If the cause is the Stedi API key (401), ask an admin to update STEDI_API_KEY in Render; otherwise use Re-run unresolved in a few minutes.")
        who, where = "Billing team (an admin if the API key is the cause)", "This tool (Re-run unresolved); Render dashboard for the key"
    elif kind == "call_payer":
        headline = "Call the payer for a status" if "PAYER_NOT_SUPPORTED" not in flags else "Check status in the payer's portal or by phone (not available electronically)"
        steps.append(f"Check claim status in {portal} or call Provider Services with the patient account #, DOS and billed amount; ask what is holding the claim and when it will finalize.")
        steps.append("Write down the call reference number and the date they gave you; re-check that day.")
        d = _deadline_step(prio, "Follow up")
        if d:
            steps.append(d)
        where = f"{portal} / Provider Services phone line"
    elif kind == "post_payment":
        headline = "Post the payment from the ERA (no payer follow-up needed)"
        if era:
            steps.append("Done for you - 835 ERA pulled: " + " ".join(era["explanation"]))
            steps += _era_steps(era, res)
        else:
            steps += _get_era_steps(res, era_rec)
            steps.append("Post payment, contractual write-off and patient responsibility from the ERA.")
        where = "Practice-management system (payment posting)"
    elif kind == "bill_patient":
        headline = "Bill the patient for the balance (not a denial)"
        if era:
            steps.append("Done for you - 835 ERA pulled: " + " ".join(era["explanation"]))
        steps.append("Post the ERA, move the patient-responsibility amount to the patient and send a statement.")
        where = "Practice-management system (patient billing)"
    elif kind == "wait":
        headline = "No action yet - the claim is being processed"
        steps.append(f"Re-run this claim on {_fmt(_date(prio.get('due_by')))} (the payer is still processing it).")
        where = "This tool"
    else:
        headline = "No action needed"
        steps.append("Paid in full - post the payment.")
        where = "Practice-management system"

    # Secondary issues that still need a line of their own.
    if kind != "corrected_claim" and "PAYER_CLAIM_MISMATCH" in flags:
        steps.append(f"Update the claim record with the payer's current claim # {res.get('payer_claim_number') or '?'} (it differs from the one on file - usually a replacement or re-adjudication).")
    if kind == "corrected_claim" and "PAYER_CLAIM_MISMATCH" in flags:
        steps.append(f"Use the payer's current claim # {res.get('payer_claim_number') or '?'} as the original reference in box 22 (it differs from the one on file), and update your record.")
    if "BILLED_MISMATCH" in flags and kind != "none":
        steps.append("The payer's billed amount differs from your claim: compare line by line (a missing/rejected line or a split claim) before resubmitting anything.")
    if "SEE_REMITTANCE" in flags and kind in {"corrected_claim"} and not era:
        steps += _get_era_steps(res, era_rec)
    if "SEE_REMITTANCE" in flags and kind == "corrected_claim" and era:
        steps.append("ERA for this payment: " + " ".join(era["explanation"]))
    steps = list(dict.fromkeys(s for s in steps if s))
    return {"kind": kind, "headline": headline, "who": who, "where": where, "steps": steps}



# ------------------------------------------------------------------ run the actions, then plan + prioritize
MISMATCH_FLAGS = {"RELATIONSHIP_MISMATCH", "MEMBER_ID_MISMATCH", "NAME_MISMATCH", "DOB_MISMATCH"}
ERA_BUCKETS = {"denied", "partial", "finalized", "paid"}


async def _do_era(client: httpx.AsyncClient, res: dict[str, Any], data: dict[str, Any], ctx: ActionContext) -> tuple[dict[str, Any], dict[str, Any] | None]:
    rec: dict[str, Any] = {"key": "era", "title": "835 ERA (remittance) lookup"}
    if not ctx.era:
        return {**rec, "status": "skipped", "summary": "Automatic ERA lookup is turned off on this server (CLAIM_STATUS_AUTO_ERA=0)."}, None
    if ctx.auth_failed:
        return {**rec, "status": "failed", "summary": "Not run: Stedi rejected the API key earlier in this batch."}, None
    remit = _date(res.get("check_issue_date")) or _date(res.get("paid_date")) or _date(res.get("effective_date")) or _date(data.get("dos_from"))
    start = (remit or date.today()) - timedelta(days=ERA_SLACK_DAYS)
    try:
        await ctx.load_eras(client, start)
    except PermissionError:
        return {**rec, "status": "failed", "summary": "Stedi rejected the API key (401/403), so the ERA could not be retrieved. Fix STEDI_API_KEY and use Re-run unresolved."}, None
    if ctx.era_error:
        return {**rec, "status": "failed", "summary": f"Stedi couldn't list ERAs ({ctx.era_error}); ERA delivery may not be enabled for this Stedi account."}, None
    entry = ctx.find(res, data)
    if not entry and not ctx.era_error and not ctx.auth_failed:
        try:
            await ctx.load_eras(client, start, force=True)
        except PermissionError:
            return {**rec, "status": "failed", "summary": "Stedi rejected the API key (401/403), so the ERA could not be retrieved. Fix STEDI_API_KEY and use Re-run unresolved."}, None
        entry = ctx.find(res, data)
    if not entry:
        return {**rec, "status": "none", "summary": f"No matching 835 found among {len(ctx.entries)} ERA payment(s) Stedi has processed since {_fmt(start)}. "
                "ERA delivery may not be enrolled for this payer/TIN in Stedi, or the ERA hasn't arrived."}, None
    era = summarize_era(entry, res.get("billed_input") if res.get("billed_input") is not None else res.get("billed"), res.get("expected_amount"))
    return {**rec, "status": "done", "summary": " ".join(era["explanation"][:2])}, era


async def _do_nppes(client: httpx.AsyncClient, data: dict[str, Any], ctx: ActionContext) -> dict[str, Any] | None:
    npi = data.get("billing_npi") or data.get("rendering_npi")
    if not npi or not ctx.nppes:
        return None
    rec: dict[str, Any] = {"key": "nppes", "title": "Provider check (NPPES registry)"}
    try:
        from clients.nppes import lookup_nppes

        n = ctx.npi_cache.get(npi) or await lookup_nppes(client, npi)
        ctx.npi_cache[npi] = n
    except Exception as exc:
        return {**rec, "status": "failed", "summary": f"NPPES lookup failed ({exc.__class__.__name__}); verify the NPI at npiregistry.cms.hhs.gov."}
    if not n.get("found"):
        return {**rec, "status": "done", "summary": f"NPI {npi} is NOT in the NPPES registry - correct box 33a/24J before resubmitting."}
    active = "active" if n.get("active") is not False else "DEACTIVATED"
    return {**rec, "status": "done", "summary": f"NPI {npi} is {active} in NPPES, registered to {n.get('name') or 'an unnamed provider'}"
            + (f" ({(n.get('primary_taxonomy') or {}).get('desc')})" if (n.get("primary_taxonomy") or {}).get("desc") else "") + "."}


async def decorate(client: httpx.AsyncClient, res: dict[str, Any], row: dict[str, Any], *, today: date,
                   ctx: ActionContext | None, resp: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the automatic actions (when ctx is given), then add steps, next_action, corrections and priority to `res`."""
    data = row.get("data") or {}
    flags = _flag_codes(res)
    bucket = res.get("bucket")
    auto: list[dict[str, Any]] = []
    elig: dict[str, Any] | None = None
    era: dict[str, Any] | None = None
    if ctx is not None and bucket != "invalid":
        try:
            if (flags & MISMATCH_FLAGS) or bucket == "not_found":
                rec, elig = await run_eligibility(client, res, data, flags, resp, ctx)
                auto.append(rec)
            has_ref = bool(res.get("check_number") not in (None, "", "0") or res.get("payer_claim_number") or data.get("payer_claim_number"))
            if has_ref and (flags & {"SEE_REMITTANCE", "BILLED_MISMATCH", "PAYER_CLAIM_MISMATCH", "PARTIAL_PAYMENT", "UNDERPAID", "ZERO_PAY"} or bucket in {"denied", "partial"}
                            or (flags & MISMATCH_FLAGS and bucket in ERA_BUCKETS)):
                rec, era = await _do_era(client, res, data, ctx)
                auto.append(rec)
            if bucket in {"not_found", "rejected"}:
                rec = await _do_nppes(client, data, ctx)
                if rec:
                    auto.append(rec)
        except PermissionError:
            ctx.auth_failed = True
        except Exception as exc:  # an action must never take the claim result down with it
            log.warning("claim_status action failed: %s", exc.__class__.__name__)
            auto.append({"key": "actions", "title": "Automatic actions", "status": "failed", "summary": f"The automatic actions failed ({exc.__class__.__name__}); use the manual steps below."})
    if "PAYER_UNRESOLVED" in flags:
        detail = next((f.get("detail") for f in res.get("flags") or [] if f.get("code") == "PAYER_UNRESOLVED"), "")
        auto.append({"key": "payer_list", "title": "Payer list search", "status": "done" if "Several" in str(detail) else "failed",
                     "summary": ("Searched the Stedi payer list for the payer name. " + str(detail)).strip()})
    corrections = build_corrections(data, flags, elig, resp) if flags & MISMATCH_FLAGS else []
    kind = choose_kind(res, flags, era)
    prio = compute_priority(kind, res, data, era, today)
    plan = build_plan(kind, res, data, flags, era, auto, corrections, prio)
    res["auto_actions"] = auto
    if era:
        res["era"] = {k: v for k, v in era.items() if k != "transaction_id"}
    res["corrections"] = corrections
    res["steps"] = plan["steps"]
    res["next_action"] = {k: plan[k] for k in ("kind", "headline", "who", "where")}
    res["priority"] = prio
    return res


def auto_failed(res: dict[str, Any]) -> bool:
    return any(a.get("status") == "failed" for a in res.get("auto_actions") or [])


def mask_for_export(res: dict[str, Any]) -> list[str]:
    """Corrections as export-safe text (initials / last-4 / birth year only)."""
    return [f"{c['box']} {c['field']}: {c['claim_masked'] or 'current'} -> {c['payer_masked'] or c['payer']}" for c in res.get("corrections") or []]
