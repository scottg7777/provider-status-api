"""Batch claim status input: template, tolerant header mapping, CSV/XLSX parsing, validation.

PHI safety: nothing in this module logs or prints row values. Validation messages name
the column and the problem, never the submitted value.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Any

from clients.npi_util import validate_npi

MAX_ROWS = 500

# Canonical columns, in template order: (key, header, required note, example)
COLUMNS: list[tuple[str, str, str]] = [
    ("payer_name", "Payer Name", "payer_name or payer_id required"),
    ("payer_id", "Payer ID", "Stedi/clearinghouse payer ID - keep leading zeros"),
    ("billing_npi", "Billing NPI", "billing_npi or billing_tin required"),
    ("billing_tin", "Billing TIN", "9 digits; used as a fallback search"),
    ("billing_etin", "Billing ETIN", "optional; payer-assigned submitter ID"),
    ("rendering_npi", "Rendering NPI", "optional"),
    ("member_id", "Member ID", "required - exactly as on the card"),
    ("subscriber_first_name", "Subscriber First Name", "required"),
    ("subscriber_last_name", "Subscriber Last Name", "required"),
    ("subscriber_dob", "Subscriber DOB", "required when patient is the subscriber"),
    ("subscriber_gender", "Subscriber Gender", "M / F / U"),
    ("patient_is_subscriber", "Patient Is Subscriber", "Y (self) / N (dependent)"),
    ("patient_first_name", "Patient First Name", "required when dependent"),
    ("patient_last_name", "Patient Last Name", "required when dependent"),
    ("patient_dob", "Patient DOB", "recommended when dependent"),
    ("patient_gender", "Patient Gender", "M / F / U"),
    ("dos_from", "DOS From", "required (MM/DD/YYYY or YYYY-MM-DD)"),
    ("dos_to", "DOS To", "optional; defaults to DOS From"),
    ("billed_amount", "Billed Amount", "total claim charge"),
    ("expected_amount", "Expected Amount", "optional; contracted/expected payment for underpayment checks"),
    ("patient_account_number", "Patient Account #", "optional; your claim/account reference"),
    ("payer_claim_number", "Payer Claim #", "optional; payer ICN / original reference"),
    ("cpt_codes", "CPT Codes", "optional; e.g. 90837 or 90837;90785"),
    ("billing_provider_name", "Billing Provider Name", "optional; looked up from the NPI (or the NPI from the name) in NPPES"),
    ("rendering_provider_name", "Rendering Provider Name", "optional; looked up from the NPI (or the NPI from the name) in NPPES"),
]
KEYS = [c[0] for c in COLUMNS]


def _norm_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


_ALIASES: dict[str, list[str]] = {
    "payer_name": ["payer", "payername", "payor", "payorname", "insurance", "insurancename", "insurancecompany", "carrier", "plan", "planname", "primaryinsurance", "tradingpartnername"],
    "payer_id": ["payerid", "payorid", "payercode", "edipayerid", "tradingpartnerserviceid", "stedipayerid", "insuranceid"],
    "billing_npi": ["billingnpi", "billingprovidernpi", "groupnpi", "npi", "33anpi", "box33a", "organizationnpi", "practicenpi"],
    "billing_tin": ["billingtin", "tin", "taxid", "ein", "federaltaxid", "billingtaxid", "providertaxid", "taxidnumber", "box25"],
    "billing_etin": ["etin", "billingetin", "submitterid"],
    "rendering_npi": ["renderingnpi", "renderingprovidernpi", "providernpi", "servicenpi", "serviceprovidernpi", "24j", "box24j", "individualnpi"],
    "member_id": ["memberid", "subscriberid", "insuredid", "insuredsid", "insuredidnumber", "insuredsidnumber", "policynumber", "policyid", "policy", "memberno", "membernumber", "idnumber", "1a", "box1a"],
    "subscriber_first_name": ["subscriberfirstname", "subscriberfirst", "insuredfirstname", "insuredfirst", "policyholderfirstname"],
    "subscriber_last_name": ["subscriberlastname", "subscriberlast", "insuredlastname", "insuredlast", "policyholderlastname"],
    "subscriber_dob": ["subscriberdob", "subscriberdateofbirth", "subscriberbirthdate", "insureddob", "insureddateofbirth", "insuredbirthdate", "policyholderdob"],
    "subscriber_gender": ["subscribergender", "subscribersex", "insuredgender", "insuredsex"],
    "patient_is_subscriber": ["patientissubscriber", "patientisinsured", "selfpay", "relationship", "patientrelationship", "patientrelationshiptoinsured", "relationshiptoinsured", "relationshiptosubscriber", "relation", "insuredrelationship", "box6"],
    "patient_first_name": ["patientfirstname", "patientfirst", "dependentfirstname", "dependentfirst"],
    "patient_last_name": ["patientlastname", "patientlast", "dependentlastname", "dependentlast"],
    "patient_dob": ["patientdob", "patientdateofbirth", "patientbirthdate", "dependentdob", "dependentdateofbirth", "dob", "dateofbirth", "birthdate"],
    "patient_gender": ["patientgender", "patientsex", "dependentgender", "dependentsex", "gender", "sex"],
    "dos_from": ["dosfrom", "fromdos", "dos", "dateofservice", "servicedate", "servicedatefrom", "fromdate", "startdate", "beginningdateofservice", "dosstart", "datefrom"],
    "dos_to": ["dosto", "todos", "servicedateto", "todate", "enddate", "enddateofservice", "dosend", "datethru", "dateto", "throughdate"],
    "billed_amount": ["billedamount", "billed", "charges", "charge", "totalcharge", "totalcharges", "chargeamount", "amountbilled", "claimamount", "submittedamount", "billedcharges", "box28"],
    "expected_amount": ["expectedamount", "expected", "expectedpayment", "contractamount", "contractedamount", "allowed", "expectedallowed", "allowedamount"],
    "patient_account_number": ["patientaccountnumber", "patientaccount", "patientaccountno", "accountnumber", "account", "acct", "acctno", "accountno", "patientacct", "claimid", "encounterid", "box26"],
    "payer_claim_number": ["payerclaimnumber", "payerclaim", "payerclaimno", "claimnumber", "claimno", "icn", "dcn", "originalref", "originalreference", "originalrefno", "tradingpartnerclaimnumber", "payerclaimcontrolnumber", "pccn", "box22"],
    "cpt_codes": ["cptcodes", "cpt", "cptcode", "procedurecodes", "procedurecode", "procedure", "hcpcs", "cpthcpcs"],
    "billing_provider_name": ["billingprovidername", "billingprovider", "billingname", "practicename", "groupname", "organizationname", "box33"],
    "rendering_provider_name": ["renderingprovidername", "renderingprovider", "renderingname", "providername", "treatingprovider", "treatingprovidername", "clinician", "servicingprovider"],
}
HEADER_MAP: dict[str, str] = {}
for _key, _aliases in _ALIASES.items():
    HEADER_MAP[_norm_header(_key)] = _key
    for _a in _aliases:
        HEADER_MAP.setdefault(_a, _key)
for _key, _header, _ in COLUMNS:
    HEADER_MAP[_norm_header(_header)] = _key


def map_headers(headers: list[Any]) -> tuple[dict[int, str], list[str]]:
    """Return ({column index: canonical key}, [unmapped header names])."""
    mapping: dict[int, str] = {}
    unmapped: list[str] = []
    used: set[str] = set()
    for idx, raw in enumerate(headers):
        key = HEADER_MAP.get(_norm_header(raw))
        if key and key not in used:
            mapping[idx] = key
            used.add(key)
        elif str(raw or "").strip():
            unmapped.append(str(raw).strip())
    return mapping, unmapped


# ------------------------------------------------------------------ template
def template_csv() -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([c[1] for c in COLUMNS])
    return buf.getvalue()


def template_xlsx() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Claims"
    ws.append([c[1] for c in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0B3A4A")
    for idx, (key, header, _note) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = max(14, len(header) + 2)
        # Keep IDs/NPIs/dates as text so Excel doesn't strip leading zeros.
        if key not in {"billed_amount", "expected_amount"}:
            for r in range(2, 502):
                ws.cell(row=r, column=idx).number_format = "@"
    notes = wb.create_sheet("Instructions")
    notes.append(["Column", "Notes"])
    for _key, header, note in COLUMNS:
        notes.append([header, note])
    notes.append([])
    notes.append(["", "One row per claim. Up to %d rows per batch. Header names are flexible (e.g. 'Insured ID', 'DOS', 'Charges' also work)." % MAX_ROWS])
    notes.append(["", "Patient Is Subscriber: Y/Self/18 when the patient is the policyholder; N/Child/Spouse/Dependent otherwise (then fill the Patient columns)."])
    notes.column_dimensions["A"].width = 26
    notes.column_dimensions["B"].width = 110
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ------------------------------------------------------------------ parsing
def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _rows_from_matrix(matrix: list[list[Any]]) -> tuple[list[dict[str, str]], list[str], list[str]]:
    # Find the header row: the first row (within the first 10) mapping >= 3 known columns.
    header_idx = None
    mapping: dict[int, str] = {}
    unmapped: list[str] = []
    for i, row in enumerate(matrix[:10]):
        m, u = map_headers(row)
        if len(m) >= 3:
            header_idx, mapping, unmapped = i, m, u
            break
    if header_idx is None:
        raise ValueError("Couldn't find a header row. Use the template headers (e.g. Payer Name, Member ID, DOS From).")
    rows: list[dict[str, str]] = []
    for raw in matrix[header_idx + 1:]:
        values = [_cell_str(v) for v in raw]
        if not any(values):
            continue
        row = {k: "" for k in KEYS}
        for idx, key in mapping.items():
            if idx < len(values):
                row[key] = values[idx]
        rows.append(row)
    if len(rows) > MAX_ROWS:
        raise ValueError(f"Batch is limited to {MAX_ROWS} claims; this file has {len(rows)}.")
    return rows, sorted(set(mapping.values()), key=KEYS.index), unmapped


def parse_csv_text(text: str) -> tuple[list[dict[str, str]], list[str], list[str]]:
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    matrix = [list(r) for r in csv.reader(io.StringIO(text), dialect)]
    return _rows_from_matrix(matrix)


def parse_xlsx_bytes(data: bytes) -> tuple[list[dict[str, str]], list[str], list[str]]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    last_error: Exception | None = None
    for ws in wb.worksheets:
        matrix = [list(r) for r in ws.iter_rows(values_only=True)]
        try:
            return _rows_from_matrix(matrix)
        except ValueError as exc:
            last_error = exc
            if "limited" in str(exc):
                raise
    raise last_error or ValueError("The workbook has no sheets with claim rows.")


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp")
MAX_FILES = 25


def _is_pdf(name: str, data: bytes) -> bool:
    return name.endswith(".pdf") or data[:5] == b"%PDF-"


def _is_image(name: str, data: bytes) -> bool:
    return name.endswith(IMAGE_EXTS) or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff" or data[:4] in (b"II*\x00", b"MM\x00*")


def _ocr_row_meta(file_name: str, scan: dict[str, Any], page_row: dict[str, Any]) -> dict[str, Any]:
    fields = page_row["fields"]
    return {
        "file": file_name,
        "page": page_row["page"],
        "extractor": scan["extractor"],
        "layout_ok": bool(page_row.get("layout_ok", True)),
        "fields": fields,
        "flagged": sorted(k for k, v in fields.items() if v.get("flagged")),
        "confirmed": False,
    }


def parse_upload(filename: str, data: bytes) -> dict[str, Any]:
    """Parse one uploaded CSV/XLSX/PDF/image into normalized + validated rows."""
    return parse_uploads([(filename, data)])


def parse_uploads(files: list[tuple[str, bytes]]) -> dict[str, Any]:
    """Parse several uploads into ONE review batch. CSV/XLSX rows are trusted as typed; CMS-1500 PDFs and
    images are read by text layer / OCR, every row carries per-field confidence and must be confirmed by a person."""
    if not files:
        raise ValueError("No file was uploaded.")
    if len(files) > MAX_FILES:
        raise ValueError(f"Upload at most {MAX_FILES} files at a time.")
    notes: list[str] = []
    all_rows: list[dict[str, Any]] = []
    metas: list[dict[str, Any] | None] = []
    sources: list[str] = []
    mapped: list[str] = []
    unmapped: list[str] = []
    for filename, data in files:
        name = (filename or "").lower()
        label = (filename or "file").rsplit("/", 1)[-1]
        if _is_pdf(name, data) or _is_image(name, data):
            from claim_status_ocr import extract_document

            try:
                scan = extract_document(filename or "", data)
            except ValueError as exc:
                if len(files) == 1:
                    raise
                notes.append(f"{label}: {exc}")
                continue
            sources.append("ocr" if scan["extractor"] == "OCR" else "pdf")
            notes.extend(scan["notes"])
            for pr in scan["rows"]:
                all_rows.append({k: pr["data"].get(k, "") for k in KEYS})
                metas.append(_ocr_row_meta(label, scan, pr))
            n = len(scan["rows"])
            how = "OCR" if scan["extractor"] == "OCR" else "the PDF text layer"
            notes.append(f"{label}: read {n} claim{'' if n == 1 else 's'} using {how}.")
            mapped = KEYS
            continue
        if name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
            rows, m, u = parse_xlsx_bytes(data)
            sources.append("xlsx")
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1")
            rows, m, u = parse_csv_text(text)
            sources.append("csv")
        mapped = m
        unmapped = list(dict.fromkeys(unmapped + u))
        all_rows.extend(rows)
        metas.extend([None] * len(rows))
    if not all_rows:
        raise ValueError("No claims could be read from the uploaded file(s). " + " ".join(notes[:3]))
    if len(all_rows) > MAX_ROWS:
        raise ValueError(f"Batch is limited to {MAX_ROWS} claims.")
    validated = []
    for i, (r, meta) in enumerate(zip(all_rows, metas)):
        v = validate_row(r, i + 1)
        if meta is not None:
            v["ocr"] = meta
        validated.append(v)
    needs_review = any(m is not None for m in metas)
    if needs_review:
        notes.append("Scanned/PDF claims are read automatically and can contain mistakes. Cells marked in yellow/red are low-confidence - check them against the "
                     "form, then confirm each row before it can be sent.")
    return {
        "source": sources[0] if len(set(sources)) == 1 else "mixed",
        "needs_review": needs_review,
        "notes": notes,
        "mapped_columns": mapped,
        "unmapped_columns": unmapped,
        "rows": validated,
        "count": len(validated),
        "valid_count": sum(1 for r in validated if not r["errors"]),
        "error_count": sum(1 for r in validated if r["errors"]),
        "ocr_count": sum(1 for r in validated if r.get("ocr")),
    }


# ------------------------------------------------------------------ validation
_DATE_FORMATS = ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%Y/%m/%d", "%m %d %Y", "%m %d %y")


def parse_date(value: str | None) -> date | None:
    raw = (value or "").strip()
    if not raw:
        return None
    raw = raw.split("T")[0].split(" 00:00")[0]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError("not a date (use MM/DD/YYYY or YYYY-MM-DD)")


def parse_amount(value: str | None) -> float | None:
    raw = (value or "").strip().replace("$", "").replace(",", "")
    if not raw:
        return None
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    return round(float(raw), 2)


_SELF = {"y", "yes", "true", "1", "self", "18", "s", "insured", "subscriber", "patientissubscriber"}
_DEP = {"n", "no", "false", "0", "child", "spouse", "dependent", "dep", "01", "19", "20", "21", "g8", "other", "c", "sp", "d", "o", "lifepartner", "son", "daughter", "wife", "husband", "stepchild", "fosterchild", "ward"}


def parse_relationship(value: str | None) -> bool | None:
    raw = re.sub(r"[^a-z0-9]", "", (value or "").lower())
    if not raw:
        return None
    if raw in _SELF:
        return True
    if raw in _DEP:
        return False
    raise ValueError("use Y/Self or N/Dependent")


def parse_gender(value: str | None) -> str | None:
    raw = (value or "").strip().upper()
    if not raw:
        return None
    if raw in {"M", "MALE"}:
        return "M"
    if raw in {"F", "FEMALE"}:
        return "F"
    if raw in {"U", "UNKNOWN", "X", "O"}:
        return "U"
    raise ValueError("use M, F or U")


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def validate_row(raw: dict[str, Any], row_number: int, *, today: date | None = None) -> dict[str, Any]:
    """Normalize one row. Returns {row, data, errors, warnings}. Messages never include values."""
    today = today or date.today()
    data: dict[str, Any] = {k: _cell_str(raw.get(k)) for k in KEYS}
    errors: list[str] = []
    warnings: list[str] = []

    def err(col: str, msg: str) -> None:
        errors.append(f"{col}: {msg}")

    # Payer
    data["payer_id"] = data["payer_id"].strip()
    if not data["payer_name"] and not data["payer_id"]:
        err("Payer", "payer name or payer ID is required")
    # Provider identifiers
    for col in ("billing_npi", "rendering_npi"):
        if data[col]:
            try:
                data[col] = validate_npi(_digits(data[col]))
            except ValueError:
                err(col.replace("_", " ").title().replace("Npi", "NPI"), "must be a valid 10-digit NPI")
    if data["billing_tin"]:
        tin = _digits(data["billing_tin"])
        if len(tin) != 9:
            err("Billing TIN", "must be 9 digits")
        else:
            data["billing_tin"] = tin
    if not data["billing_npi"] and not data["billing_tin"] and not data["billing_etin"]:
        err("Billing NPI", "billing NPI (or TIN/ETIN) is required")
    # Subscriber
    data["member_id"] = re.sub(r"\s+", "", data["member_id"])
    if not data["member_id"]:
        err("Member ID", "required")
    if not data["subscriber_first_name"]:
        err("Subscriber First Name", "required")
    if not data["subscriber_last_name"]:
        err("Subscriber Last Name", "required")
    # Relationship
    try:
        rel = parse_relationship(data["patient_is_subscriber"])
    except ValueError as exc:
        err("Patient Is Subscriber", str(exc))
        rel = None
    if rel is None:
        has_patient = bool(data["patient_first_name"] or data["patient_last_name"])
        same = (data["patient_first_name"].lower(), data["patient_last_name"].lower()) == (
            data["subscriber_first_name"].lower(), data["subscriber_last_name"].lower())
        rel = (not has_patient) or same
        if has_patient and not same:
            warnings.append("Patient Is Subscriber was blank; treated as dependent because patient name differs from subscriber")
    data["patient_is_subscriber"] = "Y" if rel else "N"
    # Genders / DOBs
    for col, label in (("subscriber_gender", "Subscriber Gender"), ("patient_gender", "Patient Gender")):
        try:
            data[col] = parse_gender(data[col]) or ""
        except ValueError as exc:
            err(label, str(exc))
    for col, label in (("subscriber_dob", "Subscriber DOB"), ("patient_dob", "Patient DOB")):
        try:
            d = parse_date(data[col])
            data[col] = d.isoformat() if d else ""
            if d and d > today:
                err(label, "is in the future")
        except ValueError as exc:
            err(label, str(exc))
    if rel:
        # Spreadsheets often put the patient's DOB/gender in generic DOB/Gender columns.
        if not data["subscriber_dob"] and data["patient_dob"]:
            data["subscriber_dob"] = data["patient_dob"]
        if not data["subscriber_gender"] and data["patient_gender"]:
            data["subscriber_gender"] = data["patient_gender"]
        if not data["subscriber_dob"]:
            err("Subscriber DOB", "required when the patient is the subscriber")
        if not data["subscriber_gender"]:
            warnings.append("Subscriber Gender is blank; the payer may not match without it")
    else:
        if not data["patient_first_name"] or not data["patient_last_name"]:
            err("Patient Name", "patient first and last name are required when the patient is a dependent")
        if not data["patient_dob"]:
            warnings.append("Patient DOB is blank; dependent matching is more reliable with DOB and gender")
    # Dates of service
    dos_from = dos_to = None
    try:
        dos_from = parse_date(data["dos_from"])
    except ValueError as exc:
        err("DOS From", str(exc))
    try:
        dos_to = parse_date(data["dos_to"])
    except ValueError as exc:
        err("DOS To", str(exc))
    if dos_from is None and "DOS From" not in " ".join(errors):
        err("DOS From", "required")
    if dos_from and not dos_to:
        dos_to = dos_from
    if dos_from and dos_to and dos_to < dos_from:
        err("DOS To", "is before DOS From")
    if dos_from and dos_from > today:
        err("DOS From", "is in the future")
    data["dos_from"] = dos_from.isoformat() if dos_from else ""
    data["dos_to"] = dos_to.isoformat() if dos_to else ""
    # Amounts
    for col, label in (("billed_amount", "Billed Amount"), ("expected_amount", "Expected Amount")):
        try:
            amt = parse_amount(data[col])
            data[col] = f"{amt:.2f}" if amt is not None else ""
            if amt is not None and amt < 0:
                err(label, "can't be negative")
        except ValueError:
            err(label, "must be a number")
    for col in ("billing_provider_name", "rendering_provider_name"):
        data[col] = re.sub(r"\s+", " ", data[col]).strip()[:120]
    data["cpt_codes"] = ";".join(c for c in re.split(r"[;,\s/]+", data["cpt_codes"].upper()) if c)
    return {"row": row_number, "data": data, "errors": errors, "warnings": warnings}


def validate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) > MAX_ROWS:
        raise ValueError(f"Batch is limited to {MAX_ROWS} claims.")
    out = []
    for i, r in enumerate(rows):
        data = r.get("data") if isinstance(r, dict) and isinstance(r.get("data"), dict) else r
        number = r.get("row") if isinstance(r, dict) and isinstance(r.get("row"), int) else i + 1
        v = validate_row(data or {}, number)
        ocr = r.get("ocr") if isinstance(r, dict) else None
        if isinstance(ocr, dict):  # OCR provenance + confirmation travels with the row
            v["ocr"] = {"file": str(ocr.get("file") or "")[:200], "page": int(ocr.get("page") or 1) if str(ocr.get("page") or "1").isdigit() else 1,
                        "extractor": str(ocr.get("extractor") or "OCR")[:30], "layout_ok": bool(ocr.get("layout_ok", True)),
                        "fields": ocr.get("fields") if isinstance(ocr.get("fields"), dict) else {},
                        "flagged": [str(x) for x in (ocr.get("flagged") or []) if isinstance(x, str)][:40],
                        "reviewed": [str(x) for x in (ocr.get("reviewed") or []) if isinstance(x, str)][:40],
                        "confirmed": ocr.get("confirmed") is True}
        from claim_status_enrich import sanitize_autofill

        af = sanitize_autofill(r.get("autofill") if isinstance(r, dict) else None, v["data"], KEYS)
        if af and not v.get("ocr"):
            v["autofill"] = af
        out.append(v)
    return out
