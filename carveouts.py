"""Curated, sourced reference table of benefit-manager carve-outs.

Covers behavioral health (BH), physical/occupational therapy (PT) and dental.
Every row cites public sources and a last-verified date. Anything not in the
table is reported as "unknown" -- never guessed.

status values:
  yes      -- the category is managed by a separate company / sister company
              with its own network or credentialing (a true carve-out)
  partial  -- a vendor manages part of it (e.g. utilization review only) while
              the payer keeps the network contract
  no       -- the payer manages the category in-house (no carve-out vendor)
  unknown  -- no curated source for this payer/state
"""

from __future__ import annotations

import re
from typing import Any

LAST_VERIFIED = "2026-11-30"

CATEGORIES = {
    "behavioral_health": "Behavioral health",
    "physical_therapy": "PT / OT",
    "dental": "Dental",
}

SELF_FUNDED_NOTE = (
    "Self-funded (ASO) employer groups can carve benefits out to a different vendor than the "
    "payer's default. Always confirm on the member's ID card or with an eligibility check."
)

# Payer families: how a Stedi payer (or a queried name) maps onto the table.
# Order matters -- more specific families first.
FAMILIES: list[dict[str, Any]] = [
    {"id": "bluecare_tn", "label": "BlueCare Tennessee / TennCareSelect (TennCare Medicaid)",
     "stedi_ids": ["FTZUM"], "patterns": [r"\bbluecare\b", r"\btenncare ?select\b"]},
    {"id": "uhc_cp_tn", "label": "UnitedHealthcare Community Plan of Tennessee (TennCare)",
     "stedi_ids": ["YDWFY"], "patterns": [r"\bunited ?health ?care community plan (of )?(tennessee|tn)\b"]},
    {"id": "wellpoint_tn", "label": "Wellpoint Tennessee (TennCare)",
     "stedi_ids": [], "patterns": [r"\bwellpoint\b.*\b(tennessee|tn)\b", r"\bamerigroup\b.*\b(tennessee|tn)\b"]},
    {"id": "bcbst", "label": "BlueCross BlueShield of Tennessee (commercial and Medicare Advantage)",
     "stedi_ids": ["EZKYS", "MPOJX"], "patterns": [r"\bblue ?cross blue ?shield of tennessee\b", r"\bbcbs ?(tn|tennessee)\b", r"\bbcbst\b"]},
    {"id": "florida_blue", "label": "Florida Blue",
     "stedi_ids": [], "patterns": [r"\bflorida blue\b", r"\bblue ?cross (and )?blue ?shield of florida\b"]},
    {"id": "cigna", "label": "Cigna Healthcare",
     "stedi_ids": ["HGJLR"], "patterns": [r"^cigna\b(?!.*medicare supplement)"]},
    {"id": "uhc", "label": "UnitedHealthcare (commercial)",
     "stedi_ids": ["KMQTZ"], "patterns": [r"^united ?health ?care$", r"^uhc$"]},
    {"id": "aetna", "label": "Aetna (commercial)",
     "stedi_ids": ["HPQRS"], "patterns": [r"^aetna$", r"^aetna (commercial|health|life)\b"]},
    {"id": "humana", "label": "Humana",
     "stedi_ids": [], "patterns": [r"^humana$", r"^humana (health|insurance|medicare)\b"]},
]

