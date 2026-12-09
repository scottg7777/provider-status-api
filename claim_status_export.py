"""Export claim status results to XLSX (Summary, Problems, All claims, Service lines) or CSV.

Exports contain only masked identifiers (member ID last 4, patient initials).
"""

from __future__ import annotations

import csv
import io
from typing import Any

COLUMNS: list[tuple[str, str]] = [
    ("priority_rank", "Priority #"),
    ("priority_label", "Priority"),
    ("due_by", "Due By"),
    ("days_left", "Days Left"),
    ("at_risk", "$ At Risk"),
    ("action_headline", "What To Do"),
    ("action_where", "Who / Where"),
    ("auto_done", "Done For You (automatic)"),
    ("steps_text", "Steps"),
    ("corrections_text", "Corrections (masked)"),
    ("row", "Row"),
    ("problem", "Problem"),
    ("bucket_label", "Bucket"),
    ("payer_name", "Payer"),
    ("payer_id", "Payer ID"),
    ("patient_initials", "Patient"),
    ("member_masked", "Member ID"),
    ("relationship", "Relationship"),
    ("dos_from", "DOS From"),
    ("dos_to", "DOS To"),
    ("patient_account_number", "Patient Account #"),
    ("category", "Category"),
    ("status_code", "Status Code"),
    ("entity", "Entity"),
    ("plain_status", "Status (plain English)"),
    ("effective_date", "Effective Date"),
    ("billed_out", "Billed"),
    ("paid", "Paid"),
    ("paid_date", "Paid Date"),
    ("check_number", "Check/EFT #"),
    ("check_issue_date", "Check Date"),
    ("payer_claim_number", "Payer Claim #"),
    ("flag_codes", "Flags"),
    ("root_cause", "Root Cause"),
    ("recommended_action", "Recommended Action"),
    ("other_actions", "Other Steps"),
    ("matched_attempt", "Matched On"),
    ("checked_at", "Checked At (UTC)"),
]


def _steps(r: dict[str, Any]) -> str:
    return "\n".join(f"{i}. {t}" for i, t in enumerate(r.get("steps") or [], start=1))


def _auto(r: dict[str, Any]) -> str:
    return " | ".join(f"{a.get('title')}: {a.get('status').upper()} - {a.get('summary')}" for a in r.get("auto_actions") or [])


def flat(r: dict[str, Any]) -> dict[str, Any]:
    pr = r.get("priority") or {}
    na = r.get("next_action") or {}
    plain = " / ".join(x for x in (r.get("category_description"), r.get("status_description")) if x)
    from claim_status_actions import mask_for_export

    return {
        **r,
        "priority_rank": pr.get("rank"),
        "priority_label": pr.get("label"),
        "due_by": pr.get("due_by"),
        "days_left": pr.get("days_left"),
        "at_risk": pr.get("at_risk"),
        "action_headline": na.get("headline"),
        "action_where": " / ".join(x for x in (na.get("who"), na.get("where")) if x),
        "auto_done": _auto(r),
        "steps_text": _steps(r),
        "corrections_text": " | ".join(mask_for_export(r)),
        "problem": "YES" if r.get("problem") else "",
        "plain_status": plain,
        "billed_out": r.get("billed") if r.get("billed") is not None else r.get("billed_input"),
        "flag_codes": ", ".join(f.get("code", "") for f in r.get("flags") or []),
        "other_actions": " | ".join((r.get("actions") or [])[1:]),
    }


def to_csv(results: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([h for _, h in COLUMNS])
    for r in results:
        f = flat(r)
        w.writerow(["" if f.get(k) is None else f.get(k) for k, _ in COLUMNS])
    return buf.getvalue()


def to_xlsx(batch: dict[str, Any]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    results = batch.get("results") or []
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    head_fill = PatternFill("solid", fgColor="0B3A4A")
    ws.append(["Batch", batch.get("name") or batch.get("id")])
    ws.append(["Batch ID", batch.get("id")])
    ws.append(["Created", batch.get("created_at")])
    ws.append(["Mode", batch.get("mode")])
    ws.append([])
    ws.append(["Bucket", "Claims", "Problems", "Billed", "Paid", "Open"])
    for c in ws[6]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
    summary = batch.get("summary") or {}
    for b in summary.get("buckets") or []:
        ws.append([b["label"], b["count"], b["problems"], b["billed"], b["paid"], b["open"]])
    t = summary.get("totals") or {}
    ws.append(["Total", t.get("count"), t.get("problems"), t.get("billed"), t.get("paid"), t.get("open")])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    ws.column_dimensions["A"].width = 30
    for col in "BCDEF":
        ws.column_dimensions[col].width = 14

    def sheet(title: str, rows: list[dict[str, Any]]) -> None:
        s = wb.create_sheet(title)
        s.append([h for _, h in COLUMNS])
        for c in s[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = head_fill
        for r in rows:
            f = flat(r)
            s.append(["" if f.get(k) is None else f.get(k) for k, _ in COLUMNS])
        widths = {"Root Cause": 60, "Recommended Action": 60, "Other Steps": 60, "Status (plain English)": 50, "Payer": 24, "What To Do": 50,
                  "Who / Where": 40, "Done For You (automatic)": 60, "Steps": 90, "Corrections (masked)": 50}
        wrap_headers = {"Root Cause", "Recommended Action", "Other Steps", "Status (plain English)", "What To Do", "Who / Where",
                        "Done For You (automatic)", "Steps", "Corrections (masked)"}
        for idx, (_, h) in enumerate(COLUMNS, start=1):
            s.column_dimensions[s.cell(row=1, column=idx).column_letter].width = widths.get(h, max(10, len(h) + 2))
        for row in s.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(vertical="top", wrap_text=s.cell(row=1, column=c.column).value in wrap_headers)
        s.freeze_panes = "C2"
        s.auto_filter.ref = s.dimensions

    from claim_status_actions import action_list

    al = wb.create_sheet("Action list", 1)
    al_head = ["#", "Priority", "Claim (patient / account #)", "Payer", "What to do", "Who / where", "Due by", "Days left", "$ at risk", "Why", "Done for you"]
    al.append(al_head)
    for c in al[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
    for a in action_list(results):
        al.append([a["rank"], a["label"], f"{a.get('patient') or ''} {a.get('patient_account_number') or ''} (row {a['row']})".strip(), a.get("payer"), a.get("action"),
                   a.get("who") + " / " + a.get("where") if a.get("who") and a.get("where") else a.get("where") or a.get("who"),
                   a.get("due_by"), a.get("days_left"), a.get("at_risk"), a.get("why"), "; ".join(a.get("auto_done") or [])])
    for col, w in zip("ABCDEFGHIJK", (5, 14, 28, 24, 55, 45, 12, 10, 12, 40, 40)):
        al.column_dimensions[col].width = w
    for row in al.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=True)
    al.freeze_panes = "A2"

    sheet("Problems", [r for r in results if r.get("problem")])
    sheet("All claims", results)
    lines = wb.create_sheet("Service lines")
    lines.append(["Row", "Patient Account #", "Procedure", "Modifiers", "Billed", "Paid", "Units", "Category", "Status Code", "Status"])
    for c in lines[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
    for r in results:
        for ln in r.get("service_lines") or []:
            st = (ln.get("statuses") or [{}])[0]
            lines.append([r.get("row"), r.get("patient_account_number"), ln.get("procedure"), ",".join(ln.get("modifiers") or []),
                          ln.get("billed"), ln.get("paid"), ln.get("units"), st.get("category"), st.get("status_code"),
                          " / ".join(x for x in (st.get("category_description"), st.get("status_description")) if x)])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
