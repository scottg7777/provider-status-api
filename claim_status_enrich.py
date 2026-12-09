"""Look-up-and-fill for claim rows (Claim Status review step).

Principle: when data is missing and can be derived safely from public, non-patient sources, look it up and fill it in -
but every filled value is flagged for a person to confirm. Nothing here reads, invents or sends member/patient data and
nothing here calls an eligibility check.

- payer ID from the payer name (Stedi payer search + scoring of the candidates)
- billing / rendering provider NAME from the NPI (CMS NPPES)
- billing / rendering NPI from the provider name (CMS NPPES, only when exactly one registry entry matches the name)
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable

log = logging.getLogger("claim_status.enrich")

STATE_NAMES: dict[str, str] = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado", "CT": "connecticut",
    "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho", "IL": "illinois",
    "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana",
    "NE": "nebraska", "NV": "nevada", "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york",
    "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah",
    "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming",
}
NAME_TO_CODE = {v: k for k, v in STATE_NAMES.items()}
_MULTI = sorted((n for n in NAME_TO_CODE if " " in n), key=len, reverse=True)
ABBREVIATIONS = {"bcbs": "blue cross blue shield", "bc": "blue cross", "bs": "blue shield", "uhc": "united healthcare",
                 "hlth": "health", "ins": "insurance", "assn": "association", "amer": "american"}
STOP = {"of", "the", "inc", "llc", "co", "corp", "corporation", "company", "and", "a", "plan", "plans"}
# Words that mark a specialty / carve-out / government-program product. They count against a candidate unless the typed
# payer name contains them too.
SPECIALTY = {"carecentrix", "complete", "medicaid", "medicare", "dental", "vision", "behavioral", "pharmacy", "rx", "advantage",
             "community", "managed", "dual", "chip", "marketplace", "exchange", "federal", "fep", "medigap", "supplement",
             "supplemental", "wellness", "tricare", "ppo-only"}

MIN_BASE_SCORE = 0.60  # token overlap needed before a candidate counts as a reasonable match
MIN_GAP = 0.08  # best must beat the runner-up by this much


# ------------------------------------------------------------------ name normalization
def parse_payer_name(name: str | None) -> tuple[list[str], set[str]]:
    """Normalized significant tokens + the set of US state codes the name mentions.

    'BCBS MI', 'Blue Cross Blue Shield MI' and 'Blue Cross Blue Shield of Michigan' all become
    {blue, cross, shield, michigan} with state MI. State codes only count as a state when they end the
    name or follow 'of' (so a stray 'in' / 'or' in the middle of a name is left alone)."""
    s = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower().replace("&", " and "))
    raw = s.split()
    tokens: list[str] = []
    for tok in raw:
        tokens.extend(ABBREVIATIONS.get(tok, tok).split())
    text = " " + " ".join(tokens) + " "
    states: set[str] = set()
    for full in _MULTI:  # 'new york', 'north carolina' ...
        if f" {full} " in text:
            states.add(NAME_TO_CODE[full])
    out: list[str] = []
    n = len(raw)
    for i, tok in enumerate(raw):
        for t in ABBREVIATIONS.get(tok, tok).split():
            code = t.upper()
            is_code = code in STATE_NAMES and len(t) == 2 and (i == n - 1 or (i > 0 and raw[i - 1] == "of"))
            if is_code:
                states.add(code)
                out.extend(STATE_NAMES[code].split())
            else:
                if t in NAME_TO_CODE:
                    states.add(NAME_TO_CODE[t])
                out.append(t)
    return [t for t in out if t not in STOP], states


def expand_for_search(name: str | None) -> str:
    """'Blue Cross Blue Shield MI' -> 'blue cross blue shield michigan' (second query for the payer directory)."""
    toks, _ = parse_payer_name(name)
    return " ".join(toks)


def _candidate_names(c: dict[str, Any]) -> list[str]:
    names = [c.get("name")] + [n for n in (c.get("names") or [])]
    return [n for n in names if isinstance(n, str) and n.strip()]


def _cid(c: dict[str, Any]) -> str:
    return str(c.get("primary_payer_id") or c.get("stedi_payer_id") or "")


def score_candidate(query: str, cand: dict[str, Any], context_state: str | None = None) -> tuple[float, float, list[str]]:
    """(total score, base token-overlap F1, reasons). Higher is better; total is not capped so ties stay visible."""
    qt, qs = parse_payer_name(query)
    qset = set(qt)
    best_f1, best_states, best_tokens = 0.0, set(), set()
    for nm in _candidate_names(cand):
        ct, cs_ = parse_payer_name(nm)
        cset = set(ct)
        inter = len(qset & cset)
        if not inter:
            continue
        p, r = inter / len(cset), inter / len(qset)
        f1 = 2 * p * r / (p + r)
        if f1 > best_f1:
            best_f1, best_states, best_tokens = f1, cs_, cset
    reasons: list[str] = []
    score = best_f1
    if qs:
        if qs & best_states:
            score += 0.15
            reasons.append("state matches the payer name")
        elif best_states:
            score -= 0.30
            reasons.append("different state")
    elif context_state and best_states:
        if context_state in best_states:
            score += 0.10
            reasons.append("state matches the billing provider")
        else:
            score -= 0.05
    spec = (best_tokens & SPECIALTY) - qset
    if spec:
        score -= 0.20 * min(len(spec), 2)
        reasons.append("specialty/carve-out plan")
    return score, best_f1, reasons


def choose_payer(query: str, candidates: list[dict[str, Any]], context_state: str | None = None) -> dict[str, Any]:
    """Rank payer candidates for a (possibly state-suffixed) payer name.

    Returns {best, reasonable, alternates, scored}. 'reasonable' means the top candidate is safe to auto-fill
    (still flagged for confirmation): enough token overlap, a clear lead, and - when the typed name carries no state -
    a state-specific plan only if the billing provider's state agrees."""
    scored = []
    for c in candidates:
        if not _cid(c) or not c.get("name"):
            continue
        total, base, reasons = score_candidate(query, c, context_state)
        scored.append({"candidate": c, "id": _cid(c), "name": c["name"], "score": round(total, 3), "base": round(base, 3), "reasons": reasons})
    scored.sort(key=lambda s: (-s["score"], len(s["name"])))
    out: dict[str, Any] = {"best": None, "reasonable": False, "alternates": [], "scored": scored}
    if not scored:
        return out
    top = scored[0]
    out["best"] = top
    out["alternates"] = [{"id": s["id"], "name": s["name"]} for s in scored[1:6]]
    if top["base"] < MIN_BASE_SCORE or top["score"] < MIN_BASE_SCORE:
        return out
    if len(scored) > 1 and top["score"] - scored[1]["score"] < MIN_GAP:
        return out
    qt, qs = parse_payer_name(query)
    _, cstates = parse_payer_name(top["name"])
    if not qs and cstates and not (context_state and context_state in cstates):
        return out  # 'Blue Cross Blue Shield' alone: refuse to guess which state's plan
    out["reasonable"] = True
    return out


