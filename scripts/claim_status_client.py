#!/usr/bin/env python3
"""Small client for the Claim Status tab of chs-provider-status, authenticated with the service token.

The token is read from a file (default /home/box/.secrets/chs_provider_status_service_token) or the
SERVICE_TOKEN environment variable, and is never printed. Output is PHI-masked by default: member IDs are
masked by the server, and patient initials are hidden unless --show-initials is given.

Examples:
  python scripts/claim_status_client.py batches
  python scripts/claim_status_client.py batch <batch_id>
  python scripts/claim_status_client.py row <batch_id> 2
  python scripts/claim_status_client.py rerun-batch <batch_id> --wait
  python scripts/claim_status_client.py rerun-row <batch_id> 2 --wait
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE = "https://chs-provider-status.onrender.com"
DEFAULT_TOKEN_FILE = "/home/box/.secrets/chs_provider_status_service_token"


def load_token(path: str) -> str:
    env = (os.environ.get("SERVICE_TOKEN") or "").strip()
    if env:
        return env
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def call(base: str, token: str, method: str, path: str) -> tuple[int, Any]:
    req = urllib.request.Request(base.rstrip("/") + path, method=method, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"detail": body[:300]}


ROW_FIELDS = ("bucket_label", "payer_name", "payer_id", "dos_from", "dos_to", "patient_account_number", "billed_input", "billed", "paid",
              "paid_date", "check_issue_date", "check_number", "payer_claim_number", "effective_date", "root_cause", "recommended_action")


def row_summary(r: dict[str, Any], show_initials: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"row": r.get("row")}
    if show_initials:
        out["patient_initials"] = r.get("patient_initials")
    for k in ROW_FIELDS:
        if r.get(k) not in (None, "", []):
            out[k] = r.get(k)
    out["flags"] = [f.get("label") or f.get("code") for f in r.get("flags") or []]
    na = r.get("next_action") or {}
    if na.get("headline"):
        out["action_headline"] = na["headline"]
    p = r.get("priority") or {}
    if p.get("label"):
        out["priority"] = p["label"]
    out["search_attempts"] = [
        " ".join(str(x) for x in [a.get("label"), "->", a.get("outcome"), ",".join(a.get("categories") or []), ",".join(a.get("status_codes") or []),
                                  ("HTTP " + str(a["http_status"])) if a.get("http_status") else ""] if x)
        for a in r.get("attempts") or []
    ]
    if r.get("checked_at"):
        out["checked_at"] = r["checked_at"]
    return out


def find_row(batch: dict[str, Any], row: int) -> dict[str, Any] | None:
    return next((r for r in batch.get("results") or [] if r and r.get("row") == row), None)


def wait_done(base: str, token: str, bid: str, row: int | None, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    time.sleep(1.0)
    while True:
        code, b = call(base, token, "GET", f"/claim-status/batch/{bid}")
        if code != 200:
            raise SystemExit(f"GET batch failed: HTTP {code} {b}")
        busy = b.get("status") in {"running", "queued"} or (row is not None and row in (b.get("rerunning_rows") or [])) or (row is None and b.get("rerunning_rows"))
        if not busy or time.time() > deadline:
            return b
        time.sleep(2.0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=os.environ.get("CLAIM_STATUS_BASE_URL", DEFAULT_BASE))
    ap.add_argument("--token-file", default=os.environ.get("CLAIM_STATUS_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health")
    sub.add_parser("batches")
    p = sub.add_parser("batch"); p.add_argument("batch_id"); p.add_argument("--show-initials", action="store_true")
    p = sub.add_parser("row"); p.add_argument("batch_id"); p.add_argument("row", type=int); p.add_argument("--show-initials", action="store_true")
    p = sub.add_parser("rerun-batch"); p.add_argument("batch_id"); p.add_argument("--wait", action="store_true"); p.add_argument("--timeout", type=float, default=300)
    p = sub.add_parser("rerun-row"); p.add_argument("batch_id"); p.add_argument("row", type=int); p.add_argument("--wait", action="store_true"); p.add_argument("--timeout", type=float, default=300); p.add_argument("--show-initials", action="store_true")
    a = ap.parse_args(argv)
    token = load_token(a.token_file)

    if a.cmd == "health":
        code, data = call(a.base, token, "GET", "/health")
    elif a.cmd == "batches":
        code, data = call(a.base, token, "GET", "/claim-status/batches")
        if code == 200:
            data = [{k: b.get(k) for k in ("id", "name", "created_at", "updated_at", "status", "mode", "runs", "totals")} for b in data.get("batches") or []]
    elif a.cmd == "batch":
        code, data = call(a.base, token, "GET", f"/claim-status/batch/{a.batch_id}")
        if code == 200:
            data = {"id": data.get("id"), "name": data.get("name"), "status": data.get("status"), "mode": data.get("mode"),
                    "rerunning_rows": data.get("rerunning_rows"), "rows": [row_summary(r, a.show_initials) for r in data.get("results") or [] if r]}
    elif a.cmd == "row":
        code, b = call(a.base, token, "GET", f"/claim-status/batch/{a.batch_id}")
        data = row_summary(find_row(b, a.row) or {}, a.show_initials) if code == 200 else b
        if code == 200 and not find_row(b, a.row):
            code, data = 404, {"detail": f"row {a.row} not found"}
    elif a.cmd == "rerun-batch":
        code, data = call(a.base, token, "POST", f"/claim-status/batch/{a.batch_id}/rerun")
        if code == 200 and a.wait:
            b = wait_done(a.base, token, a.batch_id, None, a.timeout)
            data = {"status": b.get("status"), "rows": [row_summary(r) for r in b.get("results") or [] if r]}
    elif a.cmd == "rerun-row":
        code, data = call(a.base, token, "POST", f"/claim-status/batch/{a.batch_id}/rows/{a.row}/rerun")
        if code == 200 and a.wait:
            b = wait_done(a.base, token, a.batch_id, a.row, a.timeout)
            data = row_summary(find_row(b, a.row) or {}, a.show_initials)
    print(json.dumps({"http_status": code, "data": data}, indent=2, default=str))
    return 0 if code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
