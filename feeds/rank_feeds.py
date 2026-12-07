#!/usr/bin/env python3
"""Deterministic ranking of hourly feed items against feeds/seat_interests.json. No model.

Reads out/feeds/{arxiv,hf_papers,github_trending}.json, writes out/feeds/ranked.json and
merges `ranking` (top10 per feed: id, title, url, score, terms) into out/feeds/summary.json.
"""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FEEDS = ROOT / "out" / "feeds"


def count_term(text: str, term: str) -> int:
    pat = r"(?<![a-z0-9])" + re.escape(term.lower()) + (r"" if term.endswith("-") or term in ("self-improv", "self-evolv") else r"(?![a-z0-9])")
    return len(re.findall(pat, text))


def score_item(title: str, body: str, groups: dict) -> tuple[float, list[str]]:
    t, b = (title or "").lower(), (body or "").lower()
    total, reasons = 0.0, []
    for g, spec in groups.items():
        hits_t = hits_b = 0
        terms = []
        for term in spec["terms"]:
            ct, cb = count_term(t, term), count_term(b, term)
            if ct or cb:
                terms.append(term)
            hits_t += ct
            hits_b += cb
        if terms:
            pts = spec["weight"] * (min(2 * hits_t, 4) + min(hits_b, 3)) / 3.0
            total += pts
            reasons.append(f"{g}:{'|'.join(terms[:3])}")
    return total, reasons


def load(name: str) -> dict:
    p = FEEDS / f"{name}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {"ok": False, "items": []}


def main() -> int:
    cfg = json.loads((HERE / "seat_interests.json").read_text(encoding="utf-8"))
    groups, pop, top_n = cfg["groups"], cfg["popularity"], cfg["top_n"]
    ranked: dict[str, list] = {}
    # arxiv
    rows = []
    for it in load("arxiv").get("items", []):
        s, why = score_item(it.get("title"), it.get("summary_head"), groups)
        rows.append({"id": it.get("arxiv_id"), "title": it.get("title"), "url": it.get("link"), "score": round(s, 3), "terms": why,
                     "published": it.get("published")})
    ranked["arxiv"] = rows
    # hf papers (title only + upvotes)
    rows = []
    for it in load("hf_papers").get("items", []):
        s, why = score_item(it.get("title"), "", groups)
        up = it.get("upvotes") or 0
        boost = min(up * pop["hf_upvotes_per_point"], pop["hf_cap"])
        if s > 0:
            s += boost
        rows.append({"id": it.get("id"), "title": it.get("title"), "url": it.get("url"), "score": round(s, 3), "terms": why,
                     "upvotes": up})
    ranked["hf_papers"] = rows
    # github
    rows = []
    for it in load("github_trending").get("items", []):
        body = " ".join([it.get("description") or "", " ".join(it.get("topics") or [])])
        s, why = score_item(it.get("full_name"), body, groups)
        stars = it.get("stargazers_count") or 0
        if s > 0 and stars > 0:
            s += min(math.log10(stars + 1) * pop["gh_stars_log10_per_point"], pop["gh_cap"])
        rows.append({"id": it.get("full_name"), "title": it.get("description"), "url": it.get("html_url"), "score": round(s, 3),
                     "terms": why, "stars": stars})
    ranked["github_trending"] = rows
    top = {}
    for k, rows in ranked.items():
        rows.sort(key=lambda r: (-r["score"], str(r["id"])))
        top[k] = [r for r in rows[:top_n]]
    FEEDS.mkdir(parents=True, exist_ok=True)
    (FEEDS / "ranked.json").write_text(json.dumps({"schema": "a7-ranked-v1", "top": top,
        "n_scored": {k: len(v) for k, v in ranked.items()}, "n_nonzero": {k: sum(1 for r in v if r["score"] > 0) for k, v in ranked.items()}},
        indent=2) + "\n", encoding="utf-8")
    sp = FEEDS / "summary.json"
    if sp.is_file():
        s = json.loads(sp.read_text(encoding="utf-8"))
        s["ranking"] = top
        sp.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    for k, rows in top.items():
        print(k, "top:", [(r["id"], r["score"]) for r in rows[:3]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
