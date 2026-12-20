#!/usr/bin/env python3
"""Deterministic relevance-label harvest (AGE-16 / held-out growth). NO model calls. Public arXiv data only.

Pool: arXiv API newest-first by category (cs.MA, cs.AI, cs.CL, cs.SE). For each paper the arXiv HTML bibliography is fetched and matched against
the 22 canonical LLM-agent papers in evals/canon.json (by arXiv id or normalised title). Labels come ONLY from these rules (never from the
title/abstract keyword vocabulary that the evolving rubric scores, so labels are independent of the rubric's terms):
  P1  label 1  bibliography cites >= 3 distinct canonical agent papers
  N1  label 0  bibliography present, cites 0 canonical papers, the words 'agent'/'agentic' appear nowhere in title/abstract/full text, and the
               paper is not cross-listed cs.MA
  anything else (1-2 canon cites; mentions of 'agent' without canon cites; no HTML / no bibliography; fetch error) is LEFT OUT (NOT_FOUND != 0, != 1)
Every row records id, rule, evidence, categories, source URLs and harvest time.
"""
from __future__ import annotations
import json, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html import unescape
from pathlib import Path

UA = "a7-feeds/1.0 (+https://github.com/ThatLife4U/a7-feeds; polite public research harvest; 1 req/3s)"
ROOT = Path(__file__).resolve().parents[1]
NS = {"a": "http://www.w3.org/2005/Atom", "ax": "http://arxiv.org/schemas/atom"}
POOLS = [("cs.MA", 1500), ("cs.AI", 500), ("cs.CL", 400), ("cs.SE", 400), ("cs.LG", 300)]  # AGE-23 widened pool
MAX_FETCH = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else 900
DEADLINE_S = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else 2700
GAP = 3.0


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get(url, timeout=45):
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504): time.sleep(8 * (i + 1)); continue
            return e.code, None
        except Exception:
            time.sleep(4 * (i + 1))
    return None, None


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def listing(cat, n):
    out, start = [], 0
    while len(out) < n:
        q = urllib.parse.urlencode({"search_query": f"cat:{cat}", "sortBy": "submittedDate", "sortOrder": "descending", "start": start, "max_results": 100})
        st, b = get("https://export.arxiv.org/api/query?" + q); time.sleep(GAP)
        if st != 200 or not b: break
        ents = ET.fromstring(b).findall("a:entry", NS)
        if not ents: break
        for e in ents:
            pid = e.find("a:id", NS).text.rsplit("/abs/", 1)[-1]; pid = re.sub(r"v\d+$", "", pid)
            cats = [c.attrib["term"] for c in e.findall("a:category", NS)]
            out.append({"id": pid, "title": " ".join((e.find("a:title", NS).text or "").split()), "body": " ".join((e.find("a:summary", NS).text or "").split()),
                        "published": (e.find("a:published", NS).text or "")[:10], "cats": cats})
        start += 100
    return out[:n]


def bib_text(html_bytes):
    h = html_bytes.decode("utf-8", "replace")
    m = re.search(r'class="[^"]*ltx_bibliography', h)
    if not m: return None, re.sub(r"<[^>]+>", " ", h)
    i = m.start()
    return re.sub(r"<[^>]+>", " ", unescape(h[i:])), re.sub(r"<[^>]+>", " ", h[:i])


def main():
    out_path = Path(sys.argv[1] if len(sys.argv) > 1 else "relevance-v2-additions.jsonl")
    canon = json.loads((ROOT / "evals" / "canon.json").read_text())
    cn = [(c["id"], norm(c["title"])) for c in canon]
    t0 = time.time(); pool, seen = [], set()
    per = {}
    for cat, n in POOLS:
        try: per[cat] = listing(cat, n)
        except Exception as e: per[cat] = []; print("listing failed", cat, e)
        print(cat, len(per[cat]), "listed", flush=True)
    # interleave pools so positives (cs.MA-heavy) and hard negatives (cs.AI/CL/SE-heavy) accrue together under the fetch cap
    order = ["cs.MA", "cs.MA", "cs.MA", "cs.AI", "cs.CL", "cs.SE", "cs.LG"]   # positives accrue mostly from cs.MA, hard negatives from the rest
    while any(per.values()):
        for cat in order:
            if per.get(cat):
                e = per[cat].pop(0)
                if e["id"] not in seen and e["id"][:2] == "26":
                    seen.add(e["id"]); pool.append(e)
    # AGE-23: MERGE with existing labels instead of overwriting, and skip ids already decided or already checked-uncertain,
    # so each run spends its fetch budget on new papers and the held-out pool grows across runs.
    existing = {}
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            if line.strip():
                row0 = json.loads(line); existing[row0["id"]] = row0
    seen_path = Path(str(out_path) + ".seen.json")
    checked = set(json.loads(seen_path.read_text())) if seen_path.exists() else set()
    checked |= set(existing)
    pool_before = len(pool)
    pool = [e for e in pool if e["id"] not in checked]
    stats = {"pool": pool_before, "pool_unchecked": len(pool), "existing_rows": len(existing), "fetched": 0, "no_html": 0, "no_bib": 0,
             "pos_new": 0, "neg_new": 0, "uncertain": 0}
    new_rows = []
    if True:
        for e in pool:
            if stats["fetched"] >= MAX_FETCH or time.time() - t0 > DEADLINE_S: break
            st, b = get(f"https://arxiv.org/html/{e['id']}"); time.sleep(GAP); stats["fetched"] += 1
            if st != 200 or not b: stats["no_html"] += 1; continue
            bib, body = bib_text(b)
            if bib is None: stats["no_bib"] += 1; continue
            nb = norm(bib); hits = sorted({cid for cid, nt in cn if (cid in bib) or (len(nt) > 12 and nt in nb)})
            body_l = (body + " " + e["title"] + " " + e["body"]).lower()
            mentions = len(re.findall(r"\bagent", body_l))
            row = {"id": e["id"], "title": e["title"], "body": e["body"][:1500], "published": e["published"], "categories": e["cats"],
                   "source": f"arxiv-api+https://arxiv.org/html/{e['id']}", "harvested_utc": utc()}
            checked.add(e["id"])
            if len(hits) >= 3:
                row.update(label=1, why="P1-bib-cites>=3-canon", evidence={"canon_cited": hits, "n_canon": len(hits), "agent_mentions": mentions}); stats["pos_new"] += 1
            elif not hits and mentions == 0 and "cs.MA" not in e["cats"]:
                row.update(label=0, why="N1-no-canon-no-agent-fulltext", evidence={"canon_cited": [], "agent_mentions": 0}); stats["neg_new"] += 1
            else:
                stats["uncertain"] += 1; continue
            new_rows.append(row)
            if stats["fetched"] % 50 == 0: print(json.dumps(stats), flush=True)
    merged = dict(existing)
    for row in new_rows:
        merged.setdefault(row["id"], row)
    with out_path.open("w") as f:
        for row in merged.values():
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    seen_path.write_text(json.dumps(sorted(checked)) + "\n")
    stats["pos"] = sum(1 for r in merged.values() if r.get("label") == 1)
    stats["neg"] = sum(1 for r in merged.values() if r.get("label") == 0)
    stats["rows_total"] = len(merged)
    stats["elapsed_s"] = round(time.time() - t0); stats["finished_utc"] = utc()
    Path(str(out_path) + ".stats.json").write_text(json.dumps(stats, indent=1) + "\n")
    print("DONE", json.dumps(stats))


if __name__ == "__main__":
    main()
