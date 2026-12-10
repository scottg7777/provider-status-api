"""Batch Real-Time Claim Status (276/277) via Stedi, with a root-cause engine.

Flow per claim row: resolve payer -> build the base request -> call Stedi (backoff on 429/5xx)
-> if not found, retry with exact DOS + billed amount, then with the billing TIN -> parse the
277 -> pick the matching claim -> classify (bucket, problem flags, root cause, next step).

PHI safety:
- Logs carry only batch id, row number, payer ID, attempt number and status codes.
- Results keep a masked member ID (last 4) and patient initials, never names or DOBs.
- Raw 277 payloads / X12 are never stored. Strings copied from responses are scrubbed of
  the row's member ID, names and DOBs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

import claim_status_actions as cs_actions
from clients import stedi as stedi_client

log = logging.getLogger("claim_status")

RULES_DIR = Path(__file__).resolve().parent / "claim_status_rules"
PENDING_AGED_DAYS = 45
UNDERPAID_TOLERANCE = 0.98  # paid below 98% of the expected amount is flagged
HTTP_MAX_RETRIES = 3
NOT_FOUND_CATEGORIES = {"D0", "A4"}
NOT_FOUND_STATUS = {"35"}
TRANSIENT_STATUS = {"484", "689"}
TRANSIENT_CATEGORIES = {"E1", "E2"}
NO_SUPPORT_STATUS = {"494", "667"}


def _load(name: str) -> dict[str, Any]:
    return json.loads((RULES_DIR / name).read_text(encoding="utf-8"))


RULES = _load("rules.json")
CATEGORY_CODES: dict[str, dict[str, Any]] = _load("x12_category_codes.json")["codes"]
STATUS_CODES: dict[str, dict[str, Any]] = _load("x12_status_codes.json")["codes"]
ENTITY_CODES: dict[str, str] = _load("entity_codes.json")["codes"]
BUCKETS: dict[str, dict[str, Any]] = RULES["buckets"]
CHECKS: dict[str, dict[str, Any]] = RULES["checks"]
REVIEW_FLAGS = {"SEE_REMITTANCE", "BILLED_MISMATCH", "PAYER_CLAIM_MISMATCH", "MULTIPLE_RESOLVED"}


# ------------------------------------------------------------------ helpers
def mask_member_id(member_id: str | None) -> str:
    member_id = (member_id or "").strip()
    if not member_id:
        return ""
    return "\u2022\u2022\u2022\u2022" + (member_id[-4:] if len(member_id) > 4 else "")


def initials(first: str | None, last: str | None) -> str:
    f = (first or "").strip()[:1].upper()
    l = (last or "").strip()[:1].upper()
    return f"{f}.{l}." if f or l else ""


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def _iso(value: str | None) -> date | None:
    if not value:
        return None
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(raw[:10] if "-" in raw else raw[:8], fmt).date()
        except ValueError:
            continue
    return None


def _money(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return round(float(str(value).replace(",", "").replace("$", "")), 2)
    except ValueError:
        return None


def category_description(code: str | None) -> str:
    return (CATEGORY_CODES.get(code or "") or {}).get("description", "") if code else ""


def status_description(code: str | None) -> str:
    desc = (STATUS_CODES.get(code or "") or {}).get("description", "") if code else ""
    return re.sub(r"\s*Usage:.*$", "", desc).strip()


def entity_description(code: str | None) -> str:
    return ENTITY_CODES.get(code or "", "") if code else ""


def make_scrubber(data: dict[str, Any]) -> Callable[[Any], Any]:
    """Return f(text) that redacts this row's member ID, names and DOBs from payer text."""
    secrets_: list[str] = []
    for key in ("member_id", "subscriber_first_name", "subscriber_last_name", "patient_first_name", "patient_last_name"):
        v = (data.get(key) or "").strip()
        if len(v) >= 2:
            secrets_.append(v)
    for key in ("subscriber_dob", "patient_dob"):
        d = _iso(data.get(key))
        if d:
            secrets_ += [d.isoformat(), _ymd(d), d.strftime("%m/%d/%Y")]
    patterns = [re.compile(re.escape(s), re.I) for s in sorted(set(secrets_), key=len, reverse=True)]

    def scrub(text: Any) -> Any:
        if not isinstance(text, str):
            return text
        for p in patterns:
            text = p.sub("[redacted]", text)
        return text

    return scrub


# ------------------------------------------------------------------ request building
ATTEMPT_LABELS = {1: "1 - base (NPI, DOS \u00b17d)", 2: "2 - exact DOS + billed amount", 3: "3 - billing TIN instead of NPI"}


def _encounter_window(data: dict[str, Any], today: date, exact: bool) -> dict[str, str]:
    dos_from = _iso(data["dos_from"]) or today
    dos_to = _iso(data.get("dos_to")) or dos_from
    if exact:
        begin, end = dos_from, dos_to
    else:
        begin, end = dos_from - timedelta(days=7), dos_to + timedelta(days=7)
    end = min(end, today)
    begin = min(begin, end)
    return {"beginningDateOfService": _ymd(begin), "endDateOfService": _ymd(end)}