def same_name(a: str | None, b: str | None) -> bool:
    return re.sub(r"[^a-z0-9]", "", (a or "").lower()) == re.sub(r"[^a-z0-9]", "", (b or "").lower()) and bool(a)


# ------------------------------------------------------------------ provider names (NPPES)
_PERSON_NOISE = {"md", "do", "dds", "dmd", "phd", "psyd", "lcsw", "lpc", "lmft", "lmhc", "np", "pa", "pac", "rn", "dr", "jr", "sr", "ii", "iii",
                 "dpt", "ot", "otr", "slp", "ccc", "ms", "ma", "msw", "aprn", "fnp", "cnp", "pt", "lcpc", "lmsw", "lpcc", "bcba", "dc", "od"}


def _name_tokens(name: str | None, *, person: bool) -> list[str]:
    toks = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower().replace("&", " and ")).split()
    toks = [t for t in toks if t not in STOP and not (person and t in _PERSON_NOISE)]
    return toks


def provider_names_match(a: str | None, b: str | None, *, person: bool) -> bool:
    ta, tb = _name_tokens(a, person=person), _name_tokens(b, person=person)
    if not ta or not tb:
        return False
    if person:  # first + last must agree in either order; middle names/credentials ignored
        sa, sb = set(ta), set(tb)
        return (ta[0] in sb and ta[-1] in sb) or (tb[0] in sa and tb[-1] in sa)
    return set(ta) == set(tb)


