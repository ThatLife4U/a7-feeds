#!/usr/bin/env python3
"""AGE-23 frontier scout for a7-feeds. Stdlib only, public keyless URLs, no model calls.
Tracks three frontier lanes and writes data/frontier/<lane>/<date>.jsonl + data/frontier/latest.json:
  small_models   HF Hub newest/most-downloaded GGUF + small open-weight models (<= ~9B) from major labs
  computer_use   GitHub repos + arXiv for computer-use / GUI / browser agent harnesses (NOCA-class, OSWorld-style)
  rsi_eval       arXiv papers on recursive self-improvement, self-evolving agents, agent evaluation / rubric judges
Errors are recorded as NOT_FOUND, never 0. usage: frontier_scout.py DATA_DIR
"""
from __future__ import annotations
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

DATA = sys.argv[1] if len(sys.argv) > 1 else "data"
UA = "a7-feeds-frontier-scout/1.0 (+https://github.com/ThatLife4U/a7-feeds)"
NF = "NOT_FOUND"


def get(url, headers=None, timeout=40):
    h = {"User-Agent": UA}
    h.update(headers or {})
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(6 * (i + 1)); continue
            return e.code, None
        except Exception:
            time.sleep(3 * (i + 1))
    return None, None


def arxiv(query, n=60):
    q = urllib.parse.urlencode({"search_query": query, "sortBy": "submittedDate", "sortOrder": "descending", "start": 0, "max_results": n})
    st, b = get("https://export.arxiv.org/api/query?" + q)
    time.sleep(3)
    if st != 200 or not b:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(b).findall("a:entry", ns):
        pid = re.sub(r"v\d+$", "", e.find("a:id", ns).text.rsplit("/abs/", 1)[-1])
        out.append({"id": pid, "title": " ".join((e.find("a:title", ns).text or "").split())[:220],
                    "published": (e.find("a:published", ns).text or "")[:10],
                    "cats": [c.attrib["term"] for c in e.findall("a:category", ns)][:5], "url": f"https://arxiv.org/abs/{pid}"})
    return out


def gh_repos(query, n=30):
    tok = os.environ.get("GITHUB_TOKEN")
    h = {"Accept": "application/vnd.github+json"}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    q = urllib.parse.urlencode({"q": query, "sort": "updated", "order": "desc", "per_page": n})
    st, b = get("https://api.github.com/search/repositories?" + q, h)
    if st != 200 or not b:
        return None
    return [{"repo": x["full_name"], "stars": x.get("stargazers_count", NF), "pushed_at": x.get("pushed_at"),
             "desc": (x.get("description") or "")[:200], "url": x.get("html_url")} for x in json.loads(b).get("items", [])]


def hf_models():
    items, errs = {}, []
    for params in ({"filter": "gguf", "sort": "lastModified", "limit": 100}, {"filter": "gguf", "sort": "downloads", "limit": 100},
                   {"search": "Nemotron", "sort": "lastModified", "limit": 60}, {"search": "small agent", "sort": "lastModified", "limit": 60}):
        st, b = get("https://huggingface.co/api/models?" + urllib.parse.urlencode(params))
        if st != 200 or not b:
            errs.append(f"hf {params}: HTTP {st}"); continue
        for m in json.loads(b):
            mid = m.get("id") or m.get("modelId")
            if not mid:
                continue
            items[mid] = {"id": mid, "downloads": m.get("downloads", NF), "likes": m.get("likes", NF),
                          "lastModified": m.get("lastModified"), "pipeline_tag": m.get("pipeline_tag"),
                          "url": f"https://huggingface.co/{mid}"}
    small = re.compile(r"(?i)(\b|-)(0\.\d+b|[1-9]b|e[1-4]b|mini|small|nano|tiny|[1-9]\.\d+b)\b")
    rows = [dict(v, small_hint=bool(small.search(v["id"]))) for v in items.values()]
    rows.sort(key=lambda x: (x.get("lastModified") or ""), reverse=True)
    return (rows if rows else None), errs


def main():
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    lanes, status = {}, {}

    rows, errs = hf_models()
    lanes["small_models"] = rows if rows is not None else NF
    status["small_models"] = {"n": len(rows) if rows is not None else NF, "errors": errs}

    cu_repos = []
    cu_err = []
    for q in ("computer use agent", "computer-use agent harness", "GUI agent", "browser agent framework", "NOCA nvidia"):
        r = gh_repos(q)
        if r is None:
            cu_err.append(f"gh search {q}: failed")
        else:
            cu_repos += r
    cu_p = arxiv('(abs:"computer use" OR abs:"computer-use" OR abs:"GUI agent" OR ti:"OSWorld") AND (cat:cs.AI OR cat:cs.CL OR cat:cs.HC OR cat:cs.LG)')
    dedup = {x["repo"]: x for x in cu_repos}
    lanes["computer_use"] = {"repos": list(dedup.values()) if dedup else (NF if cu_err else []), "papers": cu_p if cu_p is not None else NF}
    status["computer_use"] = {"repos_n": len(dedup) if dedup else (NF if cu_err else 0), "papers_n": len(cu_p) if cu_p is not None else NF, "errors": cu_err}

    rsi = arxiv('(abs:"recursive self-improvement" OR abs:"self-evolving agent" OR abs:"self-improving agent" OR abs:"agent evaluation" OR abs:"rubric" OR abs:"LLM-as-a-judge") AND (cat:cs.AI OR cat:cs.CL OR cat:cs.LG OR cat:cs.SE OR cat:cs.MA)', 80)
    lanes["rsi_eval"] = rsi if rsi is not None else NF
    status["rsi_eval"] = {"n": len(rsi) if rsi is not None else NF}

    for lane, content in lanes.items():
        d = os.path.join(DATA, "frontier", lane)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{day}.jsonl"), "w") as f:
            rows = content if isinstance(content, list) else ((content.get("repos") if isinstance(content.get("repos"), list) else []) + (content.get("papers") if isinstance(content.get("papers"), list) else []))
            for x in rows:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
    latest = {"schema": "a7-frontier-scout-v1", "at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": status,
              "top": {k: (v[:10] if isinstance(v, list) else v) for k, v in lanes.items()}}
    os.makedirs(os.path.join(DATA, "frontier"), exist_ok=True)
    with open(os.path.join(DATA, "frontier", "latest.json"), "w") as f:
        json.dump(latest, f, indent=1)
    print(json.dumps(status))


if __name__ == "__main__":
    main()
