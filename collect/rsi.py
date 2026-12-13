#!/usr/bin/env python3
"""RSI-coding leg for a7-feeds (recursive self-improvement applied to code). Stdlib only, public keyless URLs, deterministic, no model.
rsi_arxiv       arXiv cs.SE/cs.AI/cs.LG/cs.PL newest papers whose title/abstract match RSI terms AND mention code/software (post-filter)
rsi_repos       curated repos behind STOP / Voyager / Darwin Godel Machine / SICA / Godel Agent / OpenEvolve-style search: release + push + star deltas
rsi_benchmarks  measurability lens: SWE-bench boards (top results with dates) + LiveCodeBench (mean pass@1 computed from the public per-question file)
Errors are NOT_FOUND (never 0). A source errors only if every sub-fetch failed.
"""
from __future__ import annotations
import json, math, os, re, time, urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import extra as X

NS = {"a": "http://www.w3.org/2005/Atom"}
CATS = "(cat:cs.SE OR cat:cs.AI OR cat:cs.LG OR cat:cs.PL)"
PHRASES = ["recursive self-improvement", "self-improving", "self-editing", "self-debugging", "self-rewarding", "self-evolving", "code evolution",
           "evolutionary code", "evolutionary search", "self-taught optimizer", "godel", "self-modifying", "self-referential", "self-improvement"]
TERM_RES = {p: re.compile(re.escape(p).replace(r"\-", r"[- ]"), re.I) for p in PHRASES + ["alphaevolve", "darwin godel"]}
CODE_RE = re.compile(r"\b(code|coding|software|program(?:s|ming)?|repositor\w+|swe-bench|compiler|debug\w*|pull request|unit test\w*)\b", re.I)
REPOS = ["MineDojo/Voyager", "jennyzzt/dgm", "MaximeRobeyns/self_improving_coding_agent", "Arvid-pku/Godel_Agent", "codelion/openevolve",
         "SakanaAI/ShinkaEvolve", "SakanaAI/AI-Scientist", "SakanaAI/AI-Scientist-v2", "google-deepmind/alphaevolve_results", "microsoft/stop",
         "All-Hands-AI/OpenHands", "SWE-agent/SWE-agent", "SWE-agent/mini-swe-agent", "LiveCodeBench/LiveCodeBench", "SWE-bench/SWE-bench"]
SWE_URL = "https://raw.githubusercontent.com/SWE-bench/swe-bench.github.io/master/data/leaderboards.json"
LCB_URL = "https://livecodebench.github.io/performances_generation.json"


def c_rsi_arxiv(prev):
    items, errors, byid = [], [], {}
    for ph in PHRASES:
        q = urllib.parse.urlencode({"search_query": f'abs:"{ph}" AND {CATS}', "sortBy": "submittedDate", "sortOrder": "descending", "start": 0, "max_results": 40})
        try:
            b = X.get("https://export.arxiv.org/api/query?" + q, raw=True)
        except Exception as e:
            errors.append(f"{ph}: {str(e)[:80]}"); time.sleep(3); continue
        time.sleep(3)
        for e in ET.fromstring(b).findall("a:entry", NS):
            pid = re.sub(r"v\d+$", "", e.find("a:id", NS).text.rsplit("/abs/", 1)[-1])
            title = " ".join((e.find("a:title", NS).text or "").split()); body = " ".join((e.find("a:summary", NS).text or "").split())
            text = title + " " + body
            if not CODE_RE.search(text): continue
            terms = sorted(p for p, r in TERM_RES.items() if r.search(text))
            if not terms: continue
            byid[pid] = {"id": pid, "title": title[:200], "published": (e.find("a:published", NS).text or "")[:10], "terms": terms,
                         "cats": [c.attrib["term"] for c in e.findall("a:category", NS)][:5], "code_mentions": len(CODE_RE.findall(text))}
    items = sorted(byid.values(), key=lambda x: (x["published"], len(x["terms"])), reverse=True)
    if not items and len(errors) >= len(PHRASES): raise RuntimeError("all arXiv RSI queries failed: " + "; ".join(errors)[:300])
    snap = {i["id"]: i["published"] for i in items}
    ch = [{"kind": "new", "key": i["id"], "title": i["title"][:110], "published": i["published"], "terms": i["terms"][:3]} for i in items if i["id"] not in prev]
    return items, snap, ch, {"latest": [(i["id"], i["published"], i["title"][:80]) for i in items[:6]], "n_queries": len(PHRASES), "errors": errors}