def _person_query(name: str) -> str:
    """'Last, First' stays as typed (the NPPES search handles both orders); strip credentials."""
    return " ".join(t for t in re.split(r"\s+", name.strip()) if t.lower().strip(".,") not in _PERSON_NOISE)


async def lookup_npi(client, npi: str) -> dict[str, Any]:
    from clients.nppes import lookup_nppes

    return await lookup_nppes(client, npi)


async def search_provider_name(client, name: str, *, kind: str, state: str | None) -> list[dict[str, Any]]:
    from name_search import search_by_name

    res = await search_by_name(client, name, state=state, kind=kind, limit=8)
    return res.get("results") or []


# ------------------------------------------------------------------ row helpers
def _record(row: dict[str, Any], key: str, *, value: str | None, reason: str, confidence: int, alternates: list[dict[str, Any]] | None = None,
            source: str = "lookup", flagged: bool = True) -> None:
    """Flag a filled (or looked-up-but-unresolved) field on a row so the UI shows it yellow and requires confirmation."""
    alts = [{"id": str(a.get("id") or a.get("value") or ""), "name": str(a.get("name") or a.get("label") or "")} for a in (alternates or [])][:6]
    ocr = row.get("ocr")
    if ocr is not None:
        f = ocr.setdefault("fields", {}).setdefault(key, {})
        unchanged = bool(f.get("flagged")) == flagged and f.get("reason") == reason and key in (ocr.get("flagged") or []) == flagged
        f.update(confidence=confidence, flagged=flagged, reason=reason, source=source)
        if alts:
            f["alternates"] = alts
        else:
            f.pop("alternates", None)
        if flagged:
            if key not in ocr.setdefault("flagged", []):
                ocr["flagged"].append(key)
            if not unchanged:  # a new or different fill needs a fresh look; an unchanged one must not undo the biller's confirmation
                ocr["reviewed"] = [k for k in ocr.get("reviewed", []) if k != key]
                ocr["confirmed"] = False
        return
    if not flagged:
        return
    af = row.setdefault("autofill", {"fields": {}, "reviewed": [], "confirmed": False})
    prev = af["fields"].get(key)
    af["fields"][key] = {"value": value or "", "reason": reason, "confidence": confidence, "source": source, "alternates": alts}
    if not prev or prev.get("value") != (value or "") or prev.get("reason") != reason:
        af["reviewed"] = [k for k in af.get("reviewed", []) if k != key]
        af["confirmed"] = False


def _note(row: dict[str, Any], message: str) -> None:
    notes = row.setdefault("_notes", [])
    if message not in notes:
        notes.append(message)


def sanitize_autofill(raw: Any, data: dict[str, Any], keys: list[str]) -> dict[str, Any] | None:
    """Round-tripped autofill from the browser: keep only entries whose value still equals the cell (an edit drops the flag)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("fields"), dict):
        return None
    fields: dict[str, Any] = {}
    for k, v in raw["fields"].items():
        if k in keys and isinstance(v, dict) and str(v.get("value") or "") == str(data.get(k) or "") and (data.get(k) or v.get("alternates")):
            alts = [{"id": str(a.get("id") or "")[:60], "name": str(a.get("name") or "")[:160]} for a in (v.get("alternates") or []) if isinstance(a, dict)][:6]
            fields[k] = {"value": str(v.get("value") or "")[:200], "reason": str(v.get("reason") or "")[:300], "confidence": int(v.get("confidence") or 70) if str(v.get("confidence") or "70").isdigit() else 70,
                         "source": str(v.get("source") or "lookup")[:20], "alternates": alts}
    if not fields:
        return None
    reviewed = [str(x) for x in (raw.get("reviewed") or []) if isinstance(x, str) and x in fields][:40]
    return {"fields": fields, "reviewed": reviewed, "confirmed": raw.get("confirmed") is True}


def pending_autofill(row: dict[str, Any]) -> list[str]:
    """Autofilled fields on a non-scanned row that haven't been confirmed (scanned rows use the OCR confirm gate)."""
    af = row.get("autofill")
    if row.get("ocr") or not isinstance(af, dict) or not af.get("fields"):
        return []
    if af.get("confirmed"):
        return []
    return sorted(k for k, v in af["fields"].items() if v.get("value"))  # option-only entries (still blank) don't block sending