S = {  # sources
    "bcbst_pam": {"title": "BCBST Provider Administration Manual (Commercial & Medicare Advantage), eff. 2025 -- lists BCBST's own 'Behavioral Health Network'",
                  "url": "https://www.bcbst.com/providers/manuals/bcbstpam.pdf"},
    "bcbst_bh": {"title": "BCBST provider site: Behavioral Health ('Our behavioral health team works with providers...')",
                 "url": "https://provider.bcbst.com/working-with-us/behavioral-health"},
    "bct_pam": {"title": "BlueCare Tennessee Provider Administration Manual -- 'fully integrated health offering including behavioral health'; wholly owned subsidiary of BCBST",
                "url": "https://www.bcbst.com/providers/manuals/BCT_PAM.pdf"},
    "uhc_tn_manual": {"title": "UnitedHealthcare Community Plan of Tennessee TennCare Care Provider Manual -- behavioral health through Optum Behavioral Health",
                      "url": "https://www.uhcprovider.com/content/dam/provider/docs/public/admin-guides/comm-plan/TN-TennCare-Care-Provider-Administrative-Manual.pdf"},
    "uhc_tn_bh": {"title": "UHCprovider.com: UnitedHealthcare Community Plan of Tennessee -- Behavioral health",
                  "url": "https://www.uhcprovider.com/en/health-plans-by-state/tennessee-health-plans/tn-comm-plan-home/tn-cp-behavioral-health.html"},
    "uhc_join_bh": {"title": "UHCprovider.com: Join our network -- behavioral health providers contact Optum Behavioral Health, which credentials and contracts for UnitedHealthcare",
                    "url": "https://www.uhcprovider.com/en/resource-library/Join-Our-Network/Dental-Vision-Behavioral-Health.html"},
    "optum_network": {"title": "Optum Provider Express: Our Network (commercial and Medicare Advantage BH networks)",
                      "url": "https://public.providerexpress.com/content/ope-provexpr/us/en/our-network.html"},
    "evernorth_join": {"title": "Evernorth Behavioral Health: Join the Network (Cigna Healthcare behavioral network)",
                       "url": "https://www.evernorth.com/providers/behavioral/join-the-network"},
    "evernorth_verify": {"title": "Evernorth: Verify coverage for patients with Cigna Healthcare coverage",
                         "url": "https://www.evernorth.com/provider-resources/verify-coverage"},
    "aetna_bh_manual": {"title": "Aetna Behavioral Health Provider Manual -- Aetna credentials its own behavioral health network",
                        "url": "https://www.aetna.com/document-library/healthcare-professionals/documents-forms/bh-provider-manual.pdf"},
    "aetna_join": {"title": "Aetna: Join the Aetna network (medical and behavioral health request for participation)",
                   "url": "https://www.aetna.com/health-care-professionals/join-the-aetna-network.html"},
    "humana_join": {"title": "Humana provider site: Join our network (medical, dental, vision and behavioral health networks)",
                    "url": "https://provider.humana.com/join-humana-network"},
    "lucet_fb": {"title": "Lucet: Florida Blue behavioral health provider network",
                 "url": "https://lucethealth.com/providers/plan/florida-blue/"},
    "lucet_rebrand": {"title": "Florida Blue provider news: New Directions Behavioral Health is now Lucet",
                      "url": "https://files.guidewell.com/m/2997ea9282fab0b0/original/providers-news-2023-behavioral-health-02-file-03-2023.pdf"},
    "apta_ash": {"title": "APTA (May 2023): Cigna expands American Specialty Health (ASH) PT/OT management incl. Tennessee from Sept 1, 2023",
                 "url": "https://www.apta.org/news/2023/05/26/ash-expansion"},
    "ashlink_cigna": {"title": "ASHLink: Cigna/ASH medical coverage policies",
                      "url": "https://www.ashlink.com/ASH/public/Providers/CQM/MedicalCoveragePolicies.aspx"},
    "uhc_pa": {"title": "UnitedHealthcare Commercial Prior Authorization Requirements (eff. Oct 1, 2026) -- PT/OT via Optum Physical Health clinical submission",
               "url": "https://www.uhcprovider.com/content/dam/provider/docs/public/prior-auth/pa-requirements/commercial/UHC-Commercial-PA-Requirements-10-2026.pdf"},
    "optum_ph": {"title": "Optum Physical Health (myoptumhealthphysicalhealth.com) -- UHC PT/OT utilization management",
                 "url": "https://www.myoptumhealthphysicalhealth.com/"},
    "evicore_aetna": {"title": "eviCore by Evernorth: Aetna provider resources (PT/OT prior authorization in certain states)",
                      "url": "https://www.evicore.com/resources/healthplan/aetna"},
    "tn_dental": {"title": "TennCare (Oct 30, 2025): Renaissance manages all TennCare dental benefits from Nov 1, 2025",
                  "url": "https://www.tn.gov/tenncare/news/2025/10/30/tenncare-announces-change-in-dental-plan-management.html"},
    "stedi_cigna": {"title": "Stedi Payer Network: Cigna (other names include Cigna Dental DPPO / DHMO)",
                    "url": "https://www.stedi.com/healthcare/network/HGJLR"},
    "stedi_uhc_dental": {"title": "Stedi Payer Network: UnitedHealthcare Dental (Dental Benefit Providers), payer ID 52133",
                         "url": "https://www.stedi.com/healthcare/network/JEQRO"},
}

