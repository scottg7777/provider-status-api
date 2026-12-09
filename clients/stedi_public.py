"""Stedi Payer Network public pages (no API key).

Used as a fallback when STEDI_API_KEY is not set. The public pages at
https://www.stedi.com/healthcare/network embed the same payer objects that the
Payer Network API returns (stediId, displayName, primaryPayerId, aliases,
names, programs, operatingStates, coverageTypes, transactionSupport, ...).

Fetching is polite: an identifying User-Agent, at most one request per second,
and an on-disk cache (default 7 days) so repeat lookups never refetch.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

PUBLIC_BASE = "https://www.stedi.com/healthcare/network"
CACHE_DIR = Path(os.environ.get("PAYER_CACHE_DIR") or Path(__file__).resolve().parent.parent / "payer_cache")
CACHE_TTL_SECONDS = int(os.environ.get("PAYER_CACHE_TTL", str(7 * 24 * 3600)))
MIN_INTERVAL_SECONDS = 1.0
PUBLIC_HEADERS = {
    "User-Agent": "CHS-Provider-Status-API/1.0 (payer profile lookup; low volume, cached)",
    "Accept": "text/html,application/xhtml+xml",
}

_lock = asyncio.Lock()
_last_fetch = 0.0


def search_url(query: str) -> str:
    return f"{PUBLIC_BASE}?search={quote(query)}"


def payer_url(stedi_id: str) -> str:
    return f"{PUBLIC_BASE}/{quote(stedi_id)}"


# ---------------------------------------------------------------- cache
def _cache_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return CACHE_DIR / f"{digest}.json"


def cache_get(key: str) -> Any | None:
    path = _cache_path(key)
    try:
        if not path.is_file() or time.time() - path.stat().st_mtime > CACHE_TTL_SECONDS:
            return None
        return json.loads(path.read_text(encoding="utf-8")).get("value")
    except Exception:
        return None


def cache_put(key: str, value: Any) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(key).write_text(json.dumps({"key": key, "value": value}), encoding="utf-8")
    except Exception:
        pass


async def polite_get(client: httpx.AsyncClient, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
    """GET with a global 1 req/sec pace."""
    global _last_fetch
    async with _lock:
        wait = MIN_INTERVAL_SECONDS - (time.monotonic() - _last_fetch)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_fetch = time.monotonic()
    return await client.get(url, headers=headers or PUBLIC_HEADERS, timeout=20.0, follow_redirects=True)


# ---------------------------------------------------------------- parsing
_PUSH_RE = re.compile(r"self\.__next_f\.push\((\[.*?\])\)</script>", re.S)
_PAYER_START_RE = re.compile(r'\{\s*"payer"\s*:\s*\{\s*"stediId"')


def _flight_text(html: str) -> str:
    parts: list[str] = []
    for chunk in _PUSH_RE.findall(html):
        try:
            data = json.loads(chunk)
        except Exception:
            continue
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], str):
            parts.append(data[1])
    return "".join(parts)


def parse_payer_objects(html: str) -> list[dict[str, Any]]:
    """Return the unique {"payer": {...}, "score"?, "matches"?} objects embedded in a page."""
    text = _flight_text(html)
    decoder = json.JSONDecoder()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _PAYER_START_RE.finditer(text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except Exception:
            continue
        payer = obj.get("payer") if isinstance(obj, dict) else None
        if not isinstance(payer, dict):
            continue
        sid = payer.get("stediId")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(obj)
    return out


# ---------------------------------------------------------------- public API
async def public_search(client: httpx.AsyncClient, query: str, *, limit: int = 15) -> list[dict[str, Any]]:
    key = f"search:{query.strip().lower()}"
    cached = cache_get(key)
    if cached is None:
        response = await polite_get(client, search_url(query))
        response.raise_for_status()
        cached = parse_payer_objects(response.text)
        cache_put(key, cached)
    return cached[:limit]


async def public_payer(client: httpx.AsyncClient, stedi_id: str) -> dict[str, Any] | None:
    key = f"payer:{stedi_id.upper()}"
    cached = cache_get(key)
    if cached is None:
        response = await polite_get(client, payer_url(stedi_id))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        objs = [o for o in parse_payer_objects(response.text) if (o.get("payer") or {}).get("stediId") == stedi_id.upper()]
        cached = objs[0] if objs else {}
        cache_put(key, cached)
    return cached or None
