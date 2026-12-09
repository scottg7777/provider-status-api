"""Synthetic CMS-1500 (02/12) forms for tests and the mock-mode demo. 100% fake data - no real patients.

make_png(values)  -> PNG bytes of a red-label / black-value scan (optionally rotated, noisy, lower dpi)
make_pdf(values)  -> a tiny text-layer PDF with the same words at the same positions
make_scan_pdf(values) -> an image-only PDF (a scan) wrapping the PNG
"""

from __future__ import annotations

import io
from typing import Any

import claim_status_ocr as o

# Fake but structurally valid (NPI Luhn-valid) identifiers.


def make_npi(first9: str) -> str:
    digits = "80840" + first9
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 0:
            n *= 2
            n = n - 9 if n > 9 else n
        total += n
    return first9 + str((10 - total % 10) % 10)


BILLING_NPI = make_npi("123456789")
RENDERING_NPI = make_npi("987654321")

DEFAULT: dict[str, Any] = {
    "payer": ["Demo Health Plan", "P.O. Box 100", "Testville, ZZ 00000"],
    "member_id": "ZZPAID12345",
    "patient_name": "Samplepatient, Jordan A",
    "patient_dob": "02 14 1988",
    "patient_sex": "F",
    "insured_name": "Samplepatient, Jordan A",
    "insured_dob": "02 14 1988",
    "insured_sex": "F",
    "relationship": "Self",
    "original_ref": "ZZ2026000111",
    "tin": "123456789",
    "account": "A1001",
    "total": "150 00",
    "billing_npi": BILLING_NPI,
    "lines": [{"from": "03 12 26", "to": "03 12 26", "cpt": "90837", "charge": "150 00", "units": "1", "npi": RENDERING_NPI}],
}


def _items(v: dict[str, Any]) -> list[tuple[str, float, float, str]]:
    """(text, left_fraction_x, center_fraction_y, kind) for every printed value; kind is 'v' (value) or 'x' (checkmark)."""
    items: list[tuple[str, float, float, str]] = []

    def at(zone: tuple[float, float, float, float], text: str, dx: float = 0.004) -> None:
        items.append((text, zone[0] + dx, (zone[1] + zone[3]) / 2, "v"))

    z = {k: val[0] for k, val in o.ZONES.items()}
    for i, line in enumerate(v["payer"]):
        x0, y0, x1, y1 = z["payer_header"]
        items.append((line, x0 + 0.1, y0 + 0.015 + i * 0.028, "v"))
    at(z["member_id"], v["member_id"])
    at(z["patient_name"], v["patient_name"])
    at(z["patient_dob"], v["patient_dob"], 0.002)
    at(z["insured_name"], v["insured_name"])
    at(z["insured_dob"], v["insured_dob"], 0.004)
    at(z["original_ref"], v["original_ref"])
    at(z["tin"], v["tin"])
    at(z["account"], v["account"])
    at(z["total_charge"], v["total"])
    at(z["billing_npi"], v["billing_npi"])
    for group, key in (("patient_sex", "patient_sex"), ("insured_sex", "insured_sex"), ("relationship", "relationship")):
        cx, cy = o.CHECKS[group][v[key]]
        items.append(("X", cx / o.REF_W - 0.006, cy / o.REF_H, "x"))
    for i, ln in enumerate(v["lines"][: o.LINE_COUNT]):
        for col in ("from", "to", "cpt", "charge", "units", "npi"):
            if ln.get(col):
                x0, y0, x1, y1 = o.line_zone(i, col)
                items.append((ln[col], x0 + 0.003, (y0 + y1) / 2, "v"))
    return items


def _merged(values: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULT, **(values or {})}


