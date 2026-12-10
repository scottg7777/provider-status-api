"""HTTP endpoints for batch claim status (mounted by app.py)."""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

import claim_status as cs
import claim_status_actions as cs_actions
import claim_status_export as cs_export
import claim_status_input as cs_input
import claim_status_store as store
from clients import stedi as stedi_client

router = APIRouter(prefix="/claim-status", tags=["claim-status"])
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
_DEMO_MEMBER = re.compile(r"^ZZ(" + "|".join(sorted(__import__("claim_status_mock").SCENARIOS, key=len, reverse=True)) + r")\d+$", re.I)


def mock_enabled() -> bool:
    return os.environ.get("CLAIM_STATUS_MOCK", "").strip().lower() in {"1", "true", "yes", "on"}


def concurrency() -> int:
    try:
        return max(1, min(10, int(os.environ.get("CLAIM_STATUS_CONCURRENCY", "3"))))
    except ValueError:
        return 3


def claim_client(request: Request) -> httpx.AsyncClient:
    client = getattr(request.app.state, "claim_http", None)
    return client or request.app.state.http


class BatchIn(BaseModel):
    name: str | None = Field(None, max_length=120)
    rows: list[dict[str, Any]] = Field(..., min_length=1, max_length=cs_input.MAX_ROWS)


class RowsIn(BaseModel):
    rows: list[dict[str, Any]] = Field(..., min_length=1, max_length=cs_input.MAX_ROWS)


def guard_rows(rows: list[dict[str, Any]], mock: bool) -> list[dict[str, Any]]:
    """In live mode never send the synthetic demo members to Stedi."""
    if mock:
        return rows
    for r in rows:
        if _DEMO_MEMBER.match((r["data"].get("member_id") or "")) and not r["errors"]:
            r["errors"].append("Member ID: synthetic demo member - not sent to Stedi in live mode")
    return rows


@router.get("/config")
async def config() -> dict[str, Any]:
    from claim_status_ocr import ocr_available

    return {"mock": mock_enabled(), "stedi_configured": stedi_client.is_configured(), "max_rows": cs_input.MAX_ROWS,
            "ocr_available": ocr_available(), "concurrency": concurrency(),
            "columns": [{"key": k, "header": h, "note": n} for k, h, n in cs_input.COLUMNS]}


