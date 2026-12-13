#!/usr/bin/env python3
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import extra, rsi
f = 0
def chk(n, c):
    global f; print(("PASS " if c else "FAIL ") + n); f += 0 if c else 1
ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2612.00001v2</id><title>Self-improving coding agents</title><summary>We study recursive self-improvement of a software agent that edits its own code.</summary><published>2026-12-01T00:00:00Z</published><category term="cs.SE"/></entry><entry><id>http://arxiv.org/abs/2612.00002v1</id><title>Self-improving image models</title><summary>Diffusion training of image models.</summary><published>2026-12-02T00:00:00Z</published><category term="cs.LG"/></entry></feed>'
extra.get = lambda url, raw=False, **k: ATOM
rsi.time.sleep = lambda s: None
items, snap, ch, ex = rsi.c_rsi_arxiv({})
chk("arxiv: code+term filter keeps only the SE paper", [i["id"] for i in items] == ["2612.00001"] and "recursive self-improvement" in items[0]["terms"])
chk("arxiv: new-only changes", [c["key"] for c in ch] == ["2612.00001"] and not rsi.c_rsi_arxiv({"2612.00001": "x"})[2])
SWE = {"leaderboards": [{"name": "Verified", "results": [{"name": "A", "resolved": 70.0, "date": "2026-01-01"}, {"name": "B", "resolved": 80.0, "date": "2026-02-01"}, {"name": "C", "resolved": None}]}]}
D = 86400000
LCB = {"performances": [{"model": "m1", "date": 1000 * D, "pass@1": 50.0}] * 40 + [{"model": "m2", "date": 1100 * D, "pass@1": 70.0}] * 40 + [{"model": "old", "date": 100 * D, "pass@1": 99.0}] * 40}
extra.get = lambda url, raw=False, timeout=30, **k: SWE if "swe-bench" in url else LCB
items, snap, ch, ex = rsi.c_rsi_benchmarks({"swebench:Verified|A": 70.0})
chk("bench: SWE top sorted + null score skipped", ex["top"]["SWE-bench Verified"][0] == "B" and len(snap) >= 2)
chk("bench: LCB window excludes old questions", ex["top"]["LiveCodeBench"][0] == "m2" and "livecodebench:old" not in snap)
chk("bench: new entry reported as new, unchanged not", [c["key"] for c in ch if c["kind"] == "new" and c["key"].startswith("swebench")] == ["swebench:Verified|B"])
print("ALL PASS" if not f else f"{f} FAIL"); sys.exit(1 if f else 0)
