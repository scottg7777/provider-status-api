"""OCR / text-layer extraction of CMS-1500 (02/12) claim forms into claim-status rows.

Pipeline per page:  render/load -> normalize (300 dpi width, deskew) -> register the form
(fit a scale+offset from printed label words) -> read each CMS-1500 box from its zone ->
validate (NPI Luhn, dates, CPT pattern, amounts) -> per-field confidence + review flags.

Text-layer PDFs use the embedded words (pdftotext -bbox) with the same zones; scanned PDFs and
image files use Tesseract (command line) on cropped zones. Nothing here logs or prints values.
OCR temp files live only in claim_status_data/ (mode 700) and are deleted after parsing.
"""

from __future__ import annotations

import csv
import io
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from clients.npi_util import npi_checksum_ok

REF_W, REF_H = 800.0, 1035.0  # reference layout coordinates (any consistent page-proportional grid)
PAGE_PX_W = 2550  # normalize pages to 300 dpi US Letter width
LOW_CONF = 85.0
TESSERACT_TIMEOUT = 25


def Z(x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float]:
    return (x0 / REF_W, y0 / REF_H, x1 / REF_W, y1 / REF_H)


# Printed label words (unique on the form) and where their centers sit, as page fractions.
ANCHORS: dict[str, tuple[float, float]] = {
    "MEDICARE": (0.0673, 0.1041), "MEDICAID": (0.1506, 0.1041), "TRICARE": (0.2329, 0.1041), "CHAMPVA": (0.3325, 0.1041),
    "RELATIONSHIP": (0.4665, 0.1736), "CONDITION": (0.4833, 0.265), "PROGRAM": (0.7857, 0.3667),
    "REFERRING": (0.1145, 0.5102), "HOSPITALIZATION": (0.6724, 0.5102), "ADDITIONAL": (0.0673, 0.5436),
    "OUTSIDE": (0.6506, 0.5436), "NATURE": (0.1329, 0.5785), "RESUBMISSION": (0.6663, 0.5785), "ORIGINAL": (0.8473, 0.5873),
    "PRIOR": (0.6445, 0.612), "SUPPLIES": (0.4784, 0.6414), "RENDERING": (0.908, 0.6491), "MODIFIER": (0.4471, 0.6615),
    "POINTER": (0.5618, 0.6589), "UNITS": (0.7512, 0.6589), "FEDERAL": (0.061, 0.8533), "ACCOUNT": (0.3669, 0.8535),
    "ACCEPT": (0.4902, 0.8535), "TOTAL": (0.6445, 0.8535), "AMOUNT": (0.7647, 0.8535), "BILLING": (0.6476, 0.8894),
    "PHYSICIAN": (0.1441, 0.8894), "LOCATION": (0.4067, 0.8894), "PLEASE": (0.3965, 0.9748), "PRINT": (0.4463, 0.9748),
}
MIN_ANCHORS = 6

