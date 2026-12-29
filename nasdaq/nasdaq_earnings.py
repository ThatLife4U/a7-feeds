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


TV_API = "https://scanner.tradingview.com/america/scan"
TV_PAGE = "https://www.tradingview.com/markets/stocks-usa/earnings/"
NASDAQ_SOURCE = "https://api.nasdaq.com/api/calendar/earnings?date=YYYY-MM-DD"
TV_COLS = ["name", "description", "earnings_release_next_date", "earnings_release_date",
           "earnings_per_share_forecast_next_fq", "market_cap_basic", "type"]


def fetch_tradingview(dates: list[str], opener=None) -> list[dict]:
    """Read TradingView's public, unauthenticated US screener for the requested dates."""
    opener = opener or urllib.request.urlopen
    ny = ZoneInfo("America/New_York")
    grouped = {d: {} for d in dates}
    exchange_names = set()
    for date in dates:
        day = datetime.strptime(date, "%Y-%m-%d").date()
        start = datetime.combine(day, datetime.min.time(), tzinfo=ny)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=ny)
        lo, hi = int(start.timestamp()), int(end.timestamp()) - 1
        # Include releases already reported earlier in the day as well as upcoming ones.
        for field in ("earnings_release_next_date", "earnings_release_date"):
            offset = 0
            for page in range(20):
                body = {
                    "filter": [
                        {"left": field, "operation": "in_range", "right": [lo, hi]},
                        {"left": "type", "operation": "equal", "right": "stock"},
                    ],
                    "options": {"lang": "en"},
                    "markets": ["america"],
                    "symbols": {"query": {"types": []}, "tickers": []},
                    "columns": TV_COLS,
                    "sort": {"sortBy": "name", "sortOrder": "asc"},
                    "range": [offset, offset + 500],
                }
                req = urllib.request.Request(
                    TV_API, data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json", "User-Agent": "a7-public-earnings/1.0"},
                    method="POST",
                )
                with opener(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise ValueError("TradingView response missing data list")
                total = payload.get("totalCount")
                if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                    raise ValueError("TradingView response missing totalCount")
                batch = payload["data"]
                for entry in batch:
                    if not isinstance(entry, dict) or not isinstance(entry.get("d"), list) or len(entry["d"]) != len(TV_COLS):
                        raise ValueError("TradingView row has unexpected shape")
                    v = dict(zip(TV_COLS, entry["d"]))
                    ticker = entry.get("s")
                    ts = v.get(field)
                    if not isinstance(ticker, str) or ":" not in ticker or not isinstance(ts, (int, float)) or isinstance(ts, bool):
                        raise ValueError("TradingView row missing ticker or earnings date")
                    if not lo <= ts <= hi:
                        raise ValueError("TradingView returned a date outside requested day")
                    exchange, symbol = ticker.split(":", 1)
                    exchange_names.add(exchange)
                    row = {k: NF for k in FIELDS}
                    row.update({
                        "symbol": symbol,
                        "name": _field(v, "description"),
                        "marketCap": _field(v, "market_cap_basic"),
                        "epsForecast": v.get("earnings_per_share_forecast_next_fq")
                            if field == "earnings_release_next_date" and v.get("earnings_per_share_forecast_next_fq") is not None else NF,
                        "exchange": exchange,
                        "date": date,
                        "source_role": "alternative", "source": "TradingView",
                        "source_url": TV_PAGE,
                        "provider_timestamp_utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "provider_field": field,
                        "date_confirmation": "provider-reported; not independently confirmed",
                    })
                    grouped[date].setdefault(ticker, row)
                offset += len(batch)
                if offset >= total:
                    break
                if not batch:
                    raise ValueError("TradingView pagination ended before totalCount")
            else:
                raise ValueError("TradingView pagination limit exceeded")
        # One day's data are complete only after both queries completed.
    result = []
    for date in dates:
        rows = list(grouped[date].values())
        rows.sort(key=lambda r: (-(r["marketCap"]) if isinstance(r["marketCap"], (int, float)) else float("inf"), r["symbol"]))
        result.append({"date": date, "status": "OK", "count": len(rows), "rows": rows,
                       "source": TV_API, "source_name": "TradingView", "source_role": "alternative", "http_status": 200})
    return result


def fetch_calendar(dates: list[str]) -> list[dict]:
    days = []
    nasdaq_unreachable = None
    for date in dates:
        if nasdaq_unreachable is not None:
            day = {"date": date, "status": NF, "reason": "not retried after Nasdaq failed earlier in this run: " + nasdaq_unreachable,
                   "http_status": NF, "attempts": 0, "count": NF, "rows": []}
        else:
            day = fetch_day(date, timeout=10, retries=1)
            if day["status"] != "OK":
                nasdaq_unreachable = day.get("reason", NF)
        if day["status"] == "OK":
            day = dict(day, source=NASDAQ_SOURCE, source_name="Nasdaq")
        days.append(day)

    missing = [d["date"] for d in days if d["status"] != "OK"]
    if missing:
        try:
            fallback = {d["date"]: d for d in fetch_tradingview(missing)}
            for i, day in enumerate(days):
                if day["date"] in fallback and day["status"] != "OK":
                    replacement = fallback[day["date"]]
                    replacement["primary_failure"] = {
                        "source": NASDAQ_SOURCE, "reason": day.get("reason", NF),
                        "http_status": day.get("http_status", NF), "attempts": day.get("attempts", NF),
                    }
                    if not replacement["rows"]:
                        # TradingView coverage differs from Nasdaq's; an empty alternative response
                        # does not establish that there are zero earnings reports.
                        replacement.update(status=NF, count=NF,
                            reason="Alternative source TradingView returned no entries; Nasdaq data unavailable")
                    days[i] = replacement
        except Exception as e:
            for day in days:
                if day["status"] != "OK":
                    day["primary_failure"] = {
                        "source": NASDAQ_SOURCE, "reason": day.get("reason", NF),
                        "http_status": day.get("http_status", NF), "attempts": day.get("attempts", NF),
                    }
                    day["fallback_failure"] = {"source": TV_API, "reason": ("%s: %s" % (type(e).__name__, e))[:200]}
    return days


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out/nasdaq/nasdaq-latest.json")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--date", action="append", help="override date(s) YYYY-MM-DD")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--publish", action="store_true", help="publish to the results branch under results/nasdaq/")
    a = ap.parse_args()
    dates = a.date or window_dates(days=a.days)
    days = fetch_calendar(dates)
    doc = build(days, dates, run_url=a.run_url)
    successful = [d for d in days if d.get("status") == "OK"]
    names = list(dict.fromkeys(d.get("source_name", "Nasdaq") for d in successful))
    sources = list(dict.fromkeys(d.get("source", NASDAQ_SOURCE) for d in successful))
    doc["fallback_used"] = any(d.get("source_name") == "TradingView" for d in days)
    doc["source_name"] = " + ".join(names) if names else NF
    doc["sources"] = sources
    doc["source"] = sources[0] if len(sources) == 1 else (" + ".join(sources) if sources else NF)
    if doc["fallback_used"]:
        doc["alternative_source"] = {
            "name": "TradingView", "role": "alternative", "url": TV_API,
            "note": "Alternative source, not Nasdaq data; coverage differs."
        }
        doc["coverage_note"] = (
            "Alternative source: TradingView covers US stocks returned by its public screener, including OTC listings. "
            "Dates are provider-reported and may be estimates or differ from company announcements. "
            "Fields unavailable from TradingView are NOT_FOUND."
        )
        print("::warning::Nasdaq earnings fetch failed; TradingView fallback supplied data. See per-day source fields.")
    if doc["status"] != "OK":
        print("::error::Earnings calendar fetch incomplete: " + doc["status"] + "; days_ok=" + doc["days_ok"])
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
    # Preserve diagnostics, but never report an incomplete fetch as a successful delivery.
    return 0 if doc["status"] == "OK" else 2


if __name__ == "__main__":
    raise SystemExit(main())