def make_png(values: dict[str, Any] | None = None, *, rotate: float = 0.0, noise: float = 0.0, width: int = 2550, jpeg: bool = False) -> bytes:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    v = _merged(values)
    W, H = 2550, 3300
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    label_font = ImageFont.load_default(size=26)
    value_font = ImageFont.load_default(size=36)
    red = (206, 48, 70)
    for word, (fx, fy) in o.ANCHORS.items():
        d.text((fx * W, fy * H), word, font=label_font, fill=red, anchor="mm")
    # empty checkboxes (red) so the form looks like a form
    for group in o.CHECKS.values():
        for cx, cy in group.values():
            d.rectangle([(cx - 6) / o.REF_W * W, (cy - 6) / o.REF_H * H, (cx + 6) / o.REF_W * W, (cy + 6) / o.REF_H * H], outline=red, width=3)
    for text, fx, fy, kind in _items(v):
        d.text((fx * W, fy * H), text, font=value_font, fill=(10, 10, 10), anchor="lm")
    if rotate:
        img = img.rotate(rotate, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    if width != W:
        img = img.resize((width, int(H * width / W)), Image.LANCZOS)
    if noise:
        arr = np.asarray(img).astype(float)
        arr += np.random.default_rng(7).normal(0, noise, arr.shape)
        img = Image.fromarray(np.clip(arr, 0, 255).astype("uint8"))
    buf = io.BytesIO()
    if jpeg:
        img.save(buf, "JPEG", quality=70)
    else:
        img.save(buf, "PNG")
    return buf.getvalue()


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf(objects: list[bytes]) -> bytes:
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def make_pdf(values: dict[str, Any] | None = None, *, pages: int = 1, pages_values: list[dict[str, Any]] | None = None) -> bytes:
    """Text-layer PDF (US Letter). One page per entry of pages_values (or 'pages' copies of the default claim)."""
    W, H = 612.0, 792.0
    page_vals = [_merged(x) for x in (pages_values or [values] * pages)]
    streams = []
    for v in page_vals:
        ops = ["BT"]
        for word, (fx, fy) in o.ANCHORS.items():
            ops.append(f"/F1 6 Tf 1 0 0 1 {fx * W - len(word) * 1.7:.1f} {H - fy * H - 2:.1f} Tm ({word}) Tj")
        for text, fx, fy, kind in _items(v):
            ops.append(f"/F1 9 Tf 1 0 0 1 {fx * W:.1f} {H - fy * H - 3:.1f} Tm ({_pdf_escape(text)}) Tj")
        ops.append("ET")
        streams.append("\n".join(ops).encode())
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(streams)))
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(streams)} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, st in enumerate(streams):
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W:.0f} {H:.0f}] /Contents {5 + 2 * i} 0 R /Resources << /Font << /F1 3 0 R >> >> >>".encode())
        objs.append(f"<< /Length {len(st)} >>\nstream\n".encode() + st + b"\nendstream")
    return _build_pdf(objs)


def make_scan_pdf(values_list: list[dict[str, Any] | None] | None = None, *, rotate: float = 0.0, width: int = 1700) -> bytes:
    """Image-only PDF (no text layer): one JPEG-free PNG page per claim, as a scanner/portal print produces."""
    from PIL import Image

    pages = [Image.open(io.BytesIO(make_png(v, rotate=rotate, width=width))).convert("RGB") for v in (values_list or [None])]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", resolution=width / 8.5, save_all=True, append_images=pages[1:])
    return buf.getvalue()


def make_demo_scan_pdf() -> bytes:
    """Three fake scanned claims for the mock-mode demo: a clean one, one with a bad NPI + fuzzy payer name, a skewed noisy dependent claim."""
    from PIL import Image

    bad_npi = BILLING_NPI[:-1] + str((int(BILLING_NPI[-1]) + 1) % 10)
    specs = [
        (None, {}),
        ({"member_id": "ZZDENIED20431", "payer": ["Sample Mutual", "P.O. Box 5", "Testville, ZZ 00000"], "billing_npi": bad_npi,
          "patient_name": "Demopatient, Riley B", "insured_name": "Demopatient, Riley B", "account": "A1002"}, {"width": 1700}),
        ({"member_id": "ZZPENDING30977", "payer": ["Zzz Unlisted Plan", "P.O. Box 9", "Testville, ZZ 00000"], "relationship": "Child",
          "patient_name": "Fakechild, Sam", "patient_sex": "M", "patient_dob": "06 15 2012", "insured_name": "Fakeparent, Pat", "insured_sex": "F",
          "account": "A1003", "total": "180 00", "lines": [{"from": "03 19 26", "to": "03 19 26", "cpt": "90834", "charge": "180 00", "units": "1", "npi": RENDERING_NPI}]},
         {"rotate": 1.4, "noise": 9, "width": 1700}),
    ]
    pages = [Image.open(io.BytesIO(make_png(v, **kw))).convert("RGB") for v, kw in specs]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", resolution=200, save_all=True, append_images=pages[1:])
    return buf.getvalue()
