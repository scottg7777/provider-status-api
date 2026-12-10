"""Local batch history for claim status runs.

Batch files hold PHI (the input rows), so they live only in a local, gitignored directory
created with mode 700, and every file is written with mode 600. Nothing here logs row data.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DIR = Path(__file__).resolve().parent / "claim_status_data"
_ID_RE = re.compile(r"^cs_[0-9]{8}_[0-9]{6}_[a-f0-9]{6}$")


def data_dir() -> Path:
    path = Path(os.environ.get("CLAIM_STATUS_DATA_DIR") or DEFAULT_DIR)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except PermissionError:
        # A mounted disk we don't own: the container entrypoint chowns it at startup. Don't crash here;
        # files inside are still written with mode 600.
        pass
    return path


def new_batch_id() -> str:
    return datetime.now().strftime("cs_%Y%m%d_%H%M%S_") + secrets.token_hex(3)


def _path(batch_id: str) -> Path:
    if not _ID_RE.fullmatch(batch_id or ""):
        raise KeyError("invalid batch id")
    return data_dir() / f"{batch_id}.json"


def save(batch: dict[str, Any]) -> None:
    path = _path(batch["id"])
    batch["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(batch, fh)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(batch_id: str) -> dict[str, Any]:
    path = _path(batch_id)
    if not path.is_file():
        raise KeyError("batch not found")
    return json.loads(path.read_text(encoding="utf-8"))


def delete(batch_id: str) -> bool:
    path = _path(batch_id)
    if path.is_file():
        path.unlink()
        return True
    return False


def list_batches() -> list[dict[str, Any]]:
    out = []
    for p in sorted(data_dir().glob("cs_*.json"), reverse=True):
        try:
            b = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append(public_header(b))
    return out


def public_header(b: dict[str, Any]) -> dict[str, Any]:
    """Batch metadata without any row data."""
    summary = b.get("summary") or {}
    return {
        "id": b.get("id"),
        "name": b.get("name"),
        "created_at": b.get("created_at"),
        "updated_at": b.get("updated_at"),
        "status": b.get("status"),
        "mode": b.get("mode"),
        "progress": b.get("progress"),
        "runs": b.get("runs", 1),
        "totals": summary.get("totals"),
        "rerunning_rows": list(b.get("rerunning_rows") or []),
    }


def public_view(b: dict[str, Any]) -> dict[str, Any]:
    """Batch for the UI/API: header + results + summary (input rows stay on disk). Results mask names/DOB/member ID, except the corrections list (the corrected values the biller must key in)."""
    import copy

    import claim_status as cs

    results = [cs.apply_plain_wording(copy.deepcopy(r)) if r else r for r in (b.get("results") or [])]
    return {**public_header(b), "summary": b.get("summary"), "results": results}
