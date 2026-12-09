"""Payer profile check: Stedi payer identity, payer-vs-line-of-business, states,
coverage types, transaction support, plus BH / PT / dental carve-outs.

Source order: Stedi Payer Network API (when STEDI_API_KEY is set), otherwise
Stedi's public payer network pages. Carve-outs come from the curated, sourced
table in carveouts.py; an optional live check scans the payer's own website for
vendor mentions but never upgrades "unknown" to a fact.
No PHI is used and no eligibility transactions are sent.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

import carveouts
from clients import stedi as stedi_client
from clients import stedi_public

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "GU", "VI", "AS", "MP",
}

TX_LABELS = {
    "eligibilityCheck": "270/271 Eligibility",
    "claimStatus": "276/277 Claim Status",
    "professionalClaimSubmission": "837P Professional Claims",
    "institutionalClaimSubmission": "837I Institutional Claims",
    "dentalClaimSubmission": "837D Dental Claims",
    "claimPayment": "835 ERA",
    "coordinationOfBenefits": "Coordination of Benefits",
    "unsolicitedClaimAttachment": "275 Claim Attachments",
    "electronicFundsTransfer": "EFT",
}
PROGRAM_WORDS = {"medicaid", "medicare", "chip", "tenncare", "advantage", "supplement", "medigap", "marketplace"}
_SYNONYMS = [
    (r"\bbcbs\b", "blue cross blue shield"),
    (r"\bbluecross\b", "blue cross"),
    (r"\bblueshield\b", "blue shield"),
    (r"\bunited health ?care\b", "unitedhealthcare"),
    (r"\buhc\b", "unitedhealthcare"),
    (r"\bthe\b", ""),
    (r"\binc\b|\bllc\b|\bcompany\b|\bco\b", ""),
]


def canon(text: str | None) -> str:
    t = carveouts.norm(text)
    for pat, rep in _SYNONYMS:
        t = re.sub(pat, rep, t)
    return re.sub(r"\s+", " ", t).strip()


def _tokens(text: str | None) -> set[str]:
    return {t for t in canon(text).split() if t not in {"of", "and"}}


# ------------------------------------------------------------------ normalize
def normalize_payer(item: dict[str, Any]) -> dict[str, Any]:
    p = item.get("payer") if isinstance(item.get("payer"), dict) else item
    urls = p.get("urls") or {}
    enrollment = p.get("enrollment") or {}
    return {
        "stedi_payer_id": p.get("stediId") or p.get("stediPayerId"),
        "name": p.get("displayName") or p.get("name"),
        "concise_name": p.get("conciseName"),
        "primary_payer_id": p.get("primaryPayerId"),
        "aliases": list(p.get("aliases") or []),
        "other_names": list(p.get("names") or []),
        "programs": list(p.get("programs") or []),
        "operating_states": list(p.get("operatingStates") or []),
        "coverage_types": list(p.get("coverageTypes") or []),
        "transaction_support": dict(p.get("transactionSupport") or {}),
        "enrollment_processes": dict(enrollment.get("transactionEnrollmentProcesses") or {}),
        "ptan_required": enrollment.get("ptanRequired"),
        "website": urls.get("website") if isinstance(urls, dict) else None,
        "score": item.get("score"),
    }


def _host(url: str | None) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower()
    except Exception:
        return ""


def _root_domain(host: str) -> str:
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _is_root_host(host: str) -> bool:
    return host == _root_domain(host) or host == "www." + _root_domain(host)


# ------------------------------------------------------------------ matching
def _exact_hits(query: str, payer: dict[str, Any]) -> dict[str, Any]:
    q = canon(query)
    q_raw = query.strip().upper()
    return {
        "display": q in {canon(payer["name"]), canon(payer.get("concise_name"))},
        "id": q_raw in {a.upper() for a in payer["aliases"]} or q_raw == (payer.get("primary_payer_id") or "").upper()
        or q_raw == (payer.get("stedi_payer_id") or "").upper(),
        "other_name": next((n for n in payer["other_names"] if canon(n) == q), None),
    }


def _state_ok(payer: dict[str, Any], state: str | None) -> bool | None:
    states = payer["operating_states"]
    if not state:
        return None
    if not states:
        return None
    return state in states or "NATIONAL" in states


def pick_best(query: str, candidates: list[dict[str, Any]], state: str | None) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Return (payer, match_type, hits). match_type: display_name | payer_id | other_name | closest | none."""
    if not candidates:
        return None, "none", {}

    def rank(p: dict[str, Any]) -> tuple:
        ok = _state_ok(p, state)
        return (0 if ok is False else 1, p.get("score") or 0)

    for mtype, key in (("display_name", "display"), ("payer_id", "id"), ("other_name", "other_name")):
        hits = [p for p in candidates if _exact_hits(query, p)[key]]
        if hits:
            best = sorted(hits, key=rank, reverse=True)[0]
            return best, mtype, _exact_hits(query, best)
    q_tokens = _tokens(query)
    scored = []
    for p in candidates:
        overlap = len(q_tokens & _tokens(p["name"])) / max(1, len(q_tokens))
        name_overlap = max((len(q_tokens & _tokens(n)) / max(1, len(q_tokens)) for n in p["other_names"]), default=0)
        scored.append(((0 if _state_ok(p, state) is False else 1), max(overlap, name_overlap), p.get("score") or 0, p))
    scored.sort(key=lambda r: r[:3], reverse=True)
    best = scored[0][3]
    if scored[0][1] == 0:
        return best, "weak", {}
    return best, "closest", {}