# kind -> (tesseract psm, whitelist)
KINDS: dict[str, tuple[int, str | None]] = {
    "text": (7, None),
    "lines": (6, None),
    "name": (7, None),
    "id": (7, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-"),
    "digits": (7, "0123456789-"),
    "date": (7, "0123456789 /-"),
    "amount": (7, "0123456789 .,$"),
    "cpt": (7, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
}

# Field zones (reference layout coordinates). Value areas only, so printed labels stay out.
ZONES: dict[str, tuple[tuple[float, float, float, float], str]] = {
    "payer_header": (Z(95, 14, 700, 78), "lines"),
    "payer_plan": (Z(485, 383, 745, 402), "text"),
    "member_id": (Z(485, 113, 745, 133), "id"),
    "patient_name": (Z(18, 147, 300, 167), "name"),
    "patient_dob": (Z(298, 150, 396, 171), "date"),
    "insured_name": (Z(485, 147, 745, 167), "name"),
    "insured_dob": (Z(485, 314, 602, 335), "date"),
    "original_ref": (Z(598, 608, 745, 628), "id"),
    "tin": (Z(18, 889, 165, 910), "digits"),
    "account": (Z(216, 889, 360, 910), "id"),
    "total_charge": (Z(485, 895, 592, 916), "amount"),
    "billing_npi": (Z(497, 980, 592, 999), "digits"),
}
# Checkbox groups: option -> center (reference coords); half-size of the sampled square
HALF = 9.0
CHECKS: dict[str, dict[str, tuple[float, float]]] = {
    "patient_sex": {"M": (417, 165), "F": (462, 165)},
    "insured_sex": {"M": (667, 329), "F": (725, 329)},
    "relationship": {"Self": (329, 195), "Spouse": (373, 195), "Child": (417, 195), "Other": (461, 195)},
}
# Service-line table (6 lines): column zones within a row band
LINE_Y0, LINE_PITCH, LINE_HALF = 713.0, 31.1, 8.5
LINE_COLS: dict[str, tuple[float, float, str]] = {
    "from": (14, 90, "date"), "to": (93, 170, "date"), "cpt": (222, 330, "cpt"), "charge": (484, 592, "amount"),
    "units": (592, 640, "digits"), "npi": (662, 775, "digits"),
}
LINE_COUNT = 6

FIELD_ORDER = ["payer_name", "payer_id", "billing_npi", "billing_tin", "rendering_npi", "member_id", "subscriber_first_name",
               "subscriber_last_name", "subscriber_dob", "subscriber_gender", "patient_is_subscriber", "patient_first_name",
               "patient_last_name", "patient_dob", "patient_gender", "dos_from", "dos_to", "billed_amount", "patient_account_number",
               "payer_claim_number", "cpt_codes"]


# ------------------------------------------------------------------ small parsers / validators
def clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("|", " ")).strip()


US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def fix_state_suffix(name: str) -> str:
    """OCR reads a trailing state code like MI as 'Ml' (lower-case L); restore it when it maps to a state."""
    m = re.search(r"\s([A-Za-z]{2})$", name or "")
    if not m:
        return name
    code = m.group(1)
    fixed = code.upper().replace("L", "I") if code.upper() not in US_STATES else code.upper()
    if fixed in US_STATES and code != fixed and (code[0].isupper() or code == code.upper()):
        return name[: m.start(1)] + fixed
    return name


def choose_payer_name(header_lines: list[str], header_conf: float, plan_text: str | None, plan_conf: float) -> tuple[str, float]:
    """Payer name from the carrier block (top right) cross-checked with box 11c (insurance plan name).

    Keeps the FULL name including a trailing state ('Blue Cross Blue Shield MI'): a state code that OCR put on its own
    line is re-attached, and when box 11c is the carrier name plus extra words (a state), the longer, consistent name wins."""
    raw = [clean(h) for h in header_lines if clean(h)]
    lines: list[str] = []
    for h in raw:
        if re.search(r"(?i)page\s*\d|pica|^\W*1500\W*$", h):
            continue
        if len(re.sub(r"[^A-Za-z]", "", h)) >= 3:
            lines.append(h)
        elif lines and re.fullmatch(r"[A-Za-z]{2}", re.sub(r"[^A-Za-z]", "", h) or "") and re.sub(r"[^A-Za-z]", "", h).upper().replace("L", "I") in US_STATES \
                and not re.search(r"\s[A-Za-z]{2}$", lines[-1]) and len(lines) == 1:
            lines[-1] = lines[-1] + " " + re.sub(r"[^A-Za-z]", "", h)  # a lone state code that wrapped onto its own line
    plan = clean(plan_text or "")
    name, conf = ("", 0.0)
    if lines:
        name, conf = clean(lines[0]), header_conf
    elif plan:
        name, conf = plan, plan_conf
    name = fix_state_suffix(name)
    if plan and name:
        plan_fixed = fix_state_suffix(plan)
        a, b = re.sub(r"[^a-z0-9]", "", name.lower()), re.sub(r"[^a-z0-9]", "", plan_fixed.lower())
        if b.startswith(a) and len(b) > len(a):  # 11c = carrier name + state / extra words that the carrier block lost
            name, conf = plan_fixed, min(conf, plan_conf) if plan_conf else conf
    return name, conf


def parse_date_parts(text: str, *, dob: bool, today: date | None = None) -> date | None:
    today = today or date.today()
    s = (text or "").strip()
    m = re.search(r"(\d{1,2})\D+(\d{1,2})\D+(\d{4}|\d{2})\b", s)
    if m:
        mm, dd, yy = m.group(1), m.group(2), m.group(3)
    else:
        digits = re.sub(r"\D", "", s)
        if len(digits) == 8:
            mm, dd, yy = digits[:2], digits[2:4], digits[4:]
        elif len(digits) == 6:
            mm, dd, yy = digits[:2], digits[2:4], digits[4:]
        else:
            return None
    y = int(yy)
    if len(yy) == 2:
        cutoff = today.year % 100
        y = (2000 + y) if (y <= cutoff or not dob) else (1900 + y)
    try:
        return date(y, int(mm), int(dd))
    except ValueError:
        return None


def parse_amount_text(text: str) -> float | None:
    s = (text or "").replace("$", "").replace(",", "").strip()
    m = re.fullmatch(r"(\d{1,7})[ .](\d{2})", s)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    if re.fullmatch(r"\d{1,7}", s):  # dollars only (cents column unread) - caller flags
        return None
    return None


NAME_SUFFIX = {"JR", "SR", "II", "III", "IV"}


def split_name(text: str) -> tuple[str, str]:
    s = clean(text).strip(",; ")
    if not s:
        return "", ""
    if "," in s:
        parts = [p.strip() for p in s.split(",") if p.strip()]
        last = parts[0]
        first_tokens = (parts[1].split() if len(parts) > 1 else [])
    else:
        toks = s.split()
        first_tokens, last = toks[:-1], (toks[-1] if toks else "")
    last_toks = [t for t in last.split() if t.strip(".").upper() not in NAME_SUFFIX]
    last = " ".join(last_toks)
    if len(first_tokens) > 1 and len(first_tokens[-1].strip(".")) <= 1:
        first_tokens = first_tokens[:-1]
    return (first_tokens[0] if first_tokens else ""), last


def name_ok(first: str, last: str) -> bool:
    return bool(first and last) and bool(re.fullmatch(r"[A-Za-z][A-Za-z'\-. ]*", first)) and bool(re.fullmatch(r"[A-Za-z][A-Za-z'\-. ]*", last))


# ------------------------------------------------------------------ pages
@dataclass
class Read:
    text: str
    conf: float


@dataclass
class Transform:
    ax: float = 1.0
    bx: float = 0.0
    ay: float = 1.0
    by: float = 0.0
    anchors: int = 0
    ok: bool = False

    def pt(self, x: float, y: float) -> tuple[float, float]:
        return self.ax * x + self.bx, self.ay * y + self.by

    def zone(self, z: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        x0, y0 = self.pt(z[0], z[1])
        x1, y1 = self.pt(z[2], z[3])
        return x0, y0, x1, y1


def fit_transform(found: list[tuple[float, float, float, float]]) -> Transform:
    """found = [(expected_x, expected_y, actual_x, actual_y)] in page fractions. Robust 1-D linear fits."""
    pts = list(found)
    if len(pts) < MIN_ANCHORS:
        return Transform(anchors=len(pts))
    for _ in range(4):
        n = len(pts)
        if n < MIN_ANCHORS:
            return Transform(anchors=n)
        def fit(idx_e: int, idx_a: int) -> tuple[float, float]:
            es = [p[idx_e] for p in pts]
            as_ = [p[idx_a] for p in pts]
            me, ma = sum(es) / n, sum(as_) / n
            var = sum((e - me) ** 2 for e in es)
            if var < 1e-6:
                return 1.0, ma - me
            a = sum((e - me) * (x - ma) for e, x in zip(es, as_)) / var
            return a, ma - a * me
        ax, bx = fit(0, 2)
        ay, by = fit(1, 3)
        res = [max(abs(ax * p[0] + bx - p[2]), abs(ay * p[1] + by - p[3])) for p in pts]
        worst = max(res)
        if worst < 0.006 or len(pts) <= MIN_ANCHORS:
            break
        pts = [p for p, r in zip(pts, res) if r < worst]
    ok = 0.85 < ax < 1.15 and 0.85 < ay < 1.15 and max(res) < 0.02
    return Transform(ax, bx, ay, by, len(pts), ok)


def match_anchors(words: list[tuple[str, float, float]]) -> list[tuple[float, float, float, float]]:
    """words = [(TEXT_UPPER, cx, cy)] page fractions. Pair each anchor with its nearest same-text word."""
    found = []
    for token, (ex, ey) in ANCHORS.items():
        cands = [(abs(cx - ex) + abs(cy - ey), cx, cy) for t, cx, cy in words if t == token]
        if not cands:
            continue
        d, cx, cy = min(cands)
        if d < 0.12:
            found.append((ex, ey, cx, cy))
    return found


class Page:
    """Common interface: .words (for registration), .read(zone,kind), .ink(zone), .transform."""

    transform: Transform
    source: str = ""

    def read(self, zone: tuple[float, float, float, float], kind: str, *, retry: bool = False) -> Read:
        raise NotImplementedError

    def ink(self, cx: float, cy: float) -> float:
        raise NotImplementedError


class TextPage(Page):
    source = "text layer"

    def __init__(self, words: list[tuple[str, float, float, float, float]]):
        # words: (text, x0, y0, x1, y1) as page fractions
        self.words = words
        self.transform = fit_transform(match_anchors([(t.upper().strip(".:,"), (x0 + x1) / 2, (y0 + y1) / 2) for t, x0, y0, x1, y1 in words]))

    def _in(self, z: tuple[float, float, float, float]) -> list[tuple[str, float, float]]:
        x0, y0, x1, y1 = self.transform.zone(z)
        out = []
        for t, a, b, c, d in self.words:
            cx, cy = (a + c) / 2, (b + d) / 2
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                out.append((t, cx, cy))
        return out

    def read(self, zone, kind, *, retry=False) -> Read:
        ws = self._in(zone)
        if not ws:
            return Read("", 0.0)
        lines: list[list[tuple[str, float, float]]] = []
        for w in sorted(ws, key=lambda w: (round(w[2], 3), w[1])):
            if lines and abs(lines[-1][0][2] - w[2]) < 0.006:
                lines[-1].append(w)
            else:
                lines.append([w])
        text = "\n".join(" ".join(t for t, _, _ in sorted(l, key=lambda w: w[1])) for l in lines)
        return Read(text if kind == "lines" else text.replace("\n", " "), 99.0)

    def ink(self, cx: float, cy: float) -> float:
        half_x, half_y = HALF / REF_W, HALF / REF_H
        x, y = self.transform.pt(cx / REF_W, cy / REF_H)
        hits = [t for t, a, b, c, d in self.words if t.strip().upper() in {"X", "×", "✓", "✔"} and abs((a + c) / 2 - x) <= half_x * 1.4 and abs((b + d) / 2 - y) <= half_y * 1.4]
        return 1.0 if hits else 0.0


class OcrPage(Page):
    source = "OCR"

    def __init__(self, img_bgr, *, pool: ThreadPoolExecutor | None = None):
        import cv2
        import numpy as np

        self.cv2, self.np = cv2, np
        img = img_bgr
        h, w = img.shape[:2]
        if w != PAGE_PX_W:
            scale = PAGE_PX_W / w
            img = cv2.resize(img, (PAGE_PX_W, int(h * scale)), interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        # Red channel: red form ink (labels, boxes, shading) vanishes; black/blue entries stay dark.
        red = img[:, :, 2].copy() if img.ndim == 3 else gray.copy()
        angle = estimate_skew(gray)
        self.skew = angle
        if abs(angle) > 0.15:
            gray, red = (rotate(gray, angle), rotate(red, angle))
        self.gray, self.red = gray, red
        self.h, self.w = gray.shape[:2]
        words = self._page_words(gray)
        self.words = words
        self.transform = fit_transform(match_anchors(words))
        self.pool = pool

    def _page_words(self, gray) -> list[tuple[str, float, float]]:
        rows = tesseract_tsv(gray, psm=11, whitelist=None)
        out = []
        for r in rows:
            t = (r["text"] or "").strip()
            if not t:
                continue
            cx = (int(r["left"]) + int(r["width"]) / 2) / self.w
            cy = (int(r["top"]) + int(r["height"]) / 2) / self.h
            out.append((re.sub(r"[^A-Z]", "", t.upper()), cx, cy))
        return out

    def _crop(self, z, src=None, pad: int = 6):
        x0, y0, x1, y1 = self.transform.zone(z)
        a, b = max(0, int(x0 * self.w) - pad), max(0, int(y0 * self.h) - pad)
        c, d = min(self.w, int(x1 * self.w) + pad), min(self.h, int(y1 * self.h) + pad)
        return (self.red if src is None else src)[b:d, a:c]

    def read(self, zone, kind, *, retry=False) -> Read:
        psm, wl = KINDS[kind]
        crop = self._crop(zone)
        if crop.size == 0:
            return Read("", 0.0)
        variants = [prep_crop(self.cv2, self.np, crop, mode=0)]
        if retry:
            variants += [prep_crop(self.cv2, self.np, crop, mode=1), prep_crop(self.cv2, self.np, crop, mode=2)]
        best = Read("", 0.0)
        for v in variants:
            rows = tesseract_tsv(v, psm=psm, whitelist=wl)
            words = [(r["text"].strip(), float(r["conf"])) for r in rows if r["text"] and r["text"].strip() and float(r["conf"]) >= 0]
            if not words:
                continue
            if kind == "lines":
                text = group_lines(rows)
            else:
                text = " ".join(t for t, _ in words)
            conf = sum(c for _, c in words) / len(words)
            if conf > best.conf or not best.text:
                best = Read(text, conf)
            if not retry:
                break
        return best

    def ink(self, cx: float, cy: float) -> float:
        half_x, half_y = HALF / REF_W, HALF / REF_H
        x0, y0, x1, y1 = self.transform.zone((cx / REF_W - half_x, cy / REF_H - half_y, cx / REF_W + half_x, cy / REF_H + half_y))
        patch = self.red[int(y0 * self.h):int(y1 * self.h), int(x0 * self.w):int(x1 * self.w)]
        if patch.size == 0:
            return 0.0
        return float((patch < 140).mean())


def group_lines(rows: list[dict[str, str]]) -> str:
    lines: dict[tuple[str, str, str], list[str]] = {}
    for r in rows:
        if r["text"] and r["text"].strip() and float(r["conf"]) >= 0:
            lines.setdefault((r["block_num"], r["par_num"], r["line_num"]), []).append(r["text"].strip())
    return "\n".join(" ".join(v) for v in lines.values())


def prep_crop(cv2, np, crop, *, mode: int):
    g = crop
    if mode == 1:  # Otsu binarization, thin lines removed
        _, g = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    elif mode == 2:  # 1.6x upscale with smoothing
        g = cv2.resize(g, None, fx=1.6, fy=1.6, interpolation=cv2.INTER_CUBIC)
    # drop long ruled lines that would read as I / l / 1
    inv = 255 - g
    h, w = g.shape[:2]
    if h > 20 and w > 60:
        horiz = cv2.morphologyEx(inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, w // 2), 1)))
        vert = cv2.morphologyEx(inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(25, int(h * 0.8)))))
        lines = cv2.bitwise_or(horiz, vert)
        g = cv2.add(g, cv2.dilate(lines, np.ones((3, 3), np.uint8)))
    return cv2.copyMakeBorder(g, 14, 14, 14, 14, cv2.BORDER_CONSTANT, value=255)


def rotate(img, angle: float):
    import cv2

    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=255)


def estimate_skew(gray) -> float:
    """Degrees to rotate (cv2 convention) to make ruled lines horizontal; projection profile on a downscale."""
    import cv2
    import numpy as np

    small = cv2.resize(gray, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    bw = (small < 170).astype(np.uint8)
    if bw.sum() < 500:
        return 0.0
    h, w = bw.shape
    best, best_score = 0.0, -1.0
    for step, rng in ((0.5, np.arange(-5, 5.01, 0.5)), (0.1, None)):
        angles = rng if rng is not None else np.arange(best - 0.5, best + 0.51, 0.1)
        for a in angles:
            m = cv2.getRotationMatrix2D((w / 2, h / 2), float(a), 1.0)
            r = cv2.warpAffine(bw, m, (w, h), flags=cv2.INTER_NEAREST)
            prof = r.sum(axis=1).astype(float)
            score = float(np.sum(np.diff(prof) ** 2))
            if score > best_score:
                best, best_score = float(a), score
    return best


def _tesseract_bin() -> str | None:
    return shutil.which("tesseract")


def tesseract_tsv(img, *, psm: int, whitelist: str | None) -> list[dict[str, str]]:
    import cv2

    ok, buf = cv2.imencode(".png", img)
    if not ok:
        return []
    cmd = [_tesseract_bin() or "tesseract", "-", "-", "--psm", str(psm), "-c", "load_system_dawg=0", "-c", "load_freq_dawg=0"]
    if whitelist:
        cmd += ["-c", f"tessedit_char_whitelist={whitelist}"]
    cmd += ["tsv"]
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    try:
        res = subprocess.run(cmd, input=buf.tobytes(), capture_output=True, timeout=TESSERACT_TIMEOUT, env=env)
    except (subprocess.TimeoutExpired, OSError):
        return []
    return [r for r in csv.DictReader(io.StringIO(res.stdout.decode("utf-8", "replace")), delimiter="\t", quoting=csv.QUOTE_NONE)
            if r.get("level") == "5"]


def ocr_available() -> bool:
    """Tesseract binary plus the Python imaging libraries (opencv, numpy, pillow) are present."""
    if not _tesseract_bin():
        return False
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


def poppler_available() -> bool:
    return bool(shutil.which("pdftoppm"))


# ------------------------------------------------------------------ field extraction
@dataclass
class F:
    value: str = ""
    conf: float = 0.0
    reason: str = ""

    @property
    def flagged(self) -> bool:
        return bool(self.reason) or self.conf < LOW_CONF or not self.value


def _digits_only(text: str) -> str:
    t = (text or "").upper().replace("O", "0").replace("I", "1").replace("L", "1").replace("S", "5").replace("B", "8")
    return re.sub(r"\D", "", t)


def read_npi(page: Page, zone) -> F:
    best = F()
    for retry in (False, True):
        r = page.read(zone, "digits", retry=retry)
        digits = _digits_only(r.text)
        m = re.search(r"\d{10}", digits)
        if m and npi_checksum_ok(m.group(0)):
            return F(m.group(0), max(r.conf, 97.0))
        if r.conf >= best.conf:
            best = F(m.group(0) if m else digits, min(r.conf, 40.0), "NPI failed the checksum - verify against the form" if digits else "NPI not read")
        if isinstance(page, TextPage):
            break
    return best


def read_date(page: Page, zone, *, dob: bool, label: str) -> tuple[F, date | None]:
    r = page.read(zone, "date")
    d = parse_date_parts(r.text, dob=dob)
    if (d is None or r.conf < LOW_CONF) and isinstance(page, OcrPage):
        r2 = page.read(zone, "date", retry=True)
        d2 = parse_date_parts(r2.text, dob=dob)
        if (d2 and not d) or (d2 and r2.conf > r.conf) or (not d and r2.conf > r.conf):
            r, d = r2, d2
    if d is None:
        return F("", r.conf, f"{label} not read" if not r.text.strip() else f"{label} isn't a valid date"), None
    today = date.today()
    reason = ""
    if d > today:
        reason = f"{label} is in the future"
    elif dob and d.year < 1900:
        reason = f"{label} looks wrong"
    elif not dob and d.year < 2000:
        reason = f"{label} looks wrong"
    return F(d.isoformat(), min(r.conf, 40.0) if reason else r.conf, reason), d


def read_id(page: Page, zone, *, label: str, pattern: str = r"[A-Z0-9][A-Z0-9\-]{2,29}", upper: bool = True) -> F:
    r = page.read(zone, "id", retry=False)
    txt = re.sub(r"\s+", "", r.text)
    txt = txt.upper() if upper else txt
    if (not re.fullmatch(pattern, txt) or r.conf < LOW_CONF) and isinstance(page, OcrPage):
        r2 = page.read(zone, "id", retry=True)
        t2 = re.sub(r"\s+", "", r2.text).upper()
        if r2.conf > r.conf and t2:
            r, txt = r2, t2
    if not txt:
        return F("", r.conf, f"{label} not read")
    if not re.fullmatch(pattern, txt):
        return F(txt, min(r.conf, 50.0), f"{label} has an unexpected format")
    return F(txt, r.conf)


def read_check(page: Page, group: str) -> tuple[str, float, str]:
    inks = {opt: page.ink(*pos) for opt, pos in CHECKS[group].items()}
    ranked = sorted(inks.items(), key=lambda kv: kv[1], reverse=True)
    top, second = ranked[0], ranked[1]
    if isinstance(page, TextPage):
        return (top[0], 99.0, "") if top[1] > 0 else ("", 0.0, "no box is marked")
    if top[1] < 0.03:
        return "", 20.0, "no box is marked"
    ratio = second[1] / top[1] if top[1] else 1.0
    if ratio > 0.6:
        return top[0], 40.0, "more than one box looks marked"
    conf = max(60.0, min(99.0, 99.0 - 60.0 * ratio))
    return top[0], conf, ""


def read_amount(page: Page, zone, label: str) -> tuple[F, float | None]:
    r = page.read(zone, "amount")
    amt = parse_amount_text(r.text)
    if amt is None and isinstance(page, OcrPage):
        r2 = page.read(zone, "amount", retry=True)
        a2 = parse_amount_text(r2.text)
        if a2 is not None or r2.conf > r.conf:
            r, amt = r2, a2
    if amt is None:
        return F("", r.conf, f"{label} not read as dollars and cents"), None
    return F(f"{amt:.2f}", r.conf), amt


def line_zone(i: int, col: str) -> tuple[float, float, float, float]:
    x0, x1, _ = LINE_COLS[col]
    cy = LINE_Y0 + LINE_PITCH * i
    return Z(x0, cy - LINE_HALF, x1, cy + LINE_HALF)


def read_cpt(page: Page, zone) -> tuple[str, float]:
    r = page.read(zone, "cpt")
    t = re.sub(r"[^A-Z0-9]", "", r.text.upper())
    m = re.search(r"([0-9]{5}|[A-Z][0-9]{4})", t)
    if m:
        return m.group(1), r.conf
    return "", r.conf


def extract_claim(page: Page, *, pool: ThreadPoolExecutor | None = None) -> dict[str, Any]:
    """Read one CMS-1500 page. Returns {data, fields:{key:{confidence,flagged,reason}}, layout_ok, anchors}."""
    fields: dict[str, F] = {}
    layout_note = "" if page.transform.ok else "form layout could not be aligned - every field needs checking"

    def run(name, fn):
        return name, fn()

    tasks = {
        "member": lambda: read_id(page, ZONES["member_id"][0], label="Insured ID", pattern=r"[A-Z0-9][A-Z0-9\-]{3,24}"),
        "billing_npi": lambda: read_npi(page, ZONES["billing_npi"][0]),
        "tin": lambda: read_id(page, ZONES["tin"][0], label="Tax ID", pattern=r"\d{9}|\d{2}-\d{7}"),
        "account": lambda: read_id(page, ZONES["account"][0], label="Patient account no.", pattern=r"[A-Z0-9][A-Z0-9\-]{0,24}"),
        "orig_ref": lambda: read_id(page, ZONES["original_ref"][0], label="Original ref. no.", pattern=r"[A-Z0-9][A-Z0-9\-]{3,29}"),
        "pat_name": lambda: page.read(ZONES["patient_name"][0], "name"),
        "ins_name": lambda: page.read(ZONES["insured_name"][0], "name"),
        "pat_dob": lambda: read_date(page, ZONES["patient_dob"][0], dob=True, label="Patient DOB"),
        "ins_dob": lambda: read_date(page, ZONES["insured_dob"][0], dob=True, label="Insured DOB"),
        "payer_header": lambda: page.read(ZONES["payer_header"][0], "lines"),
        "payer_plan": lambda: page.read(ZONES["payer_plan"][0], "text"),
        "total": lambda: read_amount(page, ZONES["total_charge"][0], "Total charge"),
        "pat_sex": lambda: read_check(page, "patient_sex"),
        "ins_sex": lambda: read_check(page, "insured_sex"),
        "rel": lambda: read_check(page, "relationship"),
    }
    for i in range(LINE_COUNT):
        for col in ("from", "to", "cpt", "charge", "npi"):
            tasks[f"L{i}_{col}"] = (lambda i=i, col=col: _line_read(page, i, col))
    if pool is not None and isinstance(page, OcrPage):
        futs = {k: pool.submit(fn) for k, fn in tasks.items()}
        res = {k: f.result() for k, f in futs.items()}
    else:
        res = {k: fn() for k, fn in tasks.items()}

    f = fields
    f["member_id"] = res["member"]
    f["billing_npi"] = res["billing_npi"]
    tin = res["tin"]
    if tin.value:
        tin.value = re.sub(r"\D", "", tin.value)
    f["billing_tin"] = tin
    f["patient_account_number"] = res["account"]
    f["payer_claim_number"] = res["orig_ref"]
    if not f["payer_claim_number"].value:  # the original ref. no. is optional
        f["payer_claim_number"] = F("", 100.0)

    # names
    pr, ir = res["pat_name"], res["ins_name"]
    pf, pl = split_name(pr.text)
    inf, il = split_name(ir.text)
    f["patient_first_name"] = F(pf, pr.conf, "" if name_ok(pf, pl) or not (pf or pl) else "Patient name has unexpected characters")
    f["patient_last_name"] = F(pl, pr.conf, "" if pl else "Patient name not read")
    f["subscriber_first_name"] = F(inf, ir.conf, "" if name_ok(inf, il) or not (inf or il) else "Insured name has unexpected characters")
    f["subscriber_last_name"] = F(il, ir.conf, "" if il else "Insured name not read")
    if not pf:
        f["patient_first_name"].reason = f["patient_first_name"].reason or "Patient first name not read"
    if not inf:
        f["subscriber_first_name"].reason = f["subscriber_first_name"].reason or "Insured first name not read"

    # dates / sex
    f["patient_dob"], _ = res["pat_dob"]
    f["subscriber_dob"], _ = res["ins_dob"]
    for key, rk, label in (("patient_gender", "pat_sex", "Patient sex"), ("subscriber_gender", "ins_sex", "Insured sex")):
        v, c, why = res[rk]
        f[key] = F(v, c, f"{label}: {why}" if why else "")
    rel, rc, rwhy = res["rel"]
    f["patient_is_subscriber"] = F({"Self": "Y"}.get(rel, "N") if rel else "", rc, f"Relationship: {rwhy}" if rwhy else "")
    f["_relationship_option"] = F(rel, rc)

    # service lines
    lines = []
    for i in range(LINE_COUNT):
        cpt, cc = res[f"L{i}_cpt"]
        charge, ch = res[f"L{i}_charge"]
        d_from, d_to = res[f"L{i}_from"], res[f"L{i}_to"]
        if not cpt and not charge.value and not d_from[0].value:
            continue
        lines.append({"cpt": (cpt, cc), "charge": charge, "amount": ch, "from": d_from, "to": d_to, "npi": res[f"L{i}_npi"]})
    cpts = []
    cpt_conf = 100.0
    cpt_reason = ""
    for ln in lines:
        c, cf = ln["cpt"]
        if c:
            cpts.append(c)
            cpt_conf = min(cpt_conf, cf)
        else:
            cpt_reason = "A service line's CPT/HCPCS code couldn't be read"
    f["cpt_codes"] = F(";".join(dict.fromkeys(cpts)), cpt_conf if cpts else 0.0, cpt_reason if cpts else "No CPT/HCPCS code read")
    froms = [(ln["from"][1], ln["from"][0]) for ln in lines if ln["from"][1]]
    tos = [(ln["to"][1], ln["to"][0]) for ln in lines if ln["to"][1]]
    f["dos_from"] = min(froms, key=lambda x: x[0])[1] if froms else F("", 0.0, "Date of service not read")
    f["dos_to"] = max(tos, key=lambda x: x[0])[1] if tos else (F(f["dos_from"].value, f["dos_from"].conf) if froms else F("", 0.0, "Date of service not read"))
    if lines and any(not ln["from"][1] for ln in lines):
        f["dos_from"] = F(f["dos_from"].value, min(f["dos_from"].conf, 60.0), "A service line's date couldn't be read")
    # rendering NPI: first line's NPI (24J)
    npis = [ln["npi"] for ln in lines if ln["npi"].value]
    f["rendering_npi"] = npis[0] if npis else F("", 100.0)  # optional
    # charges
    total, tamt = res["total"]
    line_sum = sum(ln["amount"] for ln in lines if ln["amount"] is not None)
    if lines and all(ln["amount"] is not None for ln in lines) and tamt is not None and abs(line_sum - tamt) > 0.005:
        total = F(total.value, min(total.conf, 40.0), "Total charge doesn't equal the sum of the service lines")
    if tamt is None and lines and all(ln["amount"] is not None for ln in lines):
        total = F(f"{line_sum:.2f}", min(50.0, 50.0), "Total charge not read; used the sum of the service lines")
    f["billed_amount"] = total

    # payer
    name, conf = choose_payer_name((res["payer_header"].text or "").split("\n"), res["payer_header"].conf, res["payer_plan"].text, res["payer_plan"].conf)
    f["payer_name"] = F(name, conf, "" if name else "Payer name not read (enter the payer name or ID)")
    f["payer_id"] = F("", 100.0)

    # relationship consistency: dependent needs patient name; self copies patient fields to subscriber when blank
    if layout_note:
        for k, v in f.items():
            if not k.startswith("_") and not v.reason and v.value:
                v.reason = layout_note
    data = {k: v.value for k, v in f.items() if not k.startswith("_")}
    if f["patient_is_subscriber"].value == "Y":
        data["patient_first_name"] = data["patient_last_name"] = ""
        data["patient_dob"] = data["patient_dob"]  # kept: used as the subscriber DOB when box 11a is blank
    out_fields = {k: {"confidence": round(v.conf), "flagged": v.flagged, "reason": v.reason or ("Low confidence" if v.value and v.conf < LOW_CONF else "")}
                  for k, v in f.items() if not k.startswith("_")}
    # optional fields aren't flagged when empty
    for k in ("billing_tin", "rendering_npi", "payer_claim_number", "payer_id", "subscriber_dob", "subscriber_gender", "patient_dob", "patient_gender",
              "patient_first_name", "patient_last_name"):
        if not data.get(k) and not f[k].reason:
            out_fields[k]["flagged"] = False
    if f["patient_is_subscriber"].value == "Y":
        for k in ("patient_first_name", "patient_last_name", "patient_gender"):
            out_fields[k] = {"confidence": 100, "flagged": False, "reason": ""}
    if not page.transform.ok:  # registration failed: nothing on this page can be trusted
        for k, v in out_fields.items():
            v["flagged"] = True
            v["reason"] = v["reason"] or layout_note or "Form layout not recognised"
    return {"data": data, "fields": out_fields, "layout_ok": page.transform.ok, "anchors": page.transform.anchors, "lines": len(lines)}


def _line_read(page: Page, i: int, col: str):
    z = line_zone(i, col)
    kind = LINE_COLS[col][2]
    if col in ("from", "to"):
        f, d = read_date(page, z, dob=False, label="Service date")
        return f, d
    if col == "cpt":
        return read_cpt(page, z)
    if col == "charge":
        f, a = read_amount(page, z, "Line charge")
        return f, a
    if col == "npi":
        r = page.read(z, "digits")
        digits = _digits_only(r.text)
        m = re.search(r"\d{10}", digits)
        if m and npi_checksum_ok(m.group(0)):
            return F(m.group(0), max(r.conf, 97.0))
        if m or digits:
            return F(m.group(0) if m else digits, min(r.conf, 40.0), "Rendering NPI failed the checksum - verify against the form")
        return F("", 100.0)
    return page.read(z, kind)


# ------------------------------------------------------------------ loading pages
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp")


def data_dir() -> str:
    import claim_status_store as store

    return str(store.data_dir())


def pdf_text_pages(data: bytes) -> list[TextPage] | None:
    """Pages from the PDF text layer, or None when the PDF has (almost) no text."""
    if not shutil.which("pdftotext"):
        return None
    tmp = tempfile.mkdtemp(prefix="ocr_", dir=data_dir())
    try:
        os.chmod(tmp, 0o700)
        src = os.path.join(tmp, "in.pdf")
        fd = os.open(src, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        res = subprocess.run(["pdftotext", "-bbox", src, "-"], capture_output=True, timeout=90)
        html = res.stdout.decode("utf-8", "replace")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    pages = []
    import html as htmllib

    for pm in re.finditer(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', html, re.S):
        pw, ph = float(pm.group(1)), float(pm.group(2))
        words = []
        for wm in re.finditer(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', pm.group(3)):
            x0, y0, x1, y1 = (float(wm.group(i)) for i in (1, 2, 3, 4))
            words.append((htmllib.unescape(wm.group(5)), x0 / pw, y0 / ph, x1 / pw, y1 / ph))
        pages.append(TextPage(words))
    total = sum(len(p.words) for p in pages)
    if not pages or total < 40:
        return None
    return pages


MAX_PAGES = 60  # per file; keeps one upload from tying up the machine


def iter_pdf_images(data: bytes, dpi: int = 300):
    """Rasterize a PDF with pdftoppm into a private temp dir and yield one page image at a time.
    The temp dir (inside the 0700 claim_status_data folder) is always deleted when the generator ends."""
    import cv2

    if not poppler_available():
        raise ValueError("Reading scanned PDFs needs poppler (pdftoppm). Install it (macOS: brew install poppler) or use the CSV/XLSX template.")
    tmp = tempfile.mkdtemp(prefix="ocr_", dir=data_dir())
    try:
        os.chmod(tmp, 0o700)
        src = os.path.join(tmp, "in.pdf")
        fd = os.open(src, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        subprocess.run(["pdftoppm", "-r", str(dpi), "-l", str(MAX_PAGES), "-png", src, os.path.join(tmp, "pg")], capture_output=True, timeout=600, check=False)
        for name in sorted(os.listdir(tmp)):
            if name.startswith("pg") and name.endswith(".png"):
                path = os.path.join(tmp, name)
                os.chmod(path, 0o600)
                im = cv2.imread(path, cv2.IMREAD_COLOR)
                os.remove(path)
                if im is not None:
                    yield im
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def iter_image_pages(data: bytes):
    import cv2
    import numpy as np
    from PIL import Image, ImageSequence

    try:
        im = Image.open(io.BytesIO(data))
        frames = list(ImageSequence.Iterator(im))[:MAX_PAGES]
    except Exception as exc:
        raise ValueError("Couldn't open this image file.") from exc
    for frame in frames:
        yield cv2.cvtColor(np.array(frame.convert("RGB")), cv2.COLOR_RGB2BGR)


def extract_document(filename: str, data: bytes) -> dict[str, Any]:
    """PDF or image -> {rows:[{data, fields, page, layout_ok, lines}], notes:[...], extractor}.
    Text-layer PDFs use the text layer; scans / photos / images use OCR. Nothing here logs extracted text."""
    name = (filename or "").lower()
    base = os.path.basename(filename or "file")
    is_pdf = name.endswith(".pdf") or data[:5] == b"%PDF-"
    notes: list[str] = []
    rows: list[dict[str, Any]] = []

    def handle(n: int, page: Page, pool) -> None:
        if page.transform.anchors < MIN_ANCHORS:
            notes.append(f"Page {n} of {base} doesn't look like a CMS-1500 and was skipped.")
            return
        res = extract_claim(page, pool=pool)
        if not any(res["data"].get(k) for k in ("member_id", "cpt_codes", "billing_npi")):
            notes.append(f"Page {n} of {base} had no claim data and was skipped.")
            return
        rows.append({"data": res["data"], "fields": res["fields"], "page": n, "layout_ok": res["layout_ok"], "lines": res["lines"]})

    text_pages = pdf_text_pages(data) if is_pdf else None
    if text_pages:
        extractor = "text layer"
        for n, page in enumerate(text_pages[:MAX_PAGES], start=1):
            handle(n, page, None)
    else:
        extractor = "OCR"
        if not ocr_available():
            raise ValueError("This file is a scan and needs OCR, but Tesseract isn't installed. Install it (macOS: brew install tesseract poppler; "
                             "Ubuntu: apt install tesseract-ocr poppler-utils) or use the CSV/XLSX template.")
        images = iter_pdf_images(data) if is_pdf else iter_image_pages(data)
        seen = 0
        with ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 2)) as pool:
            for n, im in enumerate(images, start=1):
                seen = n
                handle(n, OcrPage(im), pool)
                del im
        if not seen:
            raise ValueError("No pages could be read from this file.")
    if not rows:
        raise ValueError("Couldn't recognize a CMS-1500 claim form in this file. Use a straight, complete scan at 200-300 dpi, or the CSV/XLSX template.")
    return {"rows": rows, "notes": notes, "extractor": extractor}
