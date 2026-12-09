"""Best-effort CMS-1500 PDF -> claim rows (pluggable text extractors; always needs human review).

Extractors, in order: pdftotext (poppler) -> pypdf -> OCR (pdftoppm + tesseract, if installed).
Image-only PDFs need OCR; when it isn't available the user is told to use the CSV/XLSX template.
Nothing here logs extracted text.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable

from clients.npi_util import npi_checksum_ok

Extractor = Callable[[bytes], str]


def _pdftotext(data: bytes) -> str:
    if not shutil.which("pdftotext"):
        return ""
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        src = os.path.join(td, "in.pdf")
        with open(src, "wb") as fh:
            fh.write(data)
        res = subprocess.run(["pdftotext", "-layout", src, "-"], capture_output=True, timeout=60)
        return res.stdout.decode("utf-8", "replace")


def _pypdf(data: bytes) -> str:
    try:
        import io

        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\f".join((p.extract_text() or "") for p in reader.pages)
    except Exception:
        return ""


def ocr_available() -> bool:
    return bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


def _ocr(data: bytes) -> str:
    if not ocr_available():
        return ""
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        src = os.path.join(td, "in.pdf")
        with open(src, "wb") as fh:
            fh.write(data)
        subprocess.run(["pdftoppm", "-r", "300", "-png", src, os.path.join(td, "p")], capture_output=True, timeout=180)
        pages = sorted(f for f in os.listdir(td) if f.startswith("p") and f.endswith(".png"))
        out = []
        for page in pages:
            res = subprocess.run(["tesseract", os.path.join(td, page), "-", "--psm", "6"], capture_output=True, timeout=120)
            out.append(res.stdout.decode("utf-8", "replace"))
        return "\f".join(out)


TEXT_EXTRACTORS: list[tuple[str, Extractor]] = [("pdftotext", _pdftotext), ("pypdf", _pypdf)]
OCR_EXTRACTORS: list[tuple[str, Extractor]] = [("tesseract", _ocr)]


def extract_text(data: bytes) -> tuple[str, str]:
    for name, fn in TEXT_EXTRACTORS + OCR_EXTRACTORS:
        text = fn(data)
        if len(re.sub(r"\s", "", text)) > 200:
            return text, name
    return "", "none"


_DATE = r"(\d{2})[ /-]?(\d{2})[ /-]?(\d{2}(?:\d{2})?)"


def _to_iso(m: re.Match) -> str:
    mm, dd, yy = m.group(1), m.group(2), m.group(3)
    if len(yy) == 2:
        yy = ("20" if int(yy) < 70 else "19") + yy
    return f"{yy}-{mm}-{dd}"


def parse_cms1500_text(text: str) -> dict[str, str]:
    """Heuristic field extraction from CMS-1500 text. Every field must be reviewed by a person."""
    row: dict[str, str] = {}
    flat = re.sub(r"[ \t]+", " ", text)
    m = re.search(r"INSURED'?S I\.?D\.? NUMBER[^\n]*\n\s*.*?([A-Z0-9]{5,20})\s*$", text, re.I | re.M)
    if m:
        row["member_id"] = m.group(1)
    npis = [n for n in re.findall(r"(?<!\d)(\d{10})(?!\d)", flat) if npi_checksum_ok(n)]
    if npis:
        row["billing_npi"] = npis[-1]  # box 33a is the last NPI on the form
        if len(npis) > 1 and npis[0] != npis[-1]:
            row["rendering_npi"] = npis[0]  # first line's 24J
    m = re.search(r"(?<!\d)(\d{2}-?\d{7})(?!\d)\s+(?:X\s+)?(?:SSN|EIN|\[?X\]?)", flat)
    if m:
        row["billing_tin"] = m.group(1).replace("-", "")
    m = re.search(r"TOTAL CHARGE[^\n]*\n.*?\$?\s*(\d{1,6})[ .](\d{2})", text, re.I | re.S)
    if m:
        row["billed_amount"] = f"{m.group(1)}.{m.group(2)}"
    m = re.search(r"PATIENT'?S ACCOUNT NO\.?[^\n]*\n\s*.*?\b([A-Z0-9-]{2,20})\b", text, re.I)
    if m:
        row["patient_account_number"] = m.group(1)
    dos = re.findall(r"(?m)^\s*1?\s*" + _DATE + r"\s+" + _DATE + r"\s+\d{2}\b", text)
    if dos:
        first = dos[0]
        row["dos_from"] = f"{('20' + first[2]) if len(first[2]) == 2 else first[2]}-{first[0]}-{first[1]}"
        row["dos_to"] = f"{('20' + first[5]) if len(first[5]) == 2 else first[5]}-{first[3]}-{first[4]}"
    cpts = re.findall(r"(?m)\b\d{2} \d{2} \d{2,4}\s+\d{2} \d{2} \d{2,4}\s+\d{2}\s+(?:[A-Z]\s+)?([0-9]{5}|[A-Z][0-9]{4})\b", text)
    if cpts:
        row["cpt_codes"] = ";".join(dict.fromkeys(cpts))
    if re.search(r"\bSelf\s*\[?\s*X", text, re.I) or re.search(r"X\s*\]?\s*Self", text, re.I):
        row["patient_is_subscriber"] = "Y"
    m = re.search(r"ORIGINAL REF\.? NO\.?[^\n]*\n.*?\b([0-9]{1,2})\s+([A-Z0-9]{6,25})\b", text, re.I)
    if m:
        row["payer_claim_number"] = m.group(2)
    return row


def parse_cms1500_pdf(data: bytes) -> dict[str, Any]:
    from claim_status_input import KEYS

    text, source = extract_text(data)
    notes: list[str] = []
    if not text:
        msg = "This PDF has no text layer"
        msg += " and OCR didn't return text." if ocr_available() else " and OCR (tesseract) isn't installed on this computer."
        msg += " Enter the claim in the template instead, or install tesseract-ocr and poppler and try again."
        raise ValueError(msg)
    pages = [p for p in text.split("\f") if p.strip()]
    rows = []
    for page in pages or [text]:
        fields = parse_cms1500_text(page)
        if len(fields) >= 2:
            rows.append({k: fields.get(k, "") for k in KEYS})
    if not rows:
        raise ValueError("Couldn't recognize a CMS-1500 in this PDF. Use the CSV/XLSX template instead.")
    notes.append(f"Read {len(rows)} claim(s) from the PDF using {source}. PDF reading is best-effort: review and complete every field (names, DOBs, payer) before submitting.")
    return {"rows": rows, "notes": notes, "extractor": source}