ENTRIES: list[dict[str, Any]] = [
    # ---------------- behavioral health
    {"family": "bcbst", "category": "behavioral_health", "status": "no", "vendor": None,
     "managed_by": "BlueCross BlueShield of Tennessee (in-house Behavioral Health Network)",
     "states": ["TN"], "lines_of_business": "Commercial and Medicare Advantage",
     "summary": "BCBST runs its own Behavioral Health Network for commercial and Medicare Advantage. No outside BH vendor.",
     "sources": ["bcbst_pam", "bcbst_bh"], "confidence": "high"},
    {"family": "bluecare_tn", "category": "behavioral_health", "status": "no", "vendor": None,
     "managed_by": "BlueCare Tennessee (integrated physical + behavioral health)",
     "states": ["TN"], "lines_of_business": "TennCare Medicaid (BlueCare, TennCareSelect)",
     "summary": "BlueCare Tennessee provides a fully integrated offering including behavioral health. No BH carve-out.",
     "sources": ["bct_pam"], "confidence": "high"},
    {"family": "uhc_cp_tn", "category": "behavioral_health", "status": "yes", "vendor": "Optum Behavioral Health",
     "vendor_relationship": "UnitedHealth Group sister company; separate BH credentialing",
     "states": ["TN"], "lines_of_business": "TennCare Medicaid",
     "summary": "Behavioral health for UHC Community Plan TennCare members is handled through Optum Behavioral Health.",
     "sources": ["uhc_tn_manual", "uhc_tn_bh"], "confidence": "high"},
    {"family": "uhc", "category": "behavioral_health", "status": "yes", "vendor": "Optum Behavioral Health (United Behavioral Health)",
     "vendor_relationship": "UnitedHealth Group sister company; credential through Provider Express, not UHC medical",
     "states": ["ALL"], "lines_of_business": "Commercial and Medicare Advantage (most plans)",
     "summary": "UHC's behavioral health network is credentialed and contracted by Optum Behavioral Health.",
     "sources": ["uhc_join_bh", "optum_network"], "confidence": "high"},
    {"family": "cigna", "category": "behavioral_health", "status": "yes", "vendor": "Evernorth Behavioral Health (formerly Cigna Behavioral Health)",
     "vendor_relationship": "The Cigna Group sister company; separate BH contracting and credentialing",
     "states": ["ALL"], "lines_of_business": "Cigna Healthcare commercial",
     "summary": "Cigna's behavioral health network is Evernorth Behavioral Health; BH clinicians join Evernorth, not Cigna medical.",
     "sources": ["evernorth_join", "evernorth_verify"], "confidence": "high"},
    {"family": "aetna", "category": "behavioral_health", "status": "no", "vendor": None,
     "managed_by": "Aetna Behavioral Health (in-house)",
     "states": ["ALL"], "lines_of_business": "Aetna commercial",
     "summary": "Aetna credentials its own behavioral health network through the Aetna BH request for participation.",
     "sources": ["aetna_bh_manual", "aetna_join"], "confidence": "high"},
    {"family": "humana", "category": "behavioral_health", "status": "no", "vendor": None,
     "managed_by": "Humana Behavioral Health network (in-house)",
     "states": ["ALL"], "lines_of_business": "Medicare Advantage / commercial",
     "summary": "Humana recruits and contracts its own behavioral health network.",
     "sources": ["humana_join"], "confidence": "medium"},
    {"family": "florida_blue", "category": "behavioral_health", "status": "yes", "vendor": "Lucet (formerly New Directions Behavioral Health)",
     "vendor_relationship": "Independent BH manager (GuideWell affiliate)",
     "states": ["FL"], "lines_of_business": "Florida Blue",
     "summary": "Florida Blue's behavioral health network is managed by Lucet.",
     "sources": ["lucet_fb", "lucet_rebrand"], "confidence": "high"},
    # ---------------- PT / OT
    {"family": "cigna", "category": "physical_therapy", "status": "yes", "vendor": "American Specialty Health (ASH)",
     "vendor_relationship": "Delegated network, credentialing, utilization review and claims",
     "states": ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "IL", "KS", "KY", "LA", "ME", "MD", "MA",
                "MS", "MO", "NV", "NH", "NJ", "NY", "NC", "OH", "OK", "PA", "RI", "SC", "TN", "TX", "UT", "VT", "VA", "WV", "WI"],
     "lines_of_business": "Commercial (PPO, HMO, OAP, LocalPlus) and IFP; freestanding PT/OT only",
     "summary": "Freestanding PT/OT practices must contract with ASH to be in-network for Cigna (Tennessee since Sept 1, 2023). Speech therapy, hospitals and multispecialty groups contract with Cigna directly.",
     "sources": ["apta_ash", "ashlink_cigna"], "confidence": "high"},
    {"family": "uhc", "category": "physical_therapy", "status": "partial", "vendor": "Optum Physical Health",
     "vendor_relationship": "UnitedHealth Group sister company; clinical submission / utilization review only",
     "states": ["ALL"], "lines_of_business": "Commercial (applies to certain provider groups)",
     "summary": "PT/OT network stays with UHC, but some groups must submit treatment plans to Optum Physical Health (check the UHC Quick Group Check).",
     "sources": ["uhc_pa", "optum_ph"], "confidence": "medium"},
    {"family": "aetna", "category": "physical_therapy", "status": "partial", "vendor": "eviCore by Evernorth",
     "vendor_relationship": "Prior authorization only, in certain states",
     "states": [], "states_unconfirmed": True, "lines_of_business": "Commercial (certain states)",
     "summary": "eviCore manages PT/OT prior authorization for Aetna in certain states; the state list was not confirmed from a public source.",
     "sources": ["evicore_aetna"], "confidence": "medium"},
    # ---------------- dental
    {"family": "bluecare_tn", "category": "dental", "status": "yes", "vendor": "Renaissance (TennCare dental benefits manager)",
     "vendor_relationship": "State-contracted dental benefits manager (replaced DentaQuest Nov 1, 2025)",
     "states": ["TN"], "lines_of_business": "TennCare Medicaid / CoverKids",
     "summary": "TennCare dental is carved out of the MCOs to Renaissance from Nov 1, 2025.",
     "sources": ["tn_dental"], "confidence": "high"},
    {"family": "uhc_cp_tn", "category": "dental", "status": "yes", "vendor": "Renaissance (TennCare dental benefits manager)",
     "vendor_relationship": "State-contracted dental benefits manager (replaced DentaQuest Nov 1, 2025)",
     "states": ["TN"], "lines_of_business": "TennCare Medicaid / CoverKids",
     "summary": "TennCare dental is carved out of the MCOs to Renaissance from Nov 1, 2025.",
     "sources": ["tn_dental"], "confidence": "high"},
    {"family": "wellpoint_tn", "category": "dental", "status": "yes", "vendor": "Renaissance (TennCare dental benefits manager)",
     "vendor_relationship": "State-contracted dental benefits manager (replaced DentaQuest Nov 1, 2025)",
     "states": ["TN"], "lines_of_business": "TennCare Medicaid / CoverKids",
     "summary": "TennCare dental is carved out of the MCOs to Renaissance from Nov 1, 2025.",
     "sources": ["tn_dental"], "confidence": "high"},
    {"family": "cigna", "category": "dental", "status": "no", "vendor": None,
     "managed_by": "Cigna Dental (DPPO / DHMO), same Stedi payer",
     "states": ["ALL"], "lines_of_business": "Cigna dental plans",
     "summary": "Cigna Dental plans are listed as other names under Cigna's own payer ID in Stedi.",
     "sources": ["stedi_cigna"], "confidence": "medium"},
    {"family": "uhc", "category": "dental", "status": "yes", "vendor": "UnitedHealthcare Dental (Dental Benefit Providers)",
     "vendor_relationship": "UnitedHealth subsidiary with its own payer ID (52133)",
     "states": ["ALL"], "lines_of_business": "UHC dental plans",
     "summary": "UHC dental claims go to a separate payer, UnitedHealthcare Dental / Dental Benefit Providers (Stedi JEQRO, payer ID 52133).",
     "sources": ["stedi_uhc_dental"], "confidence": "medium"},
]