# ------------------------------------------------------------------ orchestration
async def enrich_rows(
    rows: list[dict[str, Any]],
    *,
    resolver,
    nppes_client,
    payers: bool,
    nppes: bool,
    validate: Callable[[dict[str, Any], int], dict[str, Any]],
    valid_npi: Callable[[str], str],
    norm_name: Callable[[str | None], str] = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower()),
) -> None:
    """Fill missing payer IDs / provider names / NPIs on validated rows ({row,data,errors,warnings[,ocr]}), in place.

    payers: resolve payer IDs through resolver (needs the payer directory: Stedi key or mock mode).
    nppes: use the public NPPES registry for provider name <-> NPI.
    Every fill is recorded with _record() so the review grid flags it; blanks that stay ambiguous are flagged with the options."""
    sem = asyncio.Semaphore(5)
    ctx_state: dict[int, str | None] = {}

    # ---- NPPES: prefetch each distinct NPI once
    records: dict[str, dict[str, Any]] = {}
    if nppes:
        wanted: set[str] = set()
        for r in rows:
            for role in ("billing", "rendering"):
                npi = (r["data"].get(f"{role}_npi") or "").strip()
                if npi and not r["data"].get(f"{role}_provider_name"):
                    wanted.add(npi)
                elif npi and role == "billing":
                    wanted.add(npi)  # state for the payer tie-break
        async def fetch(npi: str) -> None:
            async with sem:
                try:
                    records[npi] = await lookup_npi(nppes_client, npi)
                except Exception as exc:
                    log.info("npi lookup failed: %s", exc.__class__.__name__)
        await asyncio.gather(*(fetch(n) for n in wanted if _safe_npi(valid_npi, n)))

    for r in rows:
        data = r["data"]
        if nppes:
            for role, label, person in (("billing", "Billing", False), ("rendering", "Rendering", True)):
                npi_key, name_key = f"{role}_npi", f"{role}_provider_name"
                npi, name = (data.get(npi_key) or "").strip(), (data.get(name_key) or "").strip()
                rec = records.get(npi) if npi else None
                if rec and rec.get("found"):
                    if role == "billing":
                        ctx_state[id(r)] = _practice_state(rec)
                    nm = rec.get("name")
                    if nm and not name:
                        data[name_key] = nm
                        _record(r, name_key, value=nm, confidence=80, source="nppes",
                                reason=f"Filled in {nm} from the NPPES registry for {label.lower()} NPI {npi} – confirm")
                    elif nm and name and not provider_names_match(name, nm, person=person):
                        _note(r, f"{label} NPI {npi} is registered to {nm} in NPPES, not {name}. Check the NPI.")
                elif rec and not rec.get("error") and rec.get("found") is False:
                    _note(r, f"{label} NPI {npi} was not found in the NPPES registry. Check the NPI.")
                elif not npi and name:
                    state = ctx_state.get(id(r)) if role != "billing" else None
                    try:
                        async with sem:
                            found = await search_provider_name(nppes_client, _person_query(name) if person else name, kind="individual" if person else "organization", state=state)
                    except Exception as exc:
                        log.info("npi name search failed: %s", exc.__class__.__name__)
                        found = []
                    exact = [f for f in found if f.get("type") == ("individual" if person else "organization")
                             and provider_names_match(name, f.get("name"), person=person) and f.get("active", True)]
                    options = [{"id": f["npi"], "name": f"{f.get('name')} - NPI {f['npi']}"} for f in exact[:6]]
                    if len(exact) == 1:
                        data[npi_key] = exact[0]["npi"]
                        _record(r, npi_key, value=exact[0]["npi"], confidence=70, source="nppes",
                                reason=f"Filled in NPI {exact[0]['npi']} for {exact[0].get('name')} from the NPPES registry (only registry match for the name) – confirm")
                        if role == "billing":
                            ctx_state[id(r)] = _practice_state({"practice_addresses": [exact[0].get("practice_address") or {}]})
                    elif len(exact) > 1:
                        _record(r, npi_key, value=None, confidence=40, alternates=options, source="nppes",
                                reason=f"{len(exact)} NPPES entries match {label.lower()} provider name - enter the NPI", flagged=True)
                        _note(r, f"{label} NPI: {len(exact)} registry entries match '{name}'; enter the right NPI.")
                    else:
                        _note(r, f"{label} NPI is blank and no single NPPES entry matched '{name}'. Enter the NPI.")
    # ---- payer IDs
    if payers:
        todo = [r for r in rows if r["data"].get("payer_name") and not r["data"].get("payer_id")]

        async def one(r: dict[str, Any]) -> None:
            async with sem:
                try:
                    res = await resolver.resolve(r["data"]["payer_name"], "", fuzzy=True, context_state=ctx_state.get(id(r)))
                except Exception as exc:
                    log.info("payer lookup failed: %s", exc.__class__.__name__)
                    res = {"error": "lookup_failed"}
            _apply_payer(r, res, norm_name)

        await asyncio.gather(*(one(r) for r in todo))
    # ---- re-validate (fills can satisfy 'billing NPI required') and attach notes
    for r in rows:
        v = validate(r["data"], r["row"])
        r["data"], r["errors"] = v["data"], v["errors"]
        r["warnings"] = list(v["warnings"]) + r.pop("_notes", [])
        for key in list(r.get("autofill", {}).get("fields", {})):
            ent = r["autofill"]["fields"][key]
            if not r["data"].get(key) and not ent.get("alternates"):
                r["autofill"]["fields"].pop(key)
            elif r["data"].get(key) and ent.get("value") != r["data"][key]:
                r["autofill"]["fields"].pop(key)
        if r.get("autofill") is not None and not r["autofill"]["fields"]:
            r.pop("autofill")


