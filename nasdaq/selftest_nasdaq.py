#!/usr/bin/env python3
"""Selftest for ci/nasdaq_earnings.py. Offline fixtures only (no network). Prints n/N."""
from __future__ import annotations

import io
import json
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nasdaq_earnings as ne  # noqa: E402

NF = "NOT_FOUND"
results = []


def check(name, cond):
    results.append((name, bool(cond)))


class Resp:
    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


GOOD = {"data": {"asOf": "Mon, Dec 28, 2026", "headers": {"symbol": "Symbol"}, "rows": [
    {"symbol": "AAA", "name": "Alpha", "time": "time-pre-market", "marketCap": "$1,000", "fiscalQuarterEnding": "Nov/2026",
     "epsForecast": "$0.10", "noOfEsts": "3", "lastYearEPS": "$0.05", "lastYearRptDt": "12/29/2025"},
    {"symbol": "BBB", "name": "Beta", "epsForecast": "N/A"},
]}, "status": {"rCode": 200}}

# 1 parsing
d = ne.parse_day("2026-12-28", GOOD)
check("parse rows count 2", d["status"] == "OK" and d["count"] == 2)
check("parse keeps symbol", d["rows"][0]["symbol"] == "AAA")
# 2 missing fields -> NOT_FOUND, never 0
r1 = d["rows"][1]
check("missing field NOT_FOUND", r1["marketCap"] == NF and r1["time"] == NF and r1["noOfEsts"] == NF)
check("N/A field NOT_FOUND", r1["epsForecast"] == NF)
check("missing not zero", 0 not in (r1["marketCap"], r1["noOfEsts"]))
# 3 rows null with asOf = real empty day
d = ne.parse_day("2026-12-27", {"data": {"asOf": "Sun", "headers": {}, "rows": None}})
check("rows null + asOf is OK count 0", d["status"] == "OK" and d["count"] == 0)
# 4 data null -> NOT_FOUND
d = ne.parse_day("2026-12-28", {"data": None, "status": {"rCode": 400}})
check("data null NOT_FOUND", d["status"] == NF and d["count"] == NF)
# 5 bad shapes
check("non-dict payload NOT_FOUND", ne.parse_day("x", [1])["count"] == NF)
check("rows not list NOT_FOUND", ne.parse_day("x", {"data": {"rows": "a"}})["status"] == NF)
check("rows missing NOT_FOUND", ne.parse_day("x", {"data": {}})["count"] == NF)
# 6 window formatting
w = ne.window_dates(datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc))
check("window today+tomorrow", w == ["2026-12-28", "2026-12-29"])
w = ne.window_dates(datetime(2026, 12, 29, 3, 0, tzinfo=timezone.utc))  # 22:00 ET Dec 28
check("window uses New York date", w == ["2026-12-28", "2026-12-29"])
w = ne.window_dates(datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc))
check("window crosses month", w == ["2026-12-31", "2027-01-01"])
check("window format YYYY-MM-DD", all(len(x) == 10 and x[4] == "-" for x in w))
# 7 HTTP error handling
def http_403(req, timeout=0):
    raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {}, io.BytesIO(b""))
ne.time.sleep = lambda s: None
d = ne.fetch_day("2026-12-28", opener=http_403)
check("HTTP 403 NOT_FOUND", d["status"] == NF and d["http_status"] == 403 and d["count"] == NF)
check("HTTP 403 no retry", d["attempts"] == 1)
calls = {"n": 0}
def timeout_opener(req, timeout=0):
    calls["n"] += 1
    raise TimeoutError("timed out")
d = ne.fetch_day("2026-12-28", opener=timeout_opener)
check("timeout -> HTTP 000 NOT_FOUND", d["status"] == NF and d["http_status"] == "000" and d["count"] == NF)
check("timeout retried 3", calls["n"] == 3)
d = ne.fetch_day("2026-12-28", opener=lambda req, timeout=0: Resp(b"<html>blocked</html>"))
check("non-JSON NOT_FOUND", d["status"] == NF and d["count"] == NF)
d = ne.fetch_day("2026-12-28", opener=lambda req, timeout=0: Resp(GOOD))
check("fetch OK", d["status"] == "OK" and d["count"] == 2 and d["http_status"] == 200)
# 8 request shape
seen = {}
def spy(req, timeout=0):
    seen["url"] = req.full_url
    seen["ua"] = req.get_header("User-agent")
    return Resp(GOOD)
ne.fetch_day("2026-12-30", opener=spy)
check("url has date", seen["url"] == "https://api.nasdaq.com/api/calendar/earnings?date=2026-12-30")
check("browser UA", "Mozilla/5.0" in (seen["ua"] or ""))
# 9 document status
ok = ne.parse_day("a", GOOD)
bad = {"date": "b", "status": NF, "count": NF, "rows": []}
doc = ne.build([ok, bad], ["a", "b"])
check("doc PARTIAL", doc["status"] == "PARTIAL" and doc["days_ok"] == "1/2")
doc = ne.build([bad, bad], ["a", "b"])
check("doc all fail NOT_FOUND rows", doc["status"] == NF and doc["rows_total_ok_days"] == NF)
doc = ne.build([ok, ok], ["a", "b"])
check("doc OK", doc["status"] == "OK" and doc["rows_total_ok_days"] == 4 and doc["model_calls"] == 0)

n = sum(1 for _, c in results if c)
for name, c in results:
    print(("PASS " if c else "FAIL ") + name)
print("nasdaq selftest %d/%d" % (n, len(results)))
sys.exit(0 if n == len(results) else 1)