def build_request(
    data: dict[str, Any],
    payer_id: str,
    attempt: int = 1,
    *,
    today: date | None = None,
    narrow: bool = False,
) -> dict[str, Any] | None:
    """Build the Stedi claim status request for one attempt. Returns None if the attempt doesn't apply.

    1 = base: billing NPI (else ETIN/TIN), subscriber (+dependent), DOS +/-7 days clamped to today.
    2 = exact DOS + submittedAmount (+ rendering NPI as ServiceProvider; + payer claim # when narrowing).
    3 = billing TIN instead of NPI, DOS +/-7 days. Skipped when there's no TIN or attempt 1 already used it.
    """
    today = today or date.today()
    npi = data.get("billing_npi") or ""
    tin = data.get("billing_tin") or ""
    etin = data.get("billing_etin") or ""
    if attempt == 3:
        if not tin or not (npi or etin):
            return None
        billing = {"providerType": "BillingProvider", "taxId": tin}
    elif npi:
        billing = {"providerType": "BillingProvider", "npi": npi}
    elif etin:
        billing = {"providerType": "BillingProvider", "etin": etin}
    elif tin:
        billing = {"providerType": "BillingProvider", "taxId": tin}
    else:
        return None
    providers = [billing]
    if attempt == 2 and data.get("rendering_npi") and data.get("rendering_npi") != npi:
        providers.append({"providerType": "ServiceProvider", "npi": data["rendering_npi"]})

    is_self = (data.get("patient_is_subscriber") or "Y") == "Y"
    subscriber: dict[str, Any] = {
        "memberId": data["member_id"],
        "firstName": data["subscriber_first_name"],
        "lastName": data["subscriber_last_name"],
    }
    sub_dob = _iso(data.get("subscriber_dob"))
    sub_gender = data.get("subscriber_gender") or ""
    if is_self:
        if sub_dob:
            subscriber["dateOfBirth"] = _ymd(sub_dob)
        if sub_gender in {"M", "F"}:
            subscriber["gender"] = sub_gender
    elif sub_dob and sub_gender in {"M", "F"}:
        # For dependents, subscriber DOB/gender are optional but must be sent together.
        subscriber["dateOfBirth"] = _ymd(sub_dob)
        subscriber["gender"] = sub_gender

    body: dict[str, Any] = {
        "tradingPartnerServiceId": str(payer_id),
        "providers": providers,
        "subscriber": subscriber,
        "encounter": _encounter_window(data, today, exact=(attempt == 2)),
    }
    if not is_self:
        dep: dict[str, Any] = {"firstName": data["patient_first_name"], "lastName": data["patient_last_name"]}
        dep_dob = _iso(data.get("patient_dob"))
        if dep_dob:
            dep["dateOfBirth"] = _ymd(dep_dob)
        if data.get("patient_gender") in {"M", "F"}:
            dep["gender"] = data["patient_gender"]
        body["dependent"] = dep
    if attempt == 2:
        if data.get("billed_amount"):
            body["encounter"]["submittedAmount"] = f"{float(data['billed_amount']):.2f}"
        if narrow and data.get("payer_claim_number"):
            body["encounter"]["tradingPartnerClaimNumber"] = data["payer_claim_number"]
    return body