@router.get("/template")
async def template(format: str = Query("csv", pattern="^(csv|xlsx)$")) -> Response:
    if format == "xlsx":
        return Response(cs_input.template_xlsx(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="claim-status-template.xlsx"'})
    return Response(cs_input.template_csv(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="claim-status-template.csv"'})


@router.get("/demo.csv")
async def demo_csv() -> Response:
    if not mock_enabled():
        raise HTTPException(status_code=404, detail="The synthetic demo batch is only available in mock mode (CLAIM_STATUS_MOCK=1).")
    from claim_status_mock import demo_csv as make

    return Response(make(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="claim-status-demo.csv"'})


@router.get("/demo-scan.pdf")
async def demo_scan_pdf() -> Response:
    if not mock_enabled():
        raise HTTPException(status_code=404, detail="The synthetic scanned forms are only available in mock mode (CLAIM_STATUS_MOCK=1).")
    from synthetic_cms1500 import make_demo_scan_pdf

    return Response(make_demo_scan_pdf(), media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="demo-scanned-cms1500.pdf"'})


_ocr_gate: asyncio.Semaphore | None = None


def _norm_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def nppes_enabled(mock: bool) -> bool:
    """NPPES (public CMS registry; only NPIs and provider names are sent). Off in mock mode and via CLAIM_STATUS_NPPES_LOOKUP=0."""
    return not mock and os.environ.get("CLAIM_STATUS_NPPES_LOOKUP", "1").strip().lower() not in {"0", "false", "no", "off"}


async def enrich_review_rows(rows: list[dict[str, Any]], request: Request, mock: bool) -> None:
    """Look up and fill missing payer IDs (all rows) and provider names / NPIs (NPPES). Every fill is flagged for confirmation.
    Skipped quietly when there is nothing to look up with; never raises."""
    import claim_status_enrich as enrich
    from clients.npi_util import validate_npi

    payers = mock or stedi_client.is_configured()
    nppes = nppes_enabled(mock)
    needs = any((r["data"].get("payer_name") and not r["data"].get("payer_id")) or r["data"].get("billing_npi") or r["data"].get("rendering_npi")
                or r["data"].get("billing_provider_name") or r["data"].get("rendering_provider_name") for r in rows)
    if not rows or not needs or not (payers or nppes):
        return
    try:
        await enrich.enrich_rows(
            rows,
            resolver=cs.PayerResolver(claim_client(request), mock=mock),
            nppes_client=request.app.state.http,
            payers=payers,
            nppes=nppes,
            validate=cs_input.validate_row,
            valid_npi=validate_npi,
            norm_name=_norm_name,
        )
    except Exception as exc:  # enrichment is best-effort; the biller can still fill the cells by hand
        import logging

        logging.getLogger("claim_status").warning("row enrichment failed: %s", exc.__class__.__name__)


@router.post("/parse")
async def parse(request: Request, file: UploadFile | None = File(None), files: list[UploadFile] = File(default_factory=list)) -> dict[str, Any]:
    global _ocr_gate
    uploads = ([file] if file is not None else []) + list(files or [])
    if not uploads:
        raise HTTPException(status_code=400, detail="Choose at least one file.")
    if len(uploads) > cs_input.MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Upload at most {cs_input.MAX_FILES} files at a time.")
    blobs: list[tuple[str, bytes]] = []
    for up in uploads:
        data = await up.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"{up.filename or 'A file'} is larger than 15 MB.")
        blobs.append((up.filename or "", data))
    if _ocr_gate is None:
        _ocr_gate = asyncio.Semaphore(1)  # OCR is CPU heavy: one parse at a time
    try:
        async with _ocr_gate:
            parsed = await asyncio.to_thread(cs_input.parse_uploads, blobs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Couldn't read this file ({exc.__class__.__name__}).") from exc
    await enrich_review_rows(parsed["rows"], request, mock_enabled())
    guard_rows(parsed["rows"], mock_enabled())
    parsed["valid_count"] = sum(1 for r in parsed["rows"] if not r["errors"])
    parsed["error_count"] = parsed["count"] - parsed["valid_count"]
    return parsed


@router.post("/validate")
async def validate(payload: RowsIn, request: Request) -> dict[str, Any]:
    """'Re-check edits': re-validates the rows and re-runs the look-ups for anything still blank (payer ID, provider name/NPI)."""
    rows = cs_input.validate_rows(payload.rows)
    await enrich_review_rows(rows, request, mock_enabled())
    rows = guard_rows(rows, mock_enabled())
    return {"rows": rows, "count": len(rows), "valid_count": sum(1 for r in rows if not r["errors"])}


async def _run(app_state: Any, client: httpx.AsyncClient, batch: dict[str, Any], indices: list[int], *, single_row: bool = False) -> None:
    mock = batch["mode"] == "mock"
    lock = asyncio.Lock()
    rerun_rows = [batch["rows"][i].get("row") for i in indices] if single_row else []
    if single_row:
        # One-row re-run: keep the batch status as it is; track the row separately so the UI can show a row spinner.
        batch["rerunning_rows"] = sorted(set(batch.get("rerunning_rows") or []) | set(rerun_rows))
    else:
        batch["status"] = "running"
    batch["progress"] = {"done": 0, "total": len(indices)}
    store.save(batch)
    rows = [batch["rows"][i] for i in indices]
    pos = {r["row"]: i for i, r in zip(indices, rows)}

    async def on_result(res: dict[str, Any]) -> None:
        async with lock:
            i = pos[res["row"]]
            prev = batch["results"][i] if i < len(batch["results"]) else None
            if prev and prev.get("bucket"):
                res["previous_bucket"] = prev.get("bucket")
            batch["results"][i] = res
            batch["progress"]["done"] += 1
            batch["summary"] = cs.summarize([r for r in batch["results"] if r])
            store.save(batch)

    try:
        await cs.run_rows(client, rows, mock=mock, batch_id=batch["id"], concurrency=concurrency(), on_result=on_result)
        if not single_row:
            batch["status"] = "done"
    except Exception as exc:
        if not single_row:
            batch["status"] = "failed"
        batch["error"] = str(exc) if isinstance(exc, RuntimeError) else exc.__class__.__name__
    finally:
        if single_row:
            batch["rerunning_rows"] = [n for n in (batch.get("rerunning_rows") or []) if n not in rerun_rows]
        batch["summary"] = cs.summarize([r for r in batch["results"] if r])
        store.save(batch)


def _start(request: Request, batch: dict[str, Any], indices: list[int], *, single_row: bool = False) -> None:
    tasks = getattr(request.app.state, "claim_tasks", None)
    if tasks is None:
        tasks = request.app.state.claim_tasks = {}
    task = asyncio.create_task(_run(request.app.state, claim_client(request), batch, indices, single_row=single_row))
    tasks[batch["id"]] = task
    task.add_done_callback(lambda _t, bid=batch["id"]: tasks.pop(bid, None))


@router.post("/batch")
async def create_batch(payload: BatchIn, request: Request) -> dict[str, Any]:
    mock = mock_enabled()
    if not mock and not stedi_client.is_configured():
        raise HTTPException(status_code=400, detail=stedi_client.NOT_CONFIGURED_MESSAGE)
    unconfirmed = [r for r in payload.rows if isinstance(r.get("ocr"), dict) and r["ocr"].get("confirmed") is not True]
    if unconfirmed:
        raise HTTPException(status_code=400, detail=f"{len(unconfirmed)} claim(s) read from scans/PDFs haven't been confirmed. Check the highlighted fields and "
                                                     "confirm each row before sending.")
    rows = guard_rows(cs_input.validate_rows(payload.rows), mock)
    import claim_status_enrich as enrich

    pending = [r for r in rows if enrich.pending_autofill(r)]
    if pending:
        raise HTTPException(status_code=400, detail=f"{len(pending)} claim(s) have values that were looked up and filled in (payer ID, provider name or NPI). "
                                                     "Check the highlighted fields and confirm each row before sending.")
    for r in rows:  # keep only non-sensitive provenance with the saved batch (no file names, no field text)
        if r.get("ocr"):
            r["ocr"] = {"confirmed": True, "extractor": r["ocr"]["extractor"], "page": r["ocr"]["page"]}
        if r.get("autofill"):
            r["autofill"] = {"confirmed": True, "fields": sorted(r["autofill"].get("fields") or {})}
    batch = {
        "id": store.new_batch_id(),
        "name": (payload.name or "").strip() or f"Batch {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "mock" if mock else "live",
        "status": "queued",
        "runs": 1,
        "rows": rows,
        "results": [None] * len(rows),
        "progress": {"done": 0, "total": len(rows)},
    }
    store.save(batch)
    _start(request, batch, list(range(len(rows))))
    return store.public_header(batch)


def _load(batch_id: str) -> dict[str, Any]:
    try:
        return store.load(batch_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Batch not found") from exc


@router.get("/batches")
async def batches() -> dict[str, Any]:
    return {"batches": store.list_batches()}


@router.get("/batch/{batch_id}")
async def get_batch(batch_id: str, request: Request) -> dict[str, Any]:
    b = _load(batch_id)
    if b.get("rerunning_rows") and not _busy(request, batch_id, {**b, "status": "done"}):
        b["rerunning_rows"] = []  # stale marker left by a restart mid-rerun
        store.save(b)
    view = store.public_view(b)
    ordered = cs_actions.rank_results([r for r in view["results"] if r])  # most urgent first
    view["results"] = ordered
    view["action_list"] = cs_actions.action_list(ordered)
    return view


@router.get("/batch/{batch_id}/export")
async def export(batch_id: str, format: str = Query("xlsx", pattern="^(csv|xlsx)$"), problems_only: bool = False) -> Response:
    b = _load(batch_id)
    results = cs_actions.rank_results([r for r in store.public_view(b)["results"] if r])
    if problems_only:
        results = [r for r in results if r.get("problem")]
    fname = f"claim-status-{batch_id}"
    if format == "csv":
        return Response(cs_export.to_csv(results), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{fname}.csv"'})
    view = {**store.public_view(b), "results": results}
    return Response(cs_export.to_xlsx(view), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.xlsx"'})


@router.post("/batch/{batch_id}/rerun")
async def rerun(batch_id: str, request: Request) -> dict[str, Any]:
    b = _load(batch_id)
    if _busy(request, batch_id, b):
        raise HTTPException(status_code=409, detail="This batch is still running.")
    mode = "mock" if mock_enabled() else "live"
    if b.get("mode") != mode:
        raise HTTPException(status_code=409, detail=f"This batch was run in {b.get('mode')} mode; the server is in {mode} mode.")
    if mode == "live" and not stedi_client.is_configured():
        raise HTTPException(status_code=400, detail=stedi_client.NOT_CONFIGURED_MESSAGE)
    indices = [i for i, (row, res) in enumerate(zip(b["rows"], b["results"]))
               if not row.get("errors") and (res is None or cs.is_unresolved(res))]
    if not indices:
        return {**store.public_header(b), "rerun_count": 0, "message": "Nothing to re-run - every claim is resolved."}
    b["runs"] = int(b.get("runs", 1)) + 1
    store.save(b)
    _start(request, b, indices)
    return {**store.public_header(b), "rerun_count": len(indices)}


def _busy(request: Request, batch_id: str, b: dict[str, Any]) -> bool:
    tasks = getattr(request.app.state, "claim_tasks", {}) or {}
    task = tasks.get(batch_id)
    return bool(task and not task.done()) or b.get("status") in {"running", "queued"}


@router.post("/batch/{batch_id}/rows/{row_id}/rerun")
async def rerun_row(batch_id: str, row_id: int, request: Request) -> dict[str, Any]:
    """Re-check ONE claim row through Stedi (same search strategies as a normal run) and update that row in place."""
    b = _load(batch_id)
    if _busy(request, batch_id, b):
        raise HTTPException(status_code=409, detail="This batch is still running. Wait for it to finish, then re-run the row.")
    index = next((i for i, row in enumerate(b["rows"]) if row.get("row") == row_id), None)
    if index is None:
        raise HTTPException(status_code=404, detail=f"Row {row_id} is not in this batch.")
    if row_id in (b.get("rerunning_rows") or []):
        raise HTTPException(status_code=409, detail=f"Row {row_id} is already being re-run.")
    if b["rows"][index].get("errors"):
        raise HTTPException(status_code=400, detail=f"Row {row_id} has input errors, so it can't be checked. Fix them and re-run.")
    mode = "mock" if mock_enabled() else "live"
    if b.get("mode") != mode:
        raise HTTPException(status_code=409, detail=f"This batch was run in {b.get('mode')} mode; the server is in {mode} mode.")
    if mode == "live" and not stedi_client.is_configured():
        raise HTTPException(status_code=400, detail=stedi_client.NOT_CONFIGURED_MESSAGE)
    b["rerunning_rows"] = sorted(set(b.get("rerunning_rows") or []) | {row_id})
    store.save(b)
    _start(request, b, [index], single_row=True)
    return {**store.public_header(b), "row": row_id, "rerun_started": True}


@router.delete("/batch/{batch_id}")
async def purge(batch_id: str, request: Request) -> dict[str, Any]:
    tasks = getattr(request.app.state, "claim_tasks", {}) or {}
    if batch_id in tasks:
        raise HTTPException(status_code=409, detail="This batch is still running.")
    try:
        deleted = store.delete(batch_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Batch not found") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Batch not found")
    return {"deleted": batch_id}