def _safe_npi(valid_npi: Callable[[str], str], n: str) -> bool:
    try:
        valid_npi(n)
        return True
    except ValueError:
        return False


def _practice_state(rec: dict[str, Any]) -> str | None:
    for a in rec.get("practice_addresses") or []:
        st = (a.get("state") or "").strip().upper()
        if st in STATE_NAMES:
            return st
    return None


def _apply_payer(r: dict[str, Any], res: dict[str, Any], norm_name: Callable[[str | None], str]) -> None:
    name = r["data"]["payer_name"]
    err = res.get("error")
    alts = res.get("alternates") or [{"id": c["id"], "name": c["name"]} for c in (res.get("candidates") or [])]
    if err == "ambiguous":
        names = ", ".join(f"{c['name']} ({c['id']})" for c in alts[:4])
        _record(r, "payer_id", value=None, confidence=40, alternates=alts, source="payer_lookup", reason=f"Several payers match - choose one: {names}")
        if not r.get("ocr"):
            _note(r, "Payer ID: several payers match this payer name; choose one.")
    elif err == "lookup_failed" or (err and err != "not_found"):
        _record(r, "payer_id", value=None, confidence=30, source="payer_lookup", reason="Payer lookup is unavailable right now - enter the payer ID from the insurance card")
    elif err:
        _record(r, "payer_id", value=None, confidence=30, source="payer_lookup", reason="Payer not found in the payer list - enter the payer ID from the insurance card")
    elif res.get("payer_id"):
        r["data"]["payer_id"] = str(res["payer_id"])
        pname = res.get("name") or ""
        if res.get("auto_filled"):
            why = res.get("fill_reason") or "from the payer name"
            reason = f"Filled in {pname} ({res['payer_id']}) {why} – confirm"
            _record(r, "payer_id", value=r["data"]["payer_id"], confidence=70, alternates=alts, source="payer_lookup", reason=reason)
        elif norm_name(pname) == norm_name(name):
            if r.get("ocr"):
                _record(r, "payer_id", value=r["data"]["payer_id"], confidence=95, source="payer_lookup", reason="", flagged=False)
        else:
            _record(r, "payer_id", value=r["data"]["payer_id"], confidence=70, alternates=alts, source="payer_lookup",
                    reason=f"Filled in {pname} ({res['payer_id']}) from the payer name – confirm")
        if res.get("claim_status_support") == "NOT_SUPPORTED":
            note = "This payer does not support claim status"
            if r.get("ocr"):
                f = r["ocr"]["fields"].setdefault("payer_id", {"confidence": 100})
                f.update(flagged=True, reason=((f.get("reason") or "") + " " + note).strip())
                if "payer_id" not in r["ocr"].setdefault("flagged", []):
                    r["ocr"]["flagged"].append("payer_id")
            else:
                _note(r, "Payer ID: " + note)