def find_parent(payer: dict[str, Any], candidates: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Detect when the matched Stedi payer is a product line of a broader payer."""
    curated = PARENT_ORGS_MATCH(payer["name"], query)
    host = _host(payer.get("website"))
    root = _root_domain(host) if host else ""
    my_tokens = _tokens(payer["name"])
    best = None
    for cand in candidates:
        if cand["stedi_payer_id"] == payer["stedi_payer_id"] or not root:
            continue
        c_host = _host(cand.get("website"))
        if not c_host or _root_domain(c_host) != root or not _is_root_host(c_host):
            continue
        c_tokens = _tokens(cand["name"])
        subdomain = host != c_host and not _is_root_host(host)
        contained = c_tokens < my_tokens
        if not (subdomain or contained):
            continue
        if best is None or len(c_tokens) < len(_tokens(best["name"])):
            best = cand
    if curated:
        cand = best if best and canon(best["name"]) == canon(curated["parent"]) else None
        return {
            "name": curated["parent"],
            "stedi_payer_id": cand["stedi_payer_id"] if cand else curated.get("parent_stedi_id"),
            "primary_payer_id": cand["primary_payer_id"] if cand else curated.get("parent_primary_id"),
            "evidence": [curated["evidence"]] + ([f"Same web domain ({root}) as {best['name']} in Stedi"] if best else []),
            "source_urls": [curated["url"]],
        }
    if best:
        why = (f"website {host} is a subdomain of {_host(best['website'])}" if host != _host(best.get("website"))
               else f"shares website {host} and its name extends '{best['name']}'")
        return {
            "name": best["name"], "stedi_payer_id": best["stedi_payer_id"], "primary_payer_id": best["primary_payer_id"],
            "evidence": [f"Stedi: {why}"], "source_urls": [stedi_public.payer_url(best["stedi_payer_id"])],
        }
    return None


PARENT_ORGS = [
    {"pattern": r"\bbluecare\b|\btenncare ?select\b", "parent": "BlueCross BlueShield of Tennessee",
     "parent_stedi_id": "EZKYS", "parent_primary_id": "SB890",
     "evidence": "BlueCare Tennessee (Volunteer State Health Plan) is a wholly owned subsidiary of BlueCross BlueShield of Tennessee (BlueCare Provider Administration Manual)",
     "url": "https://www.bcbst.com/providers/manuals/BCT_PAM.pdf"},
    {"pattern": r"\bunitedhealthcare community plan\b", "parent": "UnitedHealthcare",
     "parent_stedi_id": "KMQTZ", "parent_primary_id": "87726",
     "evidence": "UnitedHealthcare Community Plan is UnitedHealthcare's Medicaid line of business (UHCprovider.com)",
     "url": "https://www.uhcprovider.com/en/health-plans-by-state/tennessee-health-plans/tn-comm-plan-home.html"},
]


def PARENT_ORGS_MATCH(name: str | None, query: str | None) -> dict[str, Any] | None:  # noqa: N802
    for text in (canon(name), canon(query)):
        for row in PARENT_ORGS:
            if text and re.search(row["pattern"], text):
                if canon(row["parent"]) == canon(name):
                    return None
                return row
    return None


def classify(query: str, payer: dict[str, Any] | None, match_type: str, hits: dict[str, Any],
             candidates: list[dict[str, Any]]) -> dict[str, Any]:
    if payer is None:
        return {"kind": "not_found", "plain": f"'{query}' was not found in the Stedi Payer Network."}
    also_under = []
    q = canon(query)
    for c in candidates:
        if c["stedi_payer_id"] != payer["stedi_payer_id"] and any(canon(n) == q for n in c["other_names"]):
            also_under.append({"name": c["name"], "stedi_payer_id": c["stedi_payer_id"], "primary_payer_id": c["primary_payer_id"]})
    parent = find_parent(payer, candidates, query)
    base = {"matched_on": match_type, "has_own_payer_id": True, "also_listed_under": also_under, "parent": parent}
    pid = payer.get("primary_payer_id")
    if match_type == "other_name":
        listed = hits.get("other_name")
        return {**base, "kind": "other_name_ambiguous" if also_under else "other_name", "has_own_payer_id": False,
                "listed_as": listed,
                "parent": parent or {"name": payer["name"], "stedi_payer_id": payer["stedi_payer_id"], "primary_payer_id": pid,
                                     "evidence": [f"Stedi lists '{listed}' as another name of {payer['name']}"],
                                     "source_urls": [stedi_public.payer_url(payer["stedi_payer_id"])]},
                "plain": f"'{query}' does not have its own payer ID in Stedi. Stedi lists it as another name of {payer['name']} "
                         f"(it may be a plan, network, brand or corporate name), so transactions route to {payer['name']} (payer ID {pid})."
                         + (f" Caution: the same name is also listed under {', '.join(a['name'] + ' (' + str(a['primary_payer_id']) + ')' for a in also_under)}"
                            f", so confirm which one is on the member's card." if also_under else "")}
    if parent:
        return {**base, "kind": "line_of_business",
                "plain": f"'{query}' matches {payer['name']}, a line of business of {parent['name']}. Stedi gives it its own payer ID "
                         f"({pid}), so use that ID for its claims and eligibility, not the parent's"
                         + (f" ({parent.get('primary_payer_id')})." if parent.get("primary_payer_id") else ".")}
    if match_type in {"display_name", "payer_id"}:
        return {**base, "kind": "payer",
                "plain": f"{payer['name']} is a payer in its own right in Stedi (payer ID {pid})."
                         + (f" '{query}' is also listed as another name under {', '.join(a['name'] for a in also_under)}." if also_under else "")}
    return {**base, "kind": "closest_match" if match_type == "closest" else "weak_match",
            "plain": f"No exact Stedi match for '{query}'. The closest payer is {payer['name']} (payer ID {pid}); confirm it is the "
                     f"same organization before relying on it."}


# ------------------------------------------------------------------ summaries
def states_summary(payer: dict[str, Any], state: str | None) -> dict[str, Any]:
    states = payer["operating_states"]
    national = "NATIONAL" in states
    covered = None
    if state and states:
        covered = state in states or national
    if not states:
        plain = "Stedi does not list operating states for this payer."
    elif national:
        extra = [s for s in states if s != "NATIONAL"]
        plain = "Operates nationally" + (f" (also lists {', '.join(extra)})" if extra else "") + "."
    else:
        plain = f"Operates in {', '.join(states)}."
    if state:
        plain += {True: f" {state} is covered.", False: f" {state} is NOT in Stedi's list.", None: f" {state}: not confirmed by Stedi."}[covered]
    return {"listed": states, "national": national, "requested_state": state, "requested_state_covered": covered, "plain": plain}


def coverage_summary(payer: dict[str, Any]) -> dict[str, Any]:
    types = payer["coverage_types"]
    return {
        "types": types,
        "medical": "medical" in types,
        "dental": "dental" in types,
        "vision": "vision" in types,
        "behavioral_health": "not broken out by Stedi (falls under medical)" if "medical" in types else "not listed",
        "physical_therapy": "not broken out by Stedi (falls under medical)" if "medical" in types else "not listed",
        "programs": payer["programs"],
        "note": "Stedi only tags coverage as medical, dental or vision. Behavioral health and PT sit under medical; see carve_outs for who manages them.",
    }


def transactions_summary(payer: dict[str, Any]) -> dict[str, Any]:
    support = payer["transaction_support"]
    rows = []
    for code, label in TX_LABELS.items():
        if code not in support:
            continue
        status = support[code]
        proc = payer["enrollment_processes"].get({"professionalClaimSubmission": "professionalClaim",
                                                 "institutionalClaimSubmission": "institutionalClaim"}.get(code, code)) or {}
        rows.append({"code": code, "label": label, "status": status,
                     "enrollment_type": proc.get("type"), "enrollment_timeframe": proc.get("timeframe")})
    needs = [r["label"] for r in rows if r["status"] == "ENROLLMENT_REQUIRED"]
    ok = [r["label"] for r in rows if r["status"] == "SUPPORTED"]
    no = [r["label"] for r in rows if r["status"] == "NOT_SUPPORTED"]
    return {"rows": rows, "supported_no_enrollment": ok, "enrollment_required": needs, "not_supported": no,
            "ptan_required": payer.get("ptan_required")}


# ------------------------------------------------------------------ live check
_LINK_RE = re.compile(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")


async def live_vendor_check(client: httpx.AsyncClient, website: str | None, categories: list[str]) -> dict[str, Any]:
    """Scan the payer's own public site (homepage + up to 2 provider/BH pages) for vendor names.

    Results are indicators only (confidence low). They never change a status to yes/no.
    """
    if not website:
        return {"ran": False, "reason": "Stedi has no website for this payer."}
    key = f"live:{website}"
    cached = stedi_public.cache_get(key)
    pages: list[dict[str, str]] = cached or []
    if cached is None:
        root = _root_domain(_host(website))
        try:
            resp = await stedi_public.polite_get(client, website)
            html = resp.text[:2_000_000] if resp.status_code == 200 else ""
        except Exception as exc:
            return {"ran": True, "error": f"Could not fetch {website}: {exc.__class__.__name__}", "indicators": []}
        pages.append({"url": str(resp.url), "text": _TAG_RE.sub(" ", html)})
        links = []
        for href, label in _LINK_RE.findall(html):
            text = (_TAG_RE.sub(" ", label) + " " + href).lower()
            if re.search(r"behavioral|mental health|provider|physical therapy|dental", text):
                url = urljoin(str(resp.url), href)
                if _root_domain(_host(url)) == root and url not in links:
                    links.append(url)
        for url in links[:2]:
            try:
                r = await stedi_public.polite_get(client, url)
                if r.status_code == 200:
                    pages.append({"url": str(r.url), "text": _TAG_RE.sub(" ", r.text[:2_000_000])})
            except Exception:
                continue
        pages = [{"url": p["url"], "text": re.sub(r"\s+", " ", p["text"])[:400_000]} for p in pages]
        stedi_public.cache_put(key, pages)
    indicators = []
    for cat in categories:
        for vendor in carveouts.KNOWN_VENDORS.get(cat, []):
            pat = re.compile(r"\b" + re.escape(vendor) + r"\b", re.I if len(vendor) > 4 else 0)
            for page in pages:
                m = pat.search(page["text"])
                if m:
                    s = max(0, m.start() - 120)
                    indicators.append({"category": cat, "vendor": vendor, "url": page["url"],
                                       "snippet": page["text"][s:m.end() + 120].strip()})
                    break
    return {"ran": True, "pages_checked": [p["url"] for p in pages], "indicators": indicators, "confidence": "low",
            "note": "Vendor names found on the payer's site are leads only, not confirmation of a carve-out."}


# ------------------------------------------------------------------ orchestration
async def _search(client: httpx.AsyncClient, name: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if stedi_client.is_configured():
        try:
            raw = await stedi_client.search_payers_raw(client, name, limit=15)
            return [normalize_payer(i) for i in raw], {"type": "stedi_api", "label": "Stedi Payer Network API",
                                                         "url": "https://payers.us.stedi.com/2024-04-01/payers/search"}
        except Exception as exc:  # fall back to public pages; never echo the key
            fallback_reason = f"Stedi API search failed ({exc.__class__.__name__}); used public payer pages."
        raw = await stedi_public.public_search(client, name)
        return [normalize_payer(i) for i in raw], {"type": "stedi_public", "label": "Stedi public payer network pages",
                                                     "url": stedi_public.search_url(name), "note": fallback_reason}
    raw = await stedi_public.public_search(client, name)
    return [normalize_payer(i) for i in raw], {"type": "stedi_public", "label": "Stedi public payer network pages (no API key set)",
                                                 "url": stedi_public.search_url(name)}


async def payer_profile(client: httpx.AsyncClient, name: str, state: str | None = None, *, live: bool = False) -> dict[str, Any]:
    name = (name or "").strip()
    state = (state or "").strip().upper() or None
    if state and state not in US_STATES:
        raise ValueError("state must be a 2-letter US state code")
    try:
        candidates, source = await _search(client, name)
    except Exception as exc:
        return {"query": {"name": name, "state": state}, "error": f"Stedi payer search failed: {exc.__class__.__name__}",
                "checked_at": datetime.now(timezone.utc).isoformat()}
    payer, match_type, hits = pick_best(name, candidates, state)
    relationship = classify(name, payer, match_type, hits, candidates)
    result: dict[str, Any] = {
        "query": {"name": name, "state": state, "live": live},
        "source": source,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "relationship": relationship,
        "payer": None,
        "other_candidates": [
            {"name": c["name"], "stedi_payer_id": c["stedi_payer_id"], "primary_payer_id": c["primary_payer_id"],
             "operating_states": c["operating_states"], "programs": c["programs"]}
            for c in candidates if not payer or c["stedi_payer_id"] != payer["stedi_payer_id"]
        ][:8],
    }
    if not payer:
        result["carve_outs"] = carveouts.lookup_carveouts(None, state)
        return result
    result["payer"] = {
        "name": payer["name"], "stedi_payer_id": payer["stedi_payer_id"], "primary_payer_id": payer["primary_payer_id"],
        "aliases": payer["aliases"], "other_names": payer["other_names"], "programs": payer["programs"],
        "website": payer["website"], "stedi_page": stedi_public.payer_url(payer["stedi_payer_id"]),
    }
    result["states"] = states_summary(payer, state)
    result["coverage"] = coverage_summary(payer)
    result["transactions"] = transactions_summary(payer)
    parent = relationship.get("parent") or {}
    family = (carveouts.family_for(payer["name"], name, stedi_id=payer["stedi_payer_id"]))
    carve = carveouts.lookup_carveouts(family, state)
    result["carve_out_family"] = family["label"] if family else None
    if not family and parent:
        pfam = carveouts.family_for(parent.get("name"), stedi_id=parent.get("stedi_payer_id"))
        if pfam:
            result["carve_out_family"] = f"{pfam['label']} (parent; this line of business may differ)"
            carve = carveouts.lookup_carveouts(pfam, state)
            for v in carve.values():
                if v["status"] != "unknown":
                    v["confidence"] = "low"
                    v["notes"].insert(0, "Inherited from the parent payer; the line of business may use a different vendor.")
    result["carve_outs"] = carve
    if live:
        unknown = [c for c, v in carve.items() if v["status"] == "unknown"]
        result["live_check"] = await live_vendor_check(client, payer["website"], unknown) if unknown else {
            "ran": False, "reason": "All categories already have curated sources."}
    return result