def c_rsi_repos(prev):
    items, snap, errors = [], {}, []
    tok = os.environ.get("GITHUB_TOKEN"); h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if tok: h["Authorization"] = f"Bearer {tok}"
    import urllib.request
    def gh(path):
        with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers={"User-Agent": X.UA, **h}), timeout=30) as r:
            return json.loads(r.read())
    for full in REPOS:
        try:
            r = gh(f"/repos/{full}")
            rel = None
            try:
                rl = gh(f"/repos/{full}/releases?per_page=1")
                if rl: rel = rl[0].get("tag_name")
            except Exception: pass
            items.append({"id": r["full_name"], "stars": r.get("stargazers_count"), "pushed_at": r.get("pushed_at"), "archived": r.get("archived"),
                          "latest_release": rel, "license": (r.get("license") or {}).get("spdx_id"), "url": r.get("html_url")})
            snap[full] = {"stars": r.get("stargazers_count"), "pushed_at": r.get("pushed_at"), "tag": rel}
        except Exception as e:
            errors.append(f"{full}: {str(e)[:70]}")
    if not items: raise RuntimeError("all RSI repo queries failed: " + "; ".join(errors)[:300])
    ch = []
    for k, v in snap.items():
        p = prev.get(k)
        if not p: continue
        if v["tag"] and p.get("tag") != v["tag"]: ch.append({"kind": "release", "key": k, "from": p.get("tag"), "to": v["tag"]})
        if v["pushed_at"] != p.get("pushed_at"): ch.append({"kind": "pushed", "key": k, "at": v["pushed_at"]})
    ch.sort(key=lambda c: c["kind"] != "release")
    return items, snap, ch, {"most_recent_push": sorted([(i["pushed_at"], i["id"]) for i in items], reverse=True)[:5], "errors": errors}


def c_rsi_benchmarks(prev):
    items, snap, errors, top = [], {}, [], {}
    try:
        d = X.get(SWE_URL, timeout=60)
        for lb in d.get("leaderboards", []):
            rs = [r for r in lb.get("results", []) if isinstance(r.get("resolved"), (int, float))]
            rs.sort(key=lambda r: -r["resolved"])
            for r in rs[:10]:
                k = f"swebench:{lb.get('name')}|{r.get('name')}"
                items.append({"id": k, "benchmark": f"SWE-bench {lb.get('name')}", "entry": r.get("name"), "score": r["resolved"], "date": r.get("date"), "open_source": r.get("os_model"), "checked": r.get("checked")})
                snap[k] = r["resolved"]
            if rs: top[f"SWE-bench {lb.get('name')}"] = (rs[0].get("name"), rs[0]["resolved"], rs[0].get("date"))
    except Exception as e:
        errors.append(f"swebench: {str(e)[:100]}")
    try:
        d = X.get(LCB_URL, timeout=90)
        rows = [r for r in d.get("performances", []) if isinstance(r.get("pass@1"), (int, float)) and r.get("date")]
        if rows:
            latest = max(r["date"] for r in rows); cutoff = latest - 180 * 86400 * 1000
            win = [r for r in rows if r["date"] >= cutoff]; by = {}
            for r in win: by.setdefault(r["model"], []).append(r["pass@1"])
            rank = sorted(((sum(v) / len(v), len(v), m) for m, v in by.items() if len(v) >= 30), reverse=True)[:15]
            wd = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")
            for sc, n, m in rank:
                k = f"livecodebench:{m}"
                items.append({"id": k, "benchmark": "LiveCodeBench generation (collector-computed mean pass@1, questions in last 180 days of the file)", "entry": m, "score": round(sc, 2), "n_questions": n,
                              "window": f"{wd(cutoff)}..{wd(latest)}"}); snap[k] = round(sc, 2)
            if rank: top["LiveCodeBench"] = (rank[0][2], round(rank[0][0], 2), f"n={rank[0][1]}, questions {wd(cutoff)}..{wd(latest)}")
    except Exception as e:
        errors.append(f"livecodebench: {str(e)[:100]}")
    if not items: raise RuntimeError("all benchmark fetches failed: " + "; ".join(errors)[:300])
    ch = []
    for k, v in snap.items():
        if k not in prev: ch.append({"kind": "new", "key": k, "score": v})
        elif prev[k] != v: ch.append({"kind": "moved", "key": k, "from": prev[k], "to": v})
    return items, snap, ch, {"top": top, "errors": errors, "note": "scores are as published by each leaderboard; LiveCodeBench mean is computed here from the public per-question file, not an official score"}