# ------------------------------------------------------------------ response parsing
def _status_obj(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    cat = raw.get("statusCategoryCode") or raw.get("healthCareClaimStatusCategoryCode")
    code = raw.get("statusCode")
    ent = raw.get("entityCode") or raw.get("entityIdentifierCode")
    return {
        "category": cat,
        "category_description": category_description(cat) or raw.get("statusCategoryCodeValue") or "",
        "status_code": code,
        "status_description": status_description(code) or raw.get("statusCodeValue") or "",
        "entity_code": ent,
        "entity": entity_description(ent) or raw.get("entity") or "",
        "effective_date": raw.get("effectiveDate"),
    }


def parse_response(payload: dict[str, Any], scrub: Callable[[Any], Any] = lambda x: x) -> dict[str, Any]:
    """Normalize a Stedi 277 JSON response. Keeps response demographics only for cross-checks."""
    claims_out: list[dict[str, Any]] = []
    for item in payload.get("claims") or []:
        cs_raw = item.get("claimStatus")
        statuses = cs_raw if isinstance(cs_raw, list) else [cs_raw or {}]
        cs = statuses[0] if statuses else {}
        lines = []
        for sd in item.get("serviceDetails") or []:
            svc = sd.get("service") or {}
            st_list = sd.get("status") or []
            if isinstance(st_list, dict):
                st_list = [st_list]
            lines.append({
                "procedure": svc.get("procedureId"),
                "modifiers": svc.get("procedureModifiers") or [],
                "revenue_code": svc.get("revenueCode"),
                "billed": _money(svc.get("submittedAmount")),
                "paid": _money(svc.get("amountPaid")),
                "units": svc.get("submittedUnits"),
                "statuses": [_status_obj(s) for s in st_list],
            })
        claims_out.append({
            **_status_obj(cs),
            "additional_statuses": [_status_obj(s) for s in statuses[1:]],
            "billed": _money(cs.get("submittedAmount")),
            "paid": _money(cs.get("amountPaid")),
            "paid_date": cs.get("paidDate"),
            "check_issue_date": cs.get("checkIssueDate"),
            "check_number": cs.get("checkNumber"),
            "payer_claim_number": cs.get("tradingPartnerClaimNumber"),
            "patient_account_number": cs.get("patientAccountNumber"),
            "claim_service_date": cs.get("claimServiceDate"),
            "clearinghouse_claim_number": cs.get("clearingHouseClaimNumber"),
            "service_lines": lines,
        })
    err = payload.get("errorResponse") or {}
    errors = []
    for e in (err.get("errors") or []) + (payload.get("errors") or []):
        if not isinstance(e, dict):
            continue
        errors.append({
            "code": e.get("code"),
            "description": scrub(e.get("description")),
            "field": e.get("field"),
            "location": e.get("location"),
            "followup_action": scrub(e.get("followupAction")),
            # Only keep 'value' for STC status values (descriptions), never other echoed input.
            "value": scrub(e.get("value")) if e.get("field") == "STC" else None,
        })
    warnings = [{"code": w.get("code"), "description": scrub(w.get("description"))}
                for w in payload.get("warnings") or [] if isinstance(w, dict)]
    return {
        "claims": claims_out,
        "errors": errors,
        "warnings": warnings,
        "payer_name": (payload.get("payer") or {}).get("organizationName"),
        "stedi_id": payload.get("id"),
        # Transient: used for cross-checks, never persisted.
        "_subscriber": payload.get("subscriber") or {},
        "_dependent": payload.get("dependent") or {},
    }


def _error_codes(parsed: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    cats, codes, ents = set(), set(), set()
    for e in parsed.get("errors") or []:
        c = str(e.get("code") or "")
        if c in CATEGORY_CODES:
            cats.add(c)
        elif c in STATUS_CODES:
            codes.add(c)
        elif c in ENTITY_CODES:
            ents.add(c)
    return cats, codes, ents


def outcome(parsed: dict[str, Any]) -> str:
    """found | not_found | too_many | transient | unsupported | error"""
    cats, codes, _ = _error_codes(parsed)
    claim_cats = {c.get("category") for c in parsed["claims"]}
    claim_codes = {c.get("status_code") for c in parsed["claims"]}
    all_codes = codes | claim_codes
    if NO_SUPPORT_STATUS & all_codes:
        return "unsupported"
    if "485" in all_codes:
        return "too_many"
    real = [c for c in parsed["claims"] if c.get("category") not in NOT_FOUND_CATEGORIES
            and c.get("status_code") not in NOT_FOUND_STATUS and not (c.get("category") or "").startswith("E")]
    if real:
        return "found"
    if (TRANSIENT_STATUS & all_codes) or (TRANSIENT_CATEGORIES & (cats | claim_cats)):
        return "transient"
    if parsed["claims"] and all(c.get("category") in NOT_FOUND_CATEGORIES or c.get("status_code") in NOT_FOUND_STATUS for c in parsed["claims"]):
        return "not_found"
    if not parsed["claims"] and not parsed["errors"]:
        return "not_found"
    if cats & NOT_FOUND_CATEGORIES or all_codes & {"35", "33", "97", "562", "26", "125", "505", "158"}:
        return "not_found"
    return "error"


def choose_claim(claims: list[dict[str, Any]], data: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Pick the claim that best matches the row. Returns (claim, resolved_unambiguously)."""
    real = [c for c in claims if c.get("category") not in NOT_FOUND_CATEGORIES and c.get("status_code") not in NOT_FOUND_STATUS]
    pool = real or claims
    if not pool:
        return None, True
    if len(pool) == 1:
        return pool[0], True
    billed = _money(data.get("billed_amount"))
    dos_from, dos_to = _iso(data.get("dos_from")), _iso(data.get("dos_to")) or _iso(data.get("dos_from"))

    def score(c: dict[str, Any]) -> int:
        s = 0
        if data.get("payer_claim_number") and _norm(c.get("payer_claim_number")) == _norm(data["payer_claim_number"]):
            s += 8
        if data.get("patient_account_number") and _norm(c.get("patient_account_number")) == _norm(data["patient_account_number"]):
            s += 4
        if billed is not None and c.get("billed") is not None and abs(c["billed"] - billed) < 0.01:
            s += 2
        csd = str(c.get("claim_service_date") or "")
        d = _iso(csd.split("-")[0]) if csd else None
        if d and dos_from and dos_from <= d <= (dos_to or dos_from):
            s += 1
        return s

    ranked = sorted(pool, key=score, reverse=True)
    top, second = score(ranked[0]), score(ranked[1])
    return ranked[0], top >= 2 and top > second


# ------------------------------------------------------------------ root cause engine
def _rule_text(cat: str | None, code: str | None, ent: str | None) -> tuple[str, str]:
    cat_rule = RULES["categories"].get(cat or "") or {}
    code_rule = RULES["status_codes"].get(code or "") or {}
    who = RULES["entity_hints"].get(ent or "") or (entity_description(ent).lower() if ent else "")
    cause = cat_rule.get("cause") or (f"{cat}: {category_description(cat)}" if cat else "")
    if code_rule.get("cause"):
        cause = f"{cause} {code_rule['cause']}".strip()
    elif code and status_description(code):
        cause = f"{cause} Payer detail: {status_description(code)}".strip()
    if who:
        cause += f" (entity: {who})"
    action = code_rule.get("action") or cat_rule.get("action") or ""
    if code_rule.get("action") and cat_rule.get("action") and cat_rule.get("bucket") in {"rejected", "denied"}:
        action = f"{code_rule['action']} {cat_rule['action']}"
    return cause.strip(), action.strip()


def _bucket_for_category(cat: str | None) -> str:
    rule = RULES["categories"].get(cat or "")
    if rule:
        return rule["bucket"]
    prefix = (cat or "")[:1]
    return {"A": "acknowledged", "P": "pending", "F": "finalized", "R": "info_requested", "E": "error", "D": "not_found"}.get(prefix, "error")


def _names_match(a_first: str, a_last: str, b_first: str, b_last: str) -> bool:
    af, al, bf, bl = _norm(a_first), _norm(a_last), _norm(b_first), _norm(b_last)
    if not (bf or bl):
        return True
    last_ok = not bl or al == bl or al.startswith(bl) or bl.startswith(al)
    first_ok = not bf or af == bf or af.startswith(bf) or bf.startswith(af) or af[:1] == bf[:1] and min(len(af), len(bf)) <= 1
    return last_ok and first_ok


def cross_checks(data: dict[str, Any], parsed: dict[str, Any], claim: dict[str, Any] | None) -> list[dict[str, str]]:
    """Compare what the payer returned with what the claim says. Returns flag dicts (no PHI)."""
    flags: list[dict[str, str]] = []
    resp_sub = parsed.get("_subscriber") or {}
    resp_dep = parsed.get("_dependent") or {}
    is_self = (data.get("patient_is_subscriber") or "Y") == "Y"
    has_resp_dep = bool(resp_dep.get("firstName") or resp_dep.get("lastName"))

    if is_self and has_resp_dep:
        flags.append({"code": "RELATIONSHIP_MISMATCH", "detail": "Claim lists the patient as the insured (Self), but the payer has a different subscriber with the patient as a dependent."})
    elif not is_self and resp_sub and not has_resp_dep and _names_match(
            data.get("patient_first_name", ""), data.get("patient_last_name", ""), resp_sub.get("firstName", ""), resp_sub.get("lastName", "")):
        flags.append({"code": "RELATIONSHIP_MISMATCH", "detail": "Claim lists the patient as a dependent, but the payer returned the patient as the subscriber (Self)."})

    if resp_sub.get("firstName") or resp_sub.get("lastName"):
        # When the payer moved the patient to dependent, compare the patient to the payer's dependent instead.
        if is_self and has_resp_dep:
            if not _names_match(data.get("subscriber_first_name", ""), data.get("subscriber_last_name", ""), resp_dep.get("firstName", ""), resp_dep.get("lastName", "")):
                flags.append({"code": "NAME_MISMATCH", "detail": "Patient name differs from the payer's dependent record."})
        elif not _names_match(data.get("subscriber_first_name", ""), data.get("subscriber_last_name", ""), resp_sub.get("firstName", ""), resp_sub.get("lastName", "")):
            if not any(f["code"] == "RELATIONSHIP_MISMATCH" for f in flags):
                flags.append({"code": "NAME_MISMATCH", "detail": "Subscriber name differs from the payer's record."})
    if not is_self and has_resp_dep and not _names_match(data.get("patient_first_name", ""), data.get("patient_last_name", ""), resp_dep.get("firstName", ""), resp_dep.get("lastName", "")):
        flags.append({"code": "NAME_MISMATCH", "detail": "Dependent (patient) name differs from the payer's record."})

    for who, resp, key in (("Subscriber", resp_sub, "subscriber_dob"), ("Dependent", resp_dep, "patient_dob")):
        rd = _iso(resp.get("dateOfBirth"))
        mine = _iso(data.get(key)) if not (who == "Dependent" and is_self) else _iso(data.get("subscriber_dob"))
        if rd and mine and rd != mine:
            flags.append({"code": "DOB_MISMATCH", "detail": f"{who} date of birth differs from the payer's record."})
    rid = resp_sub.get("memberId")
    if rid and _norm(rid) != _norm(data.get("member_id")):
        flags.append({"code": "MEMBER_ID_MISMATCH", "detail": f"Payer returned member ID {mask_member_id(rid)} instead of {mask_member_id(data.get('member_id'))}."})

    if claim:
        billed_in = _money(data.get("billed_amount"))
        if billed_in is not None and claim.get("billed") not in (None, 0.0) and abs(claim["billed"] - billed_in) >= 0.01:
            flags.append({"code": "BILLED_MISMATCH", "detail": f"Payer shows billed {claim['billed']:.2f} vs {billed_in:.2f} on the claim."})
        if data.get("payer_claim_number") and claim.get("payer_claim_number") and _norm(claim["payer_claim_number"]) != _norm(data["payer_claim_number"]):
            flags.append({"code": "PAYER_CLAIM_MISMATCH", "detail": "Payer's current claim number differs from the one on file (replacement/corrected claim or re-adjudication)."})
    return flags


def analyze(data: dict[str, Any], parsed: dict[str, Any] | None, claim: dict[str, Any] | None, *,
            resolved: bool = True, other_count: int = 0, final_outcome: str = "found",
            today: date | None = None) -> dict[str, Any]:
    """Classify one claim: bucket, problem, flags, root cause, recommended action(s)."""
    today = today or date.today()
    flags: list[dict[str, str]] = []
    actions: list[str] = []
    cause = ""
    action = ""

    if final_outcome in {"not_found", "too_many"} or (claim is None and final_outcome == "found"):
        bucket = "not_found"
        chk = CHECKS["NOT_FOUND"]
        cause = chk["cause"]
        if parsed:
            cats, codes, ents = _error_codes(parsed)
            claim_codes = {c.get("status_code") for c in parsed.get("claims") or []} - {None}
            for code in sorted((codes | claim_codes) - NOT_FOUND_STATUS):
                rule_cause, rule_action = _rule_text(None, code, next(iter(ents), None))
                cause += f" Payer said: {status_description(code)} ({code})."
                if rule_action:
                    actions.append(rule_action)
        if final_outcome == "too_many":
            bucket = "multiple"
            cause = "Too many claims matched the search, even after narrowing (status 485)."
            actions.append(RULES["status_codes"]["485"]["action"])
        actions += chk["actions"]
        if (data.get("patient_is_subscriber") or "Y") == "Y":
            actions.insert(0, "Patient was sent as the subscriber (Self). If the patient is actually a dependent on someone else's policy, enter the policyholder as subscriber and re-run.")
        flags.append({"code": "NOT_FOUND" if bucket == "not_found" else "MULTIPLE_MATCHES", "detail": cause})
        action = actions[0]
        return _result(bucket, flags, cause, action, actions)

    if final_outcome in {"unsupported"}:
        chk = CHECKS["PAYER_NOT_SUPPORTED"]
        flags.append({"code": "PAYER_NOT_SUPPORTED", "detail": "Payer returned 494/667: real-time claim status not supported."})
        return _result("error", flags, chk["cause"].replace("Stedi's Payer Network shows this payer", "The payer says it"), chk["actions"][0], chk["actions"])

    if claim is None:
        # Errors without a usable claim.
        cats, codes, ents = _error_codes(parsed or {"errors": []})
        cat = next(iter(sorted(cats)), None)
        ent = next(iter(ents), None)
        parts_c, parts_a = [], []
        if cat:
            c, a = _rule_text(cat, None, ent)
            parts_c.append(c)
            parts_a.append(a)
        for code in sorted(codes):
            c, a = _rule_text(None, code, ent)
            parts_c.append(c)
            if a:
                parts_a.append(a)
        if not parts_c:
            parts_c.append(CHECKS["API_ERROR"]["cause"])
            parts_a += CHECKS["API_ERROR"]["actions"]
        flags.append({"code": "API_ERROR", "detail": "; ".join(f"{e.get('code')}" for e in (parsed or {}).get("errors") or []) or "no usable response"})
        return _result("error", flags, " ".join(parts_c), parts_a[0] if parts_a else "", parts_a)

    cat = claim.get("category")
    code = claim.get("status_code")
    ent = claim.get("entity_code")
    bucket = _bucket_for_category(cat)
    cause, action = _rule_text(cat, code, ent)
    if action:
        actions.append(action)
    paid = claim.get("paid") or 0.0
    billed = claim.get("billed") if claim.get("billed") is not None else _money(data.get("billed_amount"))
    lines = claim.get("service_lines") or []
    line_cats = [s.get("category") for ln in lines for s in ln.get("statuses") or []]
    denied_lines = [ln for ln in lines if any(s.get("category") in {"F2", "F4"} for s in ln.get("statuses") or []) or (ln.get("paid") == 0 and ln.get("billed"))]
    paid_lines = [ln for ln in lines if (ln.get("paid") or 0) > 0]
    finalized = (cat or "").startswith("F") or any((c or "").startswith("F") for c in line_cats)

    if (cat or "").startswith("F"):
        if paid <= 0 and cat == "F2":
            bucket = "denied"
        elif paid <= 0 and cat not in {"F3F", "F3N"}:
            bucket = "denied"
            chk = CHECKS["ZERO_PAY"]
            flags.append({"code": "ZERO_PAY", "detail": "Finalized with $0.00 paid."})
            cause = f"{chk['cause']} {cause}".strip()
            if code in {"6", "98"}:
                cause += " The payer indicates patient responsibility (deductible/balance due from subscriber)."
            actions = chk["actions"] + actions
        elif denied_lines and paid_lines:
            bucket = "partial"
            chk = CHECKS["PARTIAL_PAYMENT"]
            procs = ", ".join(sorted({str(ln.get("procedure") or "?") for ln in denied_lines}))
            flags.append({"code": "PARTIAL_PAYMENT", "detail": f"{len(denied_lines)} of {len(lines)} service line(s) denied or paid $0 ({procs})."})
            cause = f"{chk['cause']} Unpaid line(s): {procs}."
            actions = chk["actions"] + actions
        elif paid > 0 and cat in {"F0", "F1", "F3", "F3F", "F3N", "F2"}:
            if cat == "F2":
                bucket = "partial"
                flags.append({"code": "PARTIAL_PAYMENT", "detail": "Claim shows a denial category but some payment was made."})
            elif cat != "F3":
                bucket = "paid"
        expected = _money(data.get("expected_amount"))
        if expected and paid > 0 and paid < expected * UNDERPAID_TOLERANCE:
            bucket = "partial"
            chk = CHECKS["UNDERPAID"]
            flags.append({"code": "UNDERPAID", "detail": f"Paid {paid:.2f} vs expected {expected:.2f} (short {expected - paid:.2f})."})
            cause = f"{chk['cause']} {cause}".strip()
            actions = chk["actions"] + actions
    if code == "1" or any(s.get("status_code") == "1" for ln in lines for s in ln.get("statuses") or []):
        flags.append({"code": "SEE_REMITTANCE", "detail": "Payer says see the remittance advice (835 ERA)."
                      + (f" Check/EFT {claim.get('check_number')}." if claim.get("check_number") else "")})
        actions.append(CHECKS["SEE_REMITTANCE"]["actions"][0])
    if bucket == "pending":
        dos = _iso(data.get("dos_to")) or _iso(data.get("dos_from"))
        if dos and (today - dos).days > PENDING_AGED_DAYS:
            flags.append({"code": "PENDING_AGED", "detail": f"Still pending {(today - dos).days} days after the date of service."})
            actions.insert(0, CHECKS["PENDING_AGED"]["actions"][0])
    if not finalized and bucket == "finalized":
        bucket = "pending"

    xflags = cross_checks(data, parsed or {}, claim)
    lead: list[str] = []
    for f in xflags:
        flags.append(f)
        chk = CHECKS.get(f["code"]) or {}
        if f["code"] not in REVIEW_FLAGS:
            cause = f"{cause} {chk.get('title', f['code'])}: {f['detail']}".strip()
            lead += [a for a in chk.get("actions") or [] if a not in lead]
        else:
            actions += [a for a in chk.get("actions") or [] if a not in actions]
    if lead and bucket in {"paid", "finalized", "pending", "acknowledged"}:
        actions = lead + actions  # data fixes come first when the claim itself is fine
    else:
        actions = actions + lead
    if other_count:
        if resolved:
            flags.append({"code": "MULTIPLE_RESOLVED", "detail": f"Payer returned {other_count + 1} claims; matched this one by claim #, account # or amount."})
        else:
            bucket = "multiple" if bucket not in {"denied", "partial", "rejected", "info_requested"} else bucket
            flags.append({"code": "MULTIPLE_MATCHES", "detail": f"Payer returned {other_count + 1} claims and none clearly matches; showing the closest."})
            cause = f"{cause} {CHECKS['MULTIPLE_MATCHES']['cause']}".strip()
            actions = CHECKS["MULTIPLE_MATCHES"]["actions"] + actions
    actions = list(dict.fromkeys(a for a in actions if a))
    return _result(bucket, flags, cause, actions[0] if actions else action, actions)


# ------------------------------------------------------------------ plain-language wording for payer timeouts and our own auth failures
AUTH_FAILURE_TEXT = "Our connection to the claim status service needs attention; contact an admin."
TIMEOUT_FLAG_LABEL = "Payer system timed out"


def _payer_display(name: Any) -> str:
    text = str(name or "").strip()
    return text or "The payer"


def possessive(name: str) -> str:
    return name + ("'" if name.endswith("s") else "'s")


def timeout_wording(payer_name: Any) -> dict[str, str]:
    """Plain wording for a payer-unavailable / payer-timeout response (E1/E2/484/689 and similar)."""
    payer = _payer_display(payer_name)
    poss = possessive(payer)
    return {
        "root_cause": f"{poss} system timed out and didn't return a status.",
        "action": f"Check this claim by calling {payer} or using {poss} provider portal. You can also try 'Re-run this row' later.",
        "headline": f"Call or check the {payer} provider portal",
    }


def apply_plain_wording(res: dict[str, Any]) -> dict[str, Any]:
    """Rewrite stored payer-timeout / 401 wording in plain language (also fixes results saved before this change)."""
    if not isinstance(res, dict):
        return res
    flags = res.get("flags") or []
    codes = {f.get("code") for f in flags if isinstance(f, dict)}
    if "PAYER_UNAVAILABLE" in codes:
        w = timeout_wording(res.get("payer_name"))
        for f in flags:
            if f.get("code") == "PAYER_UNAVAILABLE":
                f["label"] = TIMEOUT_FLAG_LABEL
                f["detail"] = TIMEOUT_FLAG_LABEL + "."
        res["root_cause"] = w["root_cause"]
        res["recommended_action"] = w["action"]
        res["actions"] = [w["action"]]
        res["steps"] = [w["root_cause"], w["action"]]
        na = dict(res.get("next_action") or {})
        na.update({"headline": w["headline"], "who": "Billing team", "where": f"{_payer_display(res.get('payer_name'))} provider portal / Provider Services phone line"})
        res["next_action"] = na
    elif "API_ERROR" in codes and any("authentication failed" in str(f.get("detail", "")).lower() for f in flags if isinstance(f, dict)):
        for f in flags:
            if f.get("code") == "API_ERROR":
                f["label"] = "Connection problem"
        res["root_cause"] = AUTH_FAILURE_TEXT
        res["recommended_action"] = AUTH_FAILURE_TEXT
        res["actions"] = [AUTH_FAILURE_TEXT]
        res["steps"] = [AUTH_FAILURE_TEXT]
        na = dict(res.get("next_action") or {})
        na.update({"headline": "Ask an admin to check our claim status connection", "who": "Admin", "where": "Our claim status connection settings"})
        res["next_action"] = na
    return res


def _result(bucket: str, flags: list[dict[str, str]], cause: str, action: str, actions: list[str]) -> dict[str, Any]:
    problem = bool(BUCKETS.get(bucket, {}).get("problem")) or any(f["code"] not in REVIEW_FLAGS for f in flags
                                                                  if f["code"] not in {"SEE_REMITTANCE"})
    return {
        "bucket": bucket,
        "bucket_label": BUCKETS.get(bucket, {}).get("label", bucket),
        "problem": problem,
        "flags": flags,
        "root_cause": re.sub(r"\s+", " ", cause or "").strip(),
        "recommended_action": action or "",
        "actions": list(dict.fromkeys(a for a in actions if a)),
    }


# ------------------------------------------------------------------ payer resolution
class PayerResolver:
    """Resolve payer name/ID -> trading partner service ID, cached per run and on disk (non-PHI)."""

    def __init__(self, client: httpx.AsyncClient, *, mock: bool = False):
        self.client = client
        self.mock = mock
        self._cache: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def resolve(self, payer_name: str, payer_id: str, *, fuzzy: bool = False, context_state: str | None = None) -> dict[str, Any]:
        """fuzzy=True (review step only): when several payers match, score them and pick the best one if it is a clear lead
        ('auto_filled' + alternates). A batch run never uses fuzzy matching - it only sees IDs a person has confirmed."""
        key = f"{(payer_id or payer_name or '').strip()}|{int(fuzzy)}|{context_state or ''}"
        lock = self._locks.setdefault(key.lower(), asyncio.Lock())
        async with lock:
            if key.lower() in self._cache:
                return self._cache[key.lower()]
            result = await self._resolve(payer_name, payer_id, fuzzy=fuzzy, context_state=context_state)
            self._cache[key.lower()] = result
            return result

    async def _search(self, query: str) -> list[dict[str, Any]]:
        if self.mock:
            from claim_status_mock import mock_payer_search

            return mock_payer_search(query)
        from clients import stedi_public

        ck = f"claimstatus-payer-search:{query.strip().lower()}"
        cached = stedi_public.cache_get(ck)
        if isinstance(cached, list):
            return cached
        matches = await stedi_client.search_payers(self.client, query, limit=10)
        stedi_public.cache_put(ck, matches)
        return matches

    async def _resolve(self, payer_name: str, payer_id: str, *, fuzzy: bool = False, context_state: str | None = None) -> dict[str, Any]:
        from eligibility import pick_payer
        import claim_status_enrich as enrich

        out = {"payer_id": payer_id or None, "name": payer_name or None, "claim_status_support": None, "error": None, "candidates": []}
        query = payer_id or payer_name
        try:
            matches = await self._search(query)
        except Exception as exc:  # search is best-effort when an ID was given
            if payer_id:
                return out
            out["error"] = f"Payer search failed ({exc.__class__.__name__})"
            return out
        if fuzzy and not payer_id and payer_name:
            # Second query with state abbreviations spelled out ('... MI' -> '... michigan'); merge by payer ID.
            expanded = enrich.expand_for_search(payer_name)
            if expanded and expanded != " ".join(re.sub(r"[^a-z0-9 ]+", " ", payer_name.lower()).split()):
                try:
                    extra = await self._search(expanded)
                except Exception:
                    extra = []
                seen = {m.get("primary_payer_id") or m.get("stedi_payer_id") for m in matches}
                matches = list(matches) + [m for m in extra if (m.get("primary_payer_id") or m.get("stedi_payer_id")) not in seen]
        selected, candidates = pick_payer(query, matches)
        if selected is None and payer_id and payer_name:
            selected, candidates = pick_payer(payer_name, matches) if matches else (None, [])
        if selected is None and fuzzy and not payer_id and candidates:
            pick = enrich.choose_payer(payer_name, candidates, context_state)
            out["alternates"] = pick["alternates"] if pick["reasonable"] else [{"id": s["id"], "name": s["name"]} for s in pick["scored"][:6]]
            if pick["reasonable"]:
                selected = pick["best"]["candidate"]
                out["auto_filled"] = True
                out["score"] = pick["best"]["score"]
                out["fill_reason"] = ("from the payer name and the billing provider's state (" + context_state + ")"
                                      if context_state and "state matches the billing provider" in pick["best"]["reasons"] else "from the payer name")
        if selected is None:
            if payer_id:
                return out  # trust the explicit payer ID
            out["candidates"] = [{"id": c.get("primary_payer_id") or c.get("stedi_payer_id"), "name": c.get("name")} for c in candidates[:5]]
            out["error"] = "ambiguous" if candidates else "not_found"
            return out
        support = (selected.get("transaction_support") or {}).get("claimStatus")
        out["payer_id"] = payer_id or selected.get("primary_payer_id") or selected.get("stedi_payer_id")
        out["name"] = selected.get("name") or payer_name
        out["claim_status_support"] = support
        return out


# ------------------------------------------------------------------ one claim
async def _call_with_backoff(client: httpx.AsyncClient, body: dict[str, Any], *, mock: bool,
                             sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
    """POST with exponential backoff on 429/5xx/timeouts. Returns {'payload'} or {'http_error'}."""
    delay = 1.0
    for attempt in range(HTTP_MAX_RETRIES + 1):
        try:
            return {"payload": await stedi_client.claim_status_check(client, body, mock=mock)}
        except stedi_client.StediClaimStatusHTTPError as exc:
            retryable = exc.status_code == 429 or exc.status_code >= 500
            if not retryable or attempt == HTTP_MAX_RETRIES:
                return {"http_error": exc.status_code, "payload": exc.payload}
            wait = exc.retry_after if exc.retry_after else delay
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt == HTTP_MAX_RETRIES:
                return {"http_error": exc.__class__.__name__, "payload": {}}
            wait = delay
        await sleep(min(wait, 30.0) * (1 + random.random() * 0.25))
        delay *= 2
    return {"http_error": "exhausted", "payload": {}}


async def check_claim(client: httpx.AsyncClient, row: dict[str, Any], resolver: PayerResolver, *,
                      mock: bool = False, batch_id: str = "-", today: date | None = None,
                      sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                      actions: "cs_actions.ActionContext | None" = None) -> dict[str, Any]:
    """Check one validated row ({row, data, errors}). Returns a masked result dict plus the action plan and priority.

    When "actions" is given, the recommended actions that a data source can perform (eligibility, 835 ERA, NPPES)
    are run for this claim; without it only the manual steps and the priority are computed."""
    today = today or date.today()
    res = await _check_claim(client, row, resolver, mock=mock, batch_id=batch_id, today=today, sleep=sleep)
    resp = res.pop("_resp", None)
    try:
        await cs_actions.decorate(client, res, row, today=today, ctx=actions, resp=resp)
    except Exception as exc:  # the status result is the product; the plan is a bonus and must never break it
        log.warning("claim_status batch=%s row=%s plan_failed=%s", batch_id, row.get("row"), exc.__class__.__name__)
    return res


async def _check_claim(client: httpx.AsyncClient, row: dict[str, Any], resolver: PayerResolver, *,
                       mock: bool = False, batch_id: str = "-", today: date | None = None,
                       sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
    today = today or date.today()
    data = row["data"]
    base = _base_result(row)
    if row.get("errors"):
        return {**base, **_result("invalid", [{"code": "INVALID_INPUT", "detail": "; ".join(row["errors"])}],
                                  "The row has input errors, so it wasn't sent.", "Fix the input errors and re-run.", ["Fix the input errors and re-run."])}

    payer = await resolver.resolve(data.get("payer_name", ""), data.get("payer_id", ""))
    base["payer_id"] = payer.get("payer_id")
    base["payer_name"] = payer.get("name") or data.get("payer_name") or payer.get("payer_id")
    if payer.get("error"):
        chk = CHECKS["PAYER_UNRESOLVED"]
        detail = "Several payers match: " + ", ".join(f"{c['name']} ({c['id']})" for c in payer["candidates"]) if payer.get("candidates") else payer["error"]
        return {**base, **_result("error", [{"code": "PAYER_UNRESOLVED", "detail": detail}], chk["cause"], chk["actions"][0], chk["actions"])}
    if payer.get("claim_status_support") == "NOT_SUPPORTED":
        chk = CHECKS["PAYER_NOT_SUPPORTED"]
        return {**base, **_result("error", [{"code": "PAYER_NOT_SUPPORTED", "detail": "Payer Network: claimStatus NOT_SUPPORTED"}], chk["cause"], chk["actions"][0], chk["actions"])}

    scrub = make_scrubber(data)
    attempts: list[dict[str, Any]] = []
    parsed: dict[str, Any] | None = None
    final = "error"
    matched: int | None = None
    narrow = False
    for n in (1, 2, 3):
        body = build_request(data, payer["payer_id"], n, today=today, narrow=narrow)
        if body is None:
            continue
        call = await _call_with_backoff(client, body, mock=mock, sleep=sleep)
        if call.get("http_error") is not None and not (call.get("payload") or {}).get("errorResponse") and not (call.get("payload") or {}).get("claims"):
            msg = (call.get("payload") or {}).get("message")
            parsed = {"claims": [], "errors": [{"code": f"HTTP {call['http_error']}", "description": scrub(msg) if isinstance(msg, str) else None}], "warnings": []}
            attempts.append({"attempt": n, "label": ATTEMPT_LABELS[n], "outcome": "http_error", "http_status": call["http_error"]})
            log.info("claim_status batch=%s row=%s payer=%s attempt=%s http_error=%s", batch_id, row["row"], payer["payer_id"], n, call["http_error"])
            final = "error"
            break
        parsed = parse_response(call.get("payload") or {}, scrub)
        final = outcome(parsed)
        cats = sorted({c.get("category") or "" for c in parsed["claims"]} | _error_codes(parsed)[0])
        codes = sorted({c.get("status_code") or "" for c in parsed["claims"]} | _error_codes(parsed)[1])
        attempts.append({"attempt": n, "label": ATTEMPT_LABELS[n], "outcome": final, "categories": [c for c in cats if c], "status_codes": [c for c in codes if c]})
        log.info("claim_status batch=%s row=%s payer=%s attempt=%s outcome=%s categories=%s codes=%s",
                 batch_id, row["row"], payer["payer_id"], n, final, ",".join(c for c in cats if c), ",".join(c for c in codes if c))
        if final == "found":
            matched = n
            break
        if final == "too_many":
            narrow = True
            continue
        if final in {"not_found"}:
            continue
        break  # unsupported / transient / error: don't change the search, report it

    base["attempts"] = attempts
    base["matched_attempt"] = ATTEMPT_LABELS[matched] if matched else None
    if final == "transient":
        cats, codes, ents = _error_codes(parsed or {"errors": []})
        c, a = _rule_text(next(iter(sorted(cats)), None) or "E1", next(iter(sorted(codes)), None), None)
        w = timeout_wording(base.get("payer_name"))
        return {**base, **_result("error", [{"code": "PAYER_UNAVAILABLE", "label": TIMEOUT_FLAG_LABEL, "detail": TIMEOUT_FLAG_LABEL + "."}],
                                  w["root_cause"], w["action"], [w["action"]])}
    claim = None
    resolved = True
    others = 0
    if parsed and final == "found":
        claim, resolved = choose_claim(parsed["claims"], data)
        others = max(0, len([c for c in parsed["claims"] if c.get("category") not in NOT_FOUND_CATEGORIES]) - 1)
    analysis = analyze(data, parsed, claim, resolved=resolved, other_count=others, final_outcome=final, today=today)
    if claim:
        base.update(_claim_fields(claim))
        base["payer_name_response"] = parsed.get("payer_name")
        if others:
            base["other_claims"] = [_claim_summary(c) for c in parsed["claims"] if c is not claim]
    elif parsed and parsed.get("errors"):
        base["payer_errors"] = parsed["errors"]
        first = parsed["errors"][0]
        base["status_description"] = first.get("value") or first.get("description")
    if parsed and parsed.get("warnings"):
        base["warnings"] = parsed["warnings"]
    if parsed and parsed.get("stedi_id"):
        base["stedi_check_id"] = parsed["stedi_id"]
    out = {**base, **analysis}
    if parsed and (parsed.get("_subscriber") or parsed.get("_dependent")):
        out["_resp"] = {"subscriber": parsed.get("_subscriber") or {}, "dependent": parsed.get("_dependent") or {}}  # transient; popped by check_claim
    return out


def _base_result(row: dict[str, Any]) -> dict[str, Any]:
    d = row["data"]
    is_self = (d.get("patient_is_subscriber") or "Y") == "Y"
    return {
        "row": row["row"],
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "payer_id": d.get("payer_id") or None,
        "payer_name": d.get("payer_name") or None,
        "member_masked": mask_member_id(d.get("member_id")),
        "patient_initials": initials(d.get("subscriber_first_name"), d.get("subscriber_last_name")) if is_self
        else initials(d.get("patient_first_name"), d.get("patient_last_name")),
        "relationship": "Self" if is_self else "Dependent",
        "dos_from": d.get("dos_from"),
        "dos_to": d.get("dos_to"),
        "billed_input": _money(d.get("billed_amount")),
        "expected_amount": _money(d.get("expected_amount")),
        "patient_account_number": d.get("patient_account_number") or None,
        "payer_claim_number_input": d.get("payer_claim_number") or None,
        "category": None, "category_description": None, "status_code": None, "status_description": None,
        "entity_code": None, "entity": None, "effective_date": None,
        "billed": None, "paid": None, "paid_date": None, "check_issue_date": None, "check_number": None,
        "payer_claim_number": None, "claim_service_date": None, "service_lines": [],
        "attempts": [], "matched_attempt": None,
    }


def _claim_fields(c: dict[str, Any]) -> dict[str, Any]:
    keys = ("category", "category_description", "status_code", "status_description", "entity_code", "entity", "effective_date",
            "billed", "paid", "paid_date", "check_issue_date", "check_number", "payer_claim_number", "claim_service_date", "service_lines")
    out = {k: c.get(k) for k in keys}
    if c.get("patient_account_number"):
        out["patient_account_number_payer"] = c["patient_account_number"]
    return out


def _claim_summary(c: dict[str, Any]) -> dict[str, Any]:
    return {k: c.get(k) for k in ("category", "status_code", "status_description", "billed", "paid", "payer_claim_number", "claim_service_date", "effective_date")}


# ------------------------------------------------------------------ batch summary
def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    by_bucket: dict[str, dict[str, Any]] = {}
    by_payer: dict[str, dict[str, Any]] = {}
    tot = {"count": 0, "problems": 0, "billed": 0.0, "paid": 0.0, "open": 0.0}
    for r in results:
        b = r.get("bucket") or "invalid"
        billed = r.get("billed_input") if r.get("billed_input") is not None else (r.get("billed") or 0.0)
        billed = billed or 0.0
        paid = r.get("paid") or 0.0
        is_open = bool(BUCKETS.get(b, {}).get("open"))
        open_amt = max(billed - paid, 0.0) if is_open else 0.0
        if b in {"partial"} and r.get("expected_amount"):
            open_amt = max((r["expected_amount"] or 0) - paid, 0.0)
        for agg, key in ((by_bucket, b), (by_payer, r.get("payer_name") or r.get("payer_id") or "Unknown")):
            e = agg.setdefault(key, {"count": 0, "problems": 0, "billed": 0.0, "paid": 0.0, "open": 0.0})
            e["count"] += 1
            e["problems"] += 1 if r.get("problem") else 0
            e["billed"] += billed
            e["paid"] += paid
            e["open"] += open_amt
        tot["count"] += 1
        tot["problems"] += 1 if r.get("problem") else 0
        tot["billed"] += billed
        tot["paid"] += paid
        tot["open"] += open_amt
    rnd = lambda d: {k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()}
    tiers: dict[int, dict[str, Any]] = {}
    for r in results:
        pr = r.get("priority")
        if pr:
            t = tiers.setdefault(pr["tier"], {"tier": pr["tier"], "label": pr["label"], "count": 0, "at_risk": 0.0, "overdue": 0})
            t["count"] += 1
            t["at_risk"] = round(t["at_risk"] + (pr.get("at_risk") or 0.0), 2)
            t["overdue"] += 1 if pr.get("overdue") else 0
    buckets = [{"bucket": k, "label": BUCKETS.get(k, {}).get("label", k), **rnd(v)}
               for k, v in sorted(by_bucket.items(), key=lambda kv: BUCKETS.get(kv[0], {}).get("order", 99))]
    return {"totals": rnd(tot), "priorities": [tiers[k] for k in sorted(tiers)], "buckets": buckets, "payers": [{"payer": k, **rnd(v)} for k, v in sorted(by_payer.items())]}


def is_unresolved(result: dict[str, Any]) -> bool:
    return result.get("bucket") not in {"paid", "finalized"} or bool(result.get("problem")) or cs_actions.auto_failed(result)


async def run_rows(client: httpx.AsyncClient, rows: list[dict[str, Any]], *, mock: bool = False, batch_id: str = "-",
                   concurrency: int = 3, on_result: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
                   sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, today: date | None = None,
                   auto_actions: bool = True) -> list[dict[str, Any]]:
    """Check many rows with a concurrency limit. Auth failures stop the remaining rows."""
    if not mock and not stedi_client.is_configured():
        raise RuntimeError(stedi_client.NOT_CONFIGURED_MESSAGE)
    resolver = PayerResolver(client, mock=mock)
    actions = cs_actions.ActionContext(mock=mock) if auto_actions else None
    sem = asyncio.Semaphore(max(1, concurrency))
    auth_failed = asyncio.Event()

    async def one(row: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            if auth_failed.is_set():
                res = {**_base_result(row), **_result("error", [{"code": "API_ERROR", "detail": "Stedi authentication failed"}],
                                                      AUTH_FAILURE_TEXT, AUTH_FAILURE_TEXT, [AUTH_FAILURE_TEXT])}
            else:
                try:
                    res = await check_claim(client, row, resolver, mock=mock, batch_id=batch_id, sleep=sleep, today=today, actions=actions)
                except PermissionError:
                    auth_failed.set()
                    res = {**_base_result(row), **_result("error", [{"code": "API_ERROR", "detail": "Stedi authentication failed"}],
                                                          AUTH_FAILURE_TEXT, AUTH_FAILURE_TEXT, [AUTH_FAILURE_TEXT])}
                except Exception as exc:  # never let one row kill the batch; never log row data
                    log.warning("claim_status batch=%s row=%s unexpected=%s", batch_id, row.get("row"), exc.__class__.__name__)
                    res = {**_base_result(row), **_result("error", [{"code": "API_ERROR", "detail": exc.__class__.__name__}],
                                                          "Unexpected error while checking this claim.", "Re-run unresolved.", ["Re-run unresolved."])}
            if "priority" not in res:  # the fallback error results above skip check_claim
                try:
                    await cs_actions.decorate(client, res, row, today=today or date.today(), ctx=None)
                except Exception:
                    pass
            if on_result:
                maybe = on_result(res)
                if asyncio.iscoroutine(maybe):
                    await maybe
            return res

    return list(await asyncio.gather(*(one(r) for r in rows)))
