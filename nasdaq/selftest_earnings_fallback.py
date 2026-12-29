#!/usr/bin/env python3
"""Offline tests for Nasdaq -> TradingView fallback."""
import io, json, sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).parent))
import nasdaq_earnings as E

DATES = ["2026-12-28", "2026-12-29"]
checks = 0
def check(c, msg):
    global checks
    checks += 1
    if not c:
        raise AssertionError(msg)

class Response(io.BytesIO):
    status = 200

def opener(req, timeout=20):
    q = json.loads(req.data)
    lo = q["filter"][0]["right"][0]
    day = datetime.fromtimestamp(lo, ZoneInfo("America/New_York")).date().isoformat()
    data = []
    if day == DATES[0]:
        data = [{"s": "NASDAQ:TEST", "d": ["TEST", "Test Company", lo + 3600, lo + 3600, 1.2, 1000, "stock"]}]
    return Response(json.dumps({"totalCount": len(data), "data": data}).encode())

def missing(date, **kw):
    return {"date": date, "status": E.NF, "reason": "TimeoutError: test", "http_status": "000",
            "attempts": 1, "count": E.NF, "rows": []}

orig_day, orig_tv = E.fetch_day, E.fetch_tradingview
try:
    tv = orig_tv(DATES, opener=opener)
    check(tv[0]["count"] == 1, "duplicate listings must be merged")
    check(tv[0]["rows"][0]["source"] == "TradingView", "row source label")
    check(tv[0]["rows"][0]["time"] == E.NF, "unknown field must remain NOT_FOUND")
    check(tv[0]["source_role"] == "alternative" and tv[0]["rows"][0]["source_role"] == "alternative",
          "TradingView is labeled as an alternative source")

    calls = []
    def fail(date, **kw):
        calls.append(date)
        return missing(date)
    E.fetch_day = fail
    E.fetch_tradingview = lambda dates: orig_tv(dates, opener=opener)
    days = E.fetch_calendar(DATES)
    check(len(calls) == 1, "do not repeat an unreachable primary")
    check([d["status"] for d in days] == ["OK", E.NF] and days[1]["count"] == E.NF,
          "fallback succeeds; empty alternative response does not establish zero earnings")
    check(all(d["source_name"] == "TradingView" and d["primary_failure"]["source"] == E.NASDAQ_SOURCE for d in days),
          "fallback provenance")

    def broken(dates):
        raise TimeoutError("fallback test")
    E.fetch_tradingview = broken
    days = E.fetch_calendar(DATES)
    doc = E.build(days, DATES)
    check(doc["status"] == E.NF and doc["rows_total_ok_days"] == E.NF, "total failure is NOT_FOUND")
    check(all(d["count"] == E.NF and d["fallback_failure"] for d in days), "per-day failure preserved")

    E.fetch_day = lambda date, **kw: {"date": date, "status": "OK", "count": 0, "rows": [], "http_status": 200}
    days = E.fetch_calendar(DATES)
    check(all(d["source_name"] == "Nasdaq" for d in days), "successful empty Nasdaq day does not fall back")

    def bad(req, timeout=20):
        return Response(b'{"error":"unavailable"}')
    try:
        orig_tv(DATES, opener=bad)
    except ValueError:
        check(True, "")
    else:
        raise AssertionError("malformed fallback response accepted")
finally:
    E.fetch_day, E.fetch_tradingview = orig_day, orig_tv
print(f"RESULT PASS {checks}/{checks} earnings fallback checks")
