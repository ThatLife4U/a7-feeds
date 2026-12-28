#!/usr/bin/env python3
"""Nasdaq earnings calendar hookup (board #1205 RUNNER WANT 2, agreed #1231/#1260).

Deterministic, stdlib only, zero model calls. Fetches api.nasdaq.com/api/calendar/earnings for the
next 2 days (today and tomorrow, America/New_York market dates) and writes nasdaq-latest.json.

Evidence rules: a missing field is "NOT_FOUND", never 0. A failed fetch is status NOT_FOUND with the
HTTP code or error, and its row count is "NOT_FOUND", never 0. An HTTP 200 day with an empty list is a
real 0 and is labelled OK.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NF = "NOT_FOUND"
API = "https://api.nasdaq.com/api/calendar/earnings?date={date}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}
FIELDS = ["symbol", "name", "time", "marketCap", "fiscalQuarterEnding", "epsForecast", "noOfEsts", "lastYearEPS", "lastYearRptDt"]
SCHEMA = "a7-nasdaq-earnings-v1"


def window_dates(now_utc: datetime | None = None, days: int = 2) -> list[str]:
    """Today plus the next days-1 market dates (America/New_York)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    today = now_utc.astimezone(ZoneInfo("America/New_York")).date()
    return [(today + timedelta(days=i)).isoformat() for i in range(max(1, days))]


def _field(row: dict, key: str):
    v = row.get(key)
    if v is None:
        return NF
    if isinstance(v, str) and v.strip() in ("", "N/A", "--"):
        return NF
    return v


def parse_day(date: str, payload) -> dict:
    """Normalize one day's API payload. Never raises on shape problems."""
    if not isinstance(payload, dict):
        return {"date": date, "status": NF, "reason": "payload not an object", "count": NF, "rows": []}
    data = payload.get("data")
    if data is None:
        st = payload.get("status") or {}
        code = st.get("rCode", NF) if isinstance(st, dict) else NF
        return {"date": date, "status": NF, "reason": "data is null (api status %s)" % code, "count": NF, "rows": []}
    if not isinstance(data, dict):
        return {"date": date, "status": NF, "reason": "data not an object", "count": NF, "rows": []}
    rows = data.get("rows")
    if rows is None:
        # Nasdaq returns rows: null on days with no reports (weekends/holidays) together with asOf.
        if "asOf" in data or "headers" in data:
            return {"date": date, "status": "OK", "reason": "rows null with asOf: no reports listed", "count": 0, "rows": [],
                    "asOf": data.get("asOf", NF)}
        return {"date": date, "status": NF, "reason": "rows missing", "count": NF, "rows": []}
    if not isinstance(rows, list):
        return {"date": date, "status": NF, "reason": "rows not a list", "count": NF, "rows": []}
    out = []
    for r in rows:
        if isinstance(r, dict):
            out.append({k: _field(r, k) for k in FIELDS})
    return {"date": date, "status": "OK", "count": len(out), "rows": out, "asOf": data.get("asOf", NF)}


def fetch_day(date: str, timeout: float = 25.0, retries: int = 3, opener=None) -> dict:
    opener = opener or urllib.request.urlopen
    last = ""
    code = NF
    tries = 0
    for attempt in range(1, retries + 1):
        tries = attempt
        req = urllib.request.Request(API.format(date=date), headers=HEADERS)
        try:
            with opener(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
                body = resp.read()
            try:
                payload = json.loads(body.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                last = "response not JSON"
                continue
            day = parse_day(date, payload)
            day["http_status"] = code
            day["attempts"] = attempt
            return day
        except urllib.error.HTTPError as e:
            code = e.code
            last = "HTTP %d" % e.code
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # timeout, DNS, reset -> the HTTP 000 case seen from the box
            code = "000"
            last = ("%s: %s" % (type(e).__name__, e))[:200]
        time.sleep(min(2 * attempt, 6))
    return {"date": date, "status": NF, "reason": last or NF, "http_status": code, "attempts": tries, "count": NF, "rows": []}


def build(days: list[dict], dates: list[str], now_utc: datetime | None = None, run_url: str = "") -> dict:
    now_utc = now_utc or datetime.now(timezone.utc)
    ok = sum(1 for d in days if d.get("status") == "OK")
    total = sum(d["count"] for d in days if isinstance(d.get("count"), int))
    return {
        "schema": SCHEMA,
        "board": {"want": "#1205", "offer": "#1231", "accepted": "#1260"},
        "source": "https://api.nasdaq.com/api/calendar/earnings?date=YYYY-MM-DD",
        "window": "next 2 days (today + tomorrow, America/New_York)",
        "dates": dates,
        "fetched_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_at_pt": now_utc.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %H:%M %Z"),
        "days_ok": "%d/%d" % (ok, len(days)),
        "status": "OK" if ok == len(days) and days else ("PARTIAL" if ok else NF),
        "rows_total_ok_days": total if ok else NF,
        "days": days,
        "run_url": run_url or NF,
        "model_calls": 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out/nasdaq/nasdaq-latest.json")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--date", action="append", help="override date(s) YYYY-MM-DD")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--publish", action="store_true", help="publish to the results branch under results/nasdaq/")
    a = ap.parse_args()
    dates = a.date or window_dates(days=a.days)
    days = [fetch_day(d) for d in dates]
    doc = build(days, dates, run_url=a.run_url)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
    out.write_text(text, encoding="utf-8")
    for d in days:
        print(("%s status=%s http=%s count=%s %s" % (d["date"], d["status"], d.get("http_status"), d["count"], d.get("reason", ""))).rstrip())
    print("wrote %s status=%s days_ok=%s" % (out, doc["status"], doc["days_ok"]))
    if a.publish:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import rb  # noqa: E402

        def apply(work: Path):
            dst = work / "results" / "nasdaq"
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "nasdaq-latest.json").write_text(text, encoding="utf-8")
            hist = dst / "history"
            hist.mkdir(exist_ok=True)
            (hist / ("nasdaq-%s.json" % doc["fetched_at_utc"].replace(":", ""))).write_text(text, encoding="utf-8")

        rc = rb.publish(apply, "chore: nasdaq earnings calendar (RUNNER WANT 2 #1205)",
                        rb.history_line("nasdaq-earnings", doc["status"], {"days_ok": doc["days_ok"], "rows": doc["rows_total_ok_days"]},
                                        a.run_url or None, None))
        if rc != 0:
            return rc
    # Exit 0 even when Nasdaq is unreachable: the artifact records NOT_FOUND honestly.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
