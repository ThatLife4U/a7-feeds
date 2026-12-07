"""Shared helpers for public-feed fetches. stdlib only, no secrets."""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
UA = "ThatLife4U-a7-feeds/1.0 (public feed fetch; no auth)"
TIMEOUT = 20
NOT_FOUND = "NOT_FOUND"


def now_pt() -> datetime:
    return datetime.now(TZ)


def now_utc() -> datetime:
    return datetime.now(TZ).astimezone()


def fmt_pt(dt: datetime | None = None) -> str:
    dt = dt or now_pt()
    return dt.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S PT")


def fmt_utc(dt: datetime | None = None) -> str:
    from datetime import timezone
    dt = dt or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_get(url: str, timeout: int = TIMEOUT, accept: str | None = None) -> tuple[int | str, bytes | None, str | None]:
    """Return (status, body, error). status is NOT_FOUND on failure (never 0)."""
    headers = {"User-Agent": UA}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers, method="GET")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
            return int(resp.status), body, None
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read()
            snippet = err_body[:200].decode("utf-8", "replace")
        except Exception:
            snippet = ""
        return NOT_FOUND, None, f"HTTP {e.code} {e.reason} {snippet}".strip()
    except Exception as e:
        return NOT_FOUND, None, f"{type(e).__name__}: {e}"


def envelope(source: str, url: str, status, items, error: str | None, extra: dict | None = None) -> dict:
    ok = error is None and status != NOT_FOUND
    rec = {
        "source": source,
        "fetched_at_pt": fmt_pt(),
        "fetched_at_utc": fmt_utc(),
        "url": url,
        "http_status": status if status != NOT_FOUND else NOT_FOUND,
        "n_items": len(items) if ok else NOT_FOUND,
        "items": items if ok else [],
        "error": error,
        "ok": ok,
        "runner": "github-actions-stdlib",
        "model_calls": 0,
    }
    if extra:
        rec.update(extra)
    return rec


def write_json(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{rec['source']}: ok={rec['ok']} n={rec['n_items']} status={rec['http_status']} -> {path}")