KNOWN_VENDORS = {
    "behavioral_health": ["Optum Behavioral Health", "United Behavioral Health", "Carelon Behavioral Health", "Beacon Health Options",
                          "Magellan", "Evernorth Behavioral Health", "New Directions Behavioral Health", "Lucet", "Quartet",
                          "Cigna Behavioral Health", "Aetna Behavioral Health", "Humana Behavioral Health", "Halcyon"],
    "physical_therapy": ["American Specialty Health", "ASH", "eviCore", "Tivity", "WholeHealth Networks", "Optum Physical Health",
                         "OrthoNet", "Evolent", "Carelon Medical Benefits Management", "HNS", "Healthways"],
    "dental": ["DentaQuest", "Renaissance", "Delta Dental", "Dental Benefit Providers", "LIBERTY Dental", "MCNA", "Avesis",
               "SKYGEN", "Envolve Dental", "United Concordia", "Guardian"],
}


def norm(text: str | None) -> str:
    t = (text or "").lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def family_for(*names: str | None, stedi_id: str | None = None) -> dict[str, Any] | None:
    if stedi_id:
        for fam in FAMILIES:
            if stedi_id.upper() in fam["stedi_ids"]:
                return fam
    for name in names:
        n = norm(name)
        if not n:
            continue
        for fam in FAMILIES:
            if any(re.search(p, n) for p in fam["patterns"]):
                return fam
    return None


