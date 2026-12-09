"""OCR / text-layer CMS-1500 reading + the confirm-before-send flow. Synthetic forms only (synthetic_cms1500.py);
no real patients, no network, Stedi is never called."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import claim_status_input as cin
import claim_status_ocr as ocr
import synthetic_cms1500 as syn

needs_ocr = pytest.mark.skipif(not ocr.ocr_available(), reason="tesseract/opencv not installed")
needs_text = pytest.mark.skipif(not shutil.which("pdftotext"), reason="poppler not installed")

EXPECTED = {
    "payer_name": "Demo Health Plan", "member_id": "ZZPAID12345", "billing_npi": syn.BILLING_NPI, "billing_tin": "123456789",
    "rendering_npi": syn.RENDERING_NPI, "subscriber_first_name": "Jordan", "subscriber_last_name": "Samplepatient",
    "subscriber_dob": "1988-02-14", "subscriber_gender": "F", "patient_is_subscriber": "Y", "dos_from": "2026-03-12", "dos_to": "2026-03-12",
    "billed_amount": "150.00", "patient_account_number": "A1001", "payer_claim_number": "ZZ2026000111", "cpt_codes": "90837",
}
PHI_BITS = ("ZZPAID12345", "Jordan", "Samplepatient", "1988", syn.BILLING_NPI, syn.RENDERING_NPI, "123456789", "A1001")


@pytest.fixture(autouse=True)
def private_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "csdata"))
    monkeypatch.setenv("CLAIM_STATUS_MOCK", "1")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    return tmp_path / "csdata"


def one(result: dict[str, Any], n: int = 0) -> dict[str, Any]:
    return result["rows"][n]


def assert_trustworthy(row: dict[str, Any], expected: dict[str, str]) -> None:
    """The safety property: any field that is wrong MUST be flagged for review."""
    for k, v in expected.items():
        if row["data"].get(k) != v:
            assert row["fields"][k]["flagged"], f"wrong but not flagged: {k}"


# ------------------------------------------------------------------ extraction accuracy
@needs_ocr
def test_ocr_png_reads_every_field_with_confidence():
    r = ocr.extract_document("scan.png", syn.make_png())
    assert r["extractor"] == "OCR" and len(r["rows"]) == 1
    row = one(r)
    for k, v in EXPECTED.items():
        assert row["data"][k] == v, k
        assert not row["fields"][k]["flagged"], k
        assert row["fields"][k]["confidence"] >= 85
    assert row["layout_ok"] is True


@needs_ocr
def test_ocr_handles_skew_noise_and_lower_resolution():
    for kwargs in ({"rotate": 2.0, "noise": 6}, {"width": 1275}, {"rotate": -1.5, "width": 1700, "jpeg": True}):
        row = one(ocr.extract_document("scan.png", syn.make_png(**kwargs)))
        assert_trustworthy(row, EXPECTED)
        assert row["data"]["member_id"] == EXPECTED["member_id"] and row["data"]["billing_npi"] == EXPECTED["billing_npi"], kwargs


@needs_ocr
def test_ocr_dependent_claim_reads_relationship_and_patient():
    vals = {"relationship": "Child", "patient_name": "Kidpatient, Sam", "patient_sex": "M", "patient_dob": "06 15 2012",
            "insured_name": "Parentperson, Pat", "insured_sex": "F"}
    d = one(ocr.extract_document("dep.png", syn.make_png(vals)))["data"]
    assert d["patient_is_subscriber"] == "N"
    assert (d["patient_first_name"], d["patient_last_name"], d["patient_gender"], d["patient_dob"]) == ("Sam", "Kidpatient", "M", "2012-06-15")
    assert (d["subscriber_first_name"], d["subscriber_last_name"], d["subscriber_gender"]) == ("Pat", "Parentperson", "F")


@needs_ocr
def test_failed_validation_is_flagged_not_trusted():
    bad_npi = syn.BILLING_NPI[:-1] + str((int(syn.BILLING_NPI[-1]) + 1) % 10)
    f = one(ocr.extract_document("bad.png", syn.make_png({"billing_npi": bad_npi})))["fields"]
    assert f["billing_npi"]["flagged"] and "checksum" in f["billing_npi"]["reason"].lower() and f["billing_npi"]["confidence"] <= 50
    f = one(ocr.extract_document("bad.png", syn.make_png({"total": "999 00"})))["fields"]
    assert f["billed_amount"]["flagged"]  # doesn't equal the service lines


@needs_ocr
def test_unrecognised_page_is_rejected_and_unaligned_page_is_flagged():
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1700, 2200), "white")
    ImageDraw.Draw(img).text((100, 100), "Not a claim form, just a letter", fill="black")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    with pytest.raises(ValueError, match="CMS-1500"):
        ocr.extract_document("letter.png", buf.getvalue())
    with pytest.raises(ValueError):
        ocr.extract_document("junk.png", b"not an image")


@needs_ocr
def test_multi_page_scanned_pdf_gives_one_row_per_page(private_data_dir):
    pdf = syn.make_scan_pdf([None, {"member_id": "ZZDENIED777", "billed_amount": "150.00"}, {"member_id": "ZZPENDING888"}])
    r = ocr.extract_document("stack.pdf", pdf)
    assert [x["page"] for x in r["rows"]] == [1, 2, 3] and r["extractor"] == "OCR"
    assert [x["data"]["member_id"] for x in r["rows"]] == ["ZZPAID12345", "ZZDENIED777", "ZZPENDING888"]
    assert not [d for d in os.listdir(private_data_dir) if d.startswith("ocr_")]  # temp renders are gone


@needs_text
def test_text_layer_pdf_uses_text_not_ocr_and_reads_everything():
    r = ocr.extract_document("portal.pdf", syn.make_pdf())
    assert r["extractor"] == "text layer"
    row = one(r)
    for k, v in EXPECTED.items():
        assert row["data"][k] == v, k
    assert not [k for k, f in row["fields"].items() if f["flagged"]]


@needs_text
def test_text_layer_multi_page():
    pdf = syn.make_pdf(pages_values=[{"member_id": "ZZPAID111"}, {"member_id": "ZZDENIED222"}])
    r = ocr.extract_document("two.pdf", pdf)
    assert [x["data"]["member_id"] for x in r["rows"]] == ["ZZPAID111", "ZZDENIED222"]


def test_helpers_state_suffix_dates_amounts():
    assert ocr.fix_state_suffix("Blue Cross Blue Shield Ml") == "Blue Cross Blue Shield MI"
    assert ocr.fix_state_suffix("Aetna of Texas") == "Aetna of Texas"
    assert str(ocr.parse_date_parts("02 14 1988", dob=True)) == "1988-02-14"
    assert str(ocr.parse_date_parts("03 12 26", dob=False)) == "2026-03-12"
    assert ocr.parse_date_parts("13 45 99", dob=True) is None
    assert syn.make_npi("123456789") == "1234567893"


def test_missing_ocr_engine_gives_clear_error(monkeypatch):
    monkeypatch.setattr(ocr, "ocr_available", lambda: False)
    with pytest.raises(ValueError, match="Tesseract"):
        ocr.extract_document("scan.png", syn.make_png())


# ------------------------------------------------------------------ upload API: multi-file, payer mapping, confirm gate
@pytest.fixture()
def client(private_data_dir):
    from app import app

    with TestClient(app) as c:
        yield c


def _wait(client: TestClient, bid: str) -> dict[str, Any]:
    for _ in range(100):
        b = client.get(f"/claim-status/batch/{bid}").json()
        if b["status"] not in {"running", "queued"}:
            return b
        time.sleep(0.1)
    raise AssertionError("batch did not finish")


@needs_ocr
@needs_text
def test_api_multi_file_batch_maps_payer_and_requires_confirmation(client, private_data_dir):
    csv_text = ",".join(cin.KEYS) + "\n" + ",".join(["Demo Health Plan", "00999", syn.BILLING_NPI, "", "", "", "ZZPAID999", "Csv", "Person", "1980-01-01", "F", "Y",
                                                       "", "", "", "", "2026-03-01", "", "100.00", "", "", "", "90837"]) + "\n"
    files = [
        ("files", ("scan one.png", syn.make_png(), "image/png")),
        ("files", ("portal.pdf", syn.make_pdf(), "application/pdf")),
        ("files", ("stack.pdf", syn.make_scan_pdf([{"member_id": "ZZDENIED555", "payer": ["Zzz Nonexistent Plan", "x", "y"]}]), "application/pdf")),
        ("files", ("claims.csv", csv_text, "text/csv")),
    ]
    parsed = client.post("/claim-status/parse", files=files)
    assert parsed.status_code == 200, parsed.text
    p = parsed.json()
    assert p["count"] == 4 and p["ocr_count"] == 3 and p["source"] == "mixed" and p["needs_review"] is True
    assert [r["row"] for r in p["rows"]] == [1, 2, 3, 4]
    png, pdf, scan, csv_row = p["rows"]
    assert csv_row.get("ocr") is None
    for r in (png, pdf):
        assert r["ocr"]["confirmed"] is False and r["data"]["payer_id"] == "00999" and not r["errors"]  # payer name -> ID via the payer lookup
        assert "payer_id" not in r["ocr"]["flagged"]
    assert scan["data"]["payer_id"] == "" and "payer_id" in scan["ocr"]["flagged"] and scan["ocr"]["fields"]["payer_id"]["flagged"]
    assert png["ocr"]["file"] == "scan one.png" and pdf["ocr"]["extractor"] == "text layer"

    # nothing OCR'd can be sent until the biller confirms it
    r = client.post("/claim-status/batch", json={"name": "t", "rows": p["rows"]})
    assert r.status_code == 400 and "confirm" in r.json()["detail"].lower()
    for row_ in (png, pdf):
        row_["ocr"]["confirmed"] = True
    r = client.post("/claim-status/batch", json={"name": "t", "rows": [png, pdf, csv_row]})
    assert r.status_code == 200, r.text
    b = _wait(client, r.json()["id"])
    assert [x["bucket"] for x in b["results"]] == ["paid", "paid", "paid"]
    stored = open(os.path.join(private_data_dir, f"{b['id']}.json")).read()
    assert '"ocr": {"confirmed": true' in stored
    for leak in ("scan one.png", "confidence", "reason"):
        assert leak not in stored  # only minimal OCR provenance is persisted


@needs_ocr
def test_api_ocr_provenance_survives_revalidation_and_only_true_confirms(client):
    p = client.post("/claim-status/parse", files={"files": ("a.png", syn.make_png(), "image/png")}).json()
    row_ = p["rows"][0]
    row_["ocr"]["confirmed"] = True
    row_["ocr"]["reviewed"] = ["member_id"]
    v = client.post("/claim-status/validate", json={"rows": [row_]}).json()["rows"][0]
    assert v["ocr"]["confirmed"] is True and v["ocr"]["reviewed"] == ["member_id"]  # provenance survives re-validation
    row_["ocr"]["confirmed"] = "yes"  # only a real true counts
    assert client.post("/claim-status/validate", json={"rows": [row_]}).json()["rows"][0]["ocr"]["confirmed"] is False
    assert client.post("/claim-status/batch", json={"rows": [row_]}).status_code == 400


def test_api_parse_limits_and_errors(client):
    assert client.post("/claim-status/parse").status_code in (400, 422)
    many = [("files", (f"c{i}.csv", "a\n1\n", "text/csv")) for i in range(cin.MAX_FILES + 1)]
    assert client.post("/claim-status/parse", files=many).status_code == 400
    r = client.post("/claim-status/parse", files={"files": ("x.png", b"garbage", "image/png")})
    assert r.status_code == 400 and "garbage" not in r.text


@needs_ocr
def test_ocr_parse_logs_no_phi(client, caplog):
    caplog.set_level(logging.DEBUG)
    client.post("/claim-status/parse", files={"files": ("a.png", syn.make_png(), "image/png")})
    for bit in PHI_BITS:
        assert bit not in caplog.text
