#!/usr/bin/env python3
"""Offline selftest for collect/extra.py (canned payloads, no network)."""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import extra
RSS = b'<?xml version="1.0"?><rss version="2.0"><channel><item><title>Introducing X</title><link>https://a/x</link><pubDate>Fri, 11 Dec 2026 10:00:00 GMT</pubDate></item><item><title>Older</title><link>https://a/y</link><pubDate>Thu, 10 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>'
ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="https://b/z"/><updated>2026-12-11T01:02:03Z</updated></entry></feed>'
f = 0
def chk(n, c):
    global f; print(("PASS " if c else "FAIL ") + n); f += 0 if c else 1
chk("rss parse", [e["link"] for e in extra.parse_feed(RSS)] == ["https://a/x", "https://a/y"] and extra.parse_feed(RSS)[0]["published"] == "2026-12-11T10:00:00Z")
chk("atom parse", extra.parse_feed(ATOM)[0]["link"] == "https://b/z" and extra.parse_feed(ATOM)[0]["published"] == "2026-12-11T01:02:03Z")
extra.get = lambda url, raw=False, **k: RSS if raw else None
items, snap, ch, ex = extra.c_lab_blogs({"https://a/y": "Older"})
chk("lab_blogs new-only changes", [c["key"] for c in ch] == ["https://a/x"] and len(items) == 2 * len(extra.LAB_FEEDS) or len(items) == 2)
def fake(url, raw=False, **k):
    if "known_exploited" in url:
        return {"catalogVersion": "v", "dateReleased": "d", "vulnerabilities": [{"cveID": "CVE-1", "dateAdded": "2099-01-01", "vendorProject": "V", "product": "P", "vulnerabilityName": "n"}, {"cveID": "CVE-0", "dateAdded": "2001-01-01"}]}
    if "datasets-server" in url:
        return {"rows": [{"row": {"model_name": "m1", "index_score": 10.0, "category": "overall"}}, {"row": {"model_name": "m2", "rating": 20.0, "category": "overall"}}, {"row": {"model_name": "m3", "rating": 30.0, "category": "x"}}]}
    return [{"id": "lab/m", "createdAt": "2026-12-01T00:00:00.000Z", "likes": 1}]
extra.get = fake
i, s, c, e = extra.c_cisa_kev({"CVE-0": "2001-01-01"})
chk("kev: window + new id", [x["id"] for x in i] == ["CVE-1"] and [x["key"] for x in c] == ["CVE-1"] and e["catalog_total"] == 2)
i, s, c, e = extra.c_lmarena_extra({})
chk("arenas: overall only, ranked by score", [x["model"] for x in i if x["arena"] == "document"] == ["m2", "m1"] and e["top3"]["document"][0] == "m2")
i, s, c, e = extra.c_hf_lab_models({})
chk("hf_lab_models items", len(i) == len(extra.HF_LABS) and c[0]["kind"] == "new")
print("ALL PASS" if not f else f"{f} FAIL"); sys.exit(1 if f else 0)