def _state_applies(entry: dict[str, Any], state: str | None) -> bool | None:
    states = entry.get("states") or []
    if entry.get("states_unconfirmed"):
        return None
    if "ALL" in states:
        return True
    if not state:
        return True if states else None
    return state.upper() in states


def _render(entry: dict[str, Any], state: str | None) -> dict[str, Any]:
    applies = _state_applies(entry, state)
    status = entry["status"]
    notes = [SELF_FUNDED_NOTE]
    if applies is None:
        status = "unknown"
        notes.insert(0, f"{entry.get('vendor')} is documented for this payer only in some states; "
                        f"{state or 'the requested state'} is not confirmed by a public source.")
    elif applies is False:
        status = "unknown"
        notes.insert(0, f"The curated source covers {', '.join(entry['states'])}, not {state}.")
    return {
        "status": status,
        "vendor": entry.get("vendor"),
        "vendor_relationship": entry.get("vendor_relationship"),
        "managed_by": entry.get("managed_by"),
        "scope": {"states": entry.get("states"), "lines_of_business": entry.get("lines_of_business"),
                  "applies_to_requested_state": applies},
        "summary": entry.get("summary"),
        "evidence": [S[s] for s in entry.get("sources", [])],
        "confidence": entry.get("confidence") if status != "unknown" else "low",
        "last_verified": LAST_VERIFIED,
        "source_type": "curated_reference_table",
        "notes": notes,
    }


def lookup_carveouts(family: dict[str, Any] | None, state: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for cat in CATEGORIES:
        entry = None
        if family:
            entry = next((e for e in ENTRIES if e["family"] == family["id"] and e["category"] == cat), None)
        if entry:
            out[cat] = _render(entry, state)
        else:
            out[cat] = {
                "status": "unknown",
                "vendor": None,
                "summary": "No curated public source for this payer" + (f" in {state}" if state else "") + ".",
                "evidence": [],
                "confidence": "low",
                "last_verified": LAST_VERIFIED,
                "source_type": "none",
                "notes": ["Verify on the payer's provider website, the member ID card, or with an eligibility check.", SELF_FUNDED_NOTE],
            }
    return out


def table_rows() -> list[dict[str, Any]]:
    fam_labels = {f["id"]: f["label"] for f in FAMILIES}
    rows = []
    for e in ENTRIES:
        rows.append({
            "payer_family": fam_labels.get(e["family"], e["family"]),
            "category": CATEGORIES[e["category"]],
            "status": e["status"],
            "vendor": e.get("vendor") or e.get("managed_by"),
            "states": e.get("states") or ("some states (unconfirmed)" if e.get("states_unconfirmed") else []),
            "lines_of_business": e.get("lines_of_business"),
            "confidence": e.get("confidence"),
            "evidence": [S[s] for s in e.get("sources", [])],
            "last_verified": LAST_VERIFIED,
        })
    return rows
