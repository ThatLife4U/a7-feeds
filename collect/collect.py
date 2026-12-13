#!/usr/bin/env python3
"""a7-feeds collectors. Stdlib (+ optional PyYAML). Public, keyless inputs only; GITHUB_TOKEN only for api.github.com.

Usage: python collect/collect.py --cadence 6h|daily|weekly --data DATA_DIR
Per source writes:
  DATA/<source>/<YYYY-MM-DD>.jsonl   dated items (metadata + links + small stats only)
  DATA/state/<source>.json           previous snapshot for diffs + last_ok_n
  DATA/status/<source>.json          status ok|empty|error, n (NOT_FOUND on error, never 0 for missing), changes
Then rebuilds DATA/digest/latest.json (+ .md) from every status file.
Exit 2 if any source regressed (previous n>0, now empty/error) -> selftest failure (data still written first).
"""
from __future__ import annotations
import argparse, csv, io, json, math, os, re, sys, time, traceback, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config" / "watch.json").read_text())
UA = "a7-feeds/1.0 (+https://github.com/ThatLife4U/a7-feeds; public research collector)"
NF = "NOT_FOUND"
GH_TOKEN = os.environ.get("GITHUB_TOKEN")
NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")


def utc(dt=None):
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def get(url, accept=None, headers=None, timeout=30, tries=3, raw=False):
    h = {"User-Agent": UA}
    if accept: h["Accept"] = accept
    if headers: h.update(headers)
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                b = r.read()
                return b if raw else json.loads(b.decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code} {url[:120]}"
            if e.code in (429, 500, 502, 503, 504):
                ra = e.headers.get("Retry-After")
                time.sleep(min(int(ra) if ra and ra.isdigit() else 5 * (i + 1) ** 2, 60)); continue
            raise RuntimeError(last)
        except Exception as e:  # network
            last = f"{type(e).__name__}: {e}"; time.sleep(3 * (i + 1))
    raise RuntimeError(last or "unknown error")


def gh(path):
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if GH_TOKEN: h["Authorization"] = f"Bearer {GH_TOKEN}"
    return get("https://api.github.com" + path, headers=h)


# ---------------------------------------------------------------- collectors
# Each returns (items:list[dict], snapshot:dict, changes:list[dict]) given prev snapshot.

def _rank_diff(prev, cur, label):
    ch = []
    for k, v in cur.items():
        if k not in prev: ch.append({"kind": "new", "key": k, label: v})
        elif prev[k] != v: ch.append({"kind": "moved", "key": k, "from": prev[k], "to": v})
    for k in prev:
        if k not in cur: ch.append({"kind": "dropped", "key": k})
    return ch


def c_swebench(prev):
    d = get("https://raw.githubusercontent.com/SWE-bench/swe-bench.github.io/master/data/leaderboards.json")
    items, snap = [], {}
    for lb in d.get("leaderboards", []):
        for r in lb.get("results", []):
            key = f"{lb.get('name')}|{r.get('name')}"
            items.append({"id": key, "board": lb.get("name"), "name": r.get("name"), "resolved": r.get("resolved"),
                          "date": r.get("date"), "model": r.get("model_display"), "model_org": r.get("model_org"),
                          "agent": r.get("agent"), "os_model": r.get("os_model"), "checked": r.get("checked"),
                          "cost": r.get("cost"), "site": r.get("site")})
            snap[key] = r.get("resolved")
    ch = [c for c in _rank_diff(prev, snap, "resolved") if c["kind"] != "dropped" or True]
    # surface the top entries of Verified as context
    top = sorted([i for i in items if i["board"] == "Verified" and isinstance(i["resolved"], (int, float))],
                 key=lambda x: -x["resolved"])[:5]
    return items, snap, ch, {"top_verified": [(t["name"], t["resolved"], t["date"]) for t in top]}


def c_aider(prev):
    b = get("https://raw.githubusercontent.com/Aider-AI/aider/main/aider/website/_data/polyglot_leaderboard.yml", raw=True)
    import yaml  # installed in workflow
    rows = yaml.safe_load(b) or []
    items, snap = [], {}
    for r in rows:
        k = str(r.get("dirname") or r.get("model"))
        items.append({"id": k, "model": r.get("model"), "pass_rate_2": r.get("pass_rate_2"), "date": str(r.get("date")),
                      "edit_format": r.get("edit_format"), "total_cost": r.get("total_cost")})
        snap[k] = r.get("pass_rate_2")
    top = sorted([i for i in items if isinstance(i["pass_rate_2"], (int, float))], key=lambda x: -x["pass_rate_2"])[:5]
    return items, snap, _rank_diff(prev, snap, "pass_rate_2"), {"top": [(t["model"], t["pass_rate_2"]) for t in top]}


def c_openrouter(prev):
    d = get("https://openrouter.ai/api/v1/models")["data"]
    items, snap = [], {}
    for m in d:
        p = m.get("pricing") or {}
        items.append({"id": m["id"], "name": m.get("name"), "created": m.get("created"), "context_length": m.get("context_length"),
                      "open_weight": m.get("is_open_weight"), "hf_id": m.get("hugging_face_id"),
                      "prompt_usd": p.get("prompt"), "completion_usd": p.get("completion")})
        snap[m["id"]] = f"{p.get('prompt')}/{p.get('completion')}"
    ch = []
    for c in _rank_diff(prev, snap, "price"):
        ch.append({**c, "kind": {"moved": "price_change"}.get(c["kind"], c["kind"])})
    newest = sorted(items, key=lambda x: -(x["created"] or 0))[:5]
    return items, snap, ch, {"newest": [n["id"] for n in newest]}


def c_lmarena(prev):
    items, snap = [], {}
    for cfg in CFG["lmarena_configs"]:
        q = urllib.parse.urlencode({"dataset": "lmarena-ai/leaderboard-dataset", "config": cfg, "split": "latest", "offset": 0, "length": 100})
        d = get("https://datasets-server.huggingface.co/rows?" + q)
        for row in d.get("rows", []):
            r = row["row"]
            if r.get("category") not in (None, "overall"): continue
            key = f"{cfg}|{r.get('model_name')}"
            items.append({"id": key, "arena": cfg, "model": r.get("model_name"), "org": r.get("organization"), "rank": r.get("rank"),
                          "rating": round(r["rating"], 1) if r.get("rating") else None, "votes": r.get("vote_count"),
                          "license": r.get("license"), "published": r.get("leaderboard_publish_date")})
            snap[key] = r.get("rank")
    top = {c: [i["model"] for i in items if i["arena"] == c][:3] for c in CFG["lmarena_configs"]}
    return items, snap, _rank_diff(prev, snap, "rank"), {"top3": top}


def c_gh_repos(prev):
    items, snap = [], {}
    for full in CFG["repos"]:
        try:
            r = gh(f"/repos/{full}")
        except Exception as e:
            items.append({"id": full, "error": str(e)[:120]}); continue
        rel = None
        try:
            rl = gh(f"/repos/{full}/releases?per_page=1")
            if rl: rel = {"tag": rl[0].get("tag_name"), "published": rl[0].get("published_at"), "url": rl[0].get("html_url")}
        except Exception:
            pass
        items.append({"id": r["full_name"], "stars": r.get("stargazers_count"), "forks": r.get("forks_count"),
                      "open_issues": r.get("open_issues_count"), "pushed_at": r.get("pushed_at"), "archived": r.get("archived"),
                      "latest_release": rel, "url": r.get("html_url")})
        snap[full] = {"stars": r.get("stargazers_count"), "tag": rel and rel["tag"]}
    ch = []
    for k, v in snap.items():
        p = prev.get(k)
        if not p: continue
        if p.get("tag") != v.get("tag") and v.get("tag"): ch.append({"kind": "release", "key": k, "from": p.get("tag"), "to": v["tag"]})
        if isinstance(p.get("stars"), int) and isinstance(v.get("stars"), int):
            d = v["stars"] - p["stars"]
            if d: ch.append({"kind": "stars", "key": k, "delta": d, "stars": v["stars"]})
    ch.sort(key=lambda c: (c["kind"] != "release", -abs(c.get("delta", 0))))
    ok = [i for i in items if "error" not in i]
    return ok, snap, ch, {"errors": [i for i in items if "error" in i][:10]}


def _hf_list(kind, extra):
    url = f"https://huggingface.co/api/{kind}?" + urllib.parse.urlencode(extra)
    return get(url)


def c_hf_trending(prev):
    items, snap = [], {}
    for kind in ("models", "datasets", "spaces"):
        for x in _hf_list(kind, {"sort": "trendingScore", "direction": -1, "limit": 30}):
            key = f"{kind}|{x['id']}"
            items.append({"id": key, "type": kind, "name": x["id"], "likes": x.get("likes"), "downloads": x.get("downloads"),
                          "trending": x.get("trendingScore"), "pipeline": x.get("pipeline_tag"), "created": x.get("createdAt"),
                          "url": f"https://huggingface.co/{'' if kind == 'models' else kind + '/'}{x['id']}"})
            snap[key] = len(snap) + 1
    ch = [c for c in _rank_diff(prev, snap, "pos") if c["kind"] == "new"]
    return items, snap, ch, {}


def c_hf_agent_models(prev):
    items, snap = [], {}
    for tag in ("agent", "agents", "tool-use", "function-calling"):
        try:
            rows = _hf_list("models", {"search": tag, "sort": "createdAt", "direction": -1, "limit": 40})
        except Exception:
            rows = []
        for x in rows:
            if x["id"] in snap: continue
            items.append({"id": x["id"], "query": tag, "created": x.get("createdAt"), "likes": x.get("likes"),
                          "downloads": x.get("downloads"), "pipeline": x.get("pipeline_tag"), "url": f"https://huggingface.co/{x['id']}"})
            snap[x["id"]] = x.get("createdAt")
    return items, snap, [c for c in _rank_diff(prev, snap, "created") if c["kind"] == "new"], {}


def c_hf_daily_papers(prev):
    d = get("https://huggingface.co/api/daily_papers?limit=100")
    items, snap = [], {}
    for x in d:
        p = x.get("paper", {})
        pid = p.get("id")
        if not pid: continue
        items.append({"id": pid, "title": (p.get("title") or "")[:240], "upvotes": p.get("upvotes"),
                      "published": p.get("publishedAt"), "url": f"https://arxiv.org/abs/{pid}"})
        snap[pid] = p.get("upvotes")
    return items, snap, [c for c in _rank_diff(prev, snap, "upvotes") if c["kind"] == "new"], {}


AI_RE = None


def _ai(t):
    global AI_RE
    if AI_RE is None:
        AI_RE = re.compile("|".join(re.escape(x) for x in CFG["hn_terms"]), re.I)
    return bool(AI_RE.search(" " + (t or "") + " "))


def c_hn(prev):
    since = int((NOW - timedelta(hours=24)).timestamp())
    items, snap = [], {}
    for page in range(3):
        q = urllib.parse.urlencode({"tags": "story", "numericFilters": f"created_at_i>{since},points>15", "hitsPerPage": 100, "page": page})
        d = get("https://hn.algolia.com/api/v1/search_by_date?" + q)
        for h in d.get("hits", []):
            if not _ai(h.get("title")): continue
            items.append({"id": h["objectID"], "title": h.get("title"), "url": h.get("url"), "points": h.get("points"),
                          "comments": h.get("num_comments"), "created": h.get("created_at"),
                          "hn": f"https://news.ycombinator.com/item?id={h['objectID']}"})
            snap[h["objectID"]] = h.get("points")
        if page + 1 >= d.get("nbPages", 0): break
    items.sort(key=lambda x: -(x["points"] or 0))
    ch = [{**c, "title": next((i["title"] for i in items if i["id"] == c["key"]), None)} for c in _rank_diff(prev, snap, "points") if c["kind"] == "new"]
    ch.sort(key=lambda c: -(c.get("points") or 0))
    return items, snap, ch, {}


def c_lobsters(prev):
    items, snap = [], {}
    for path in ("t/ai.json", "t/ml.json", "hottest.json"):
        for s in get("https://lobste.rs/" + path):
            if s["short_id"] in snap: continue
            if path == "hottest.json" and not (_ai(s.get("title")) or {"ai", "ml"} & set(s.get("tags", []))): continue
            items.append({"id": s["short_id"], "title": s.get("title"), "url": s.get("url"), "score": s.get("score"),
                          "comments": s.get("comment_count"), "tags": s.get("tags"), "created": s.get("created_at"),
                          "lobsters": s.get("short_id_url")})
            snap[s["short_id"]] = s.get("score")
    return items, snap, [c for c in _rank_diff(prev, snap, "score") if c["kind"] == "new"], {}


def c_pypi(prev):
    items, snap = [], {}
    for n in CFG["pypi"]:
        try:
            d = get(f"https://pypi.org/pypi/{n}/json")
        except Exception as e:
            continue
        info = d["info"]; v = info["version"]
        up = (d.get("urls") or [{}])[0].get("upload_time_iso_8601")
        items.append({"id": n, "version": v, "uploaded": up, "url": f"https://pypi.org/project/{n}/{v}/"})
        snap[n] = v
    return items, snap, [c for c in _rank_diff(prev, snap, "version") if c["kind"] != "dropped"], {"watched": len(CFG["pypi"])}


def c_npm(prev):
    items, snap = [], {}
    for n in CFG["npm"]:
        try:
            d = get(f"https://registry.npmjs.org/{urllib.parse.quote(n, safe='@')}/latest")
        except Exception:
            continue
        items.append({"id": n, "version": d.get("version"), "url": f"https://www.npmjs.com/package/{n}"})
        snap[n] = d.get("version")
    return items, snap, [c for c in _rank_diff(prev, snap, "version") if c["kind"] != "dropped"], {"watched": len(CFG["npm"])}


def c_epoch(prev):
    b = get("https://epoch.ai/data/notable_ai_models.csv", raw=True, timeout=60)
    rows = list(csv.DictReader(io.StringIO(b.decode("utf-8", "replace"))))
    items, snap = [], {}
    for r in rows:
        k = f"{r.get('Model')}|{r.get('Organization')}"
        it = {"id": k, "model": r.get("Model"), "org": r.get("Organization"), "date": r.get("Publication date"),
              "domain": r.get("Domain"), "params": r.get("Parameters"), "train_flop": r.get("Training compute (FLOP)"),
              "link": (r.get("Link") or "")[:200]}
        items.append(it); snap[k] = r.get("Training compute (FLOP)") or ""
    items.sort(key=lambda x: x["date"] or "", reverse=True)
    ch = [c for c in _rank_diff(prev, snap, "train_flop") if c["kind"] in ("new", "moved")]
    return items, snap, ch, {"latest": [(i["model"], i["date"]) for i in items[:5]]}


def c_s2(prev, data_dir=None):
    ids = list(dict.fromkeys(CFG["s2_seed_arxiv"]))
    # plus top HF daily papers seen this week (public)
    if data_dir:
        p = data_dir / "state" / "hf_daily_papers.json"
        if p.is_file():
            snapd = json.loads(p.read_text()).get("snapshot", {})
            ids += [k for k, _ in sorted(snapd.items(), key=lambda kv: -(kv[1] or 0))[:40]]
    ids = list(dict.fromkeys(ids))[:100]
    body = json.dumps({"ids": [f"ARXIV:{i}" for i in ids]}).encode()
    last = None
    for i in range(5):
        try:
            req = urllib.request.Request("https://api.semanticscholar.org/graph/v1/paper/batch?fields=title,citationCount,influentialCitationCount,year,externalIds",
                                         data=body, headers={"User-Agent": UA, "Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read()); break
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"; time.sleep(10 * (i + 1) ** 2)
    else:
        raise RuntimeError(f"semantic scholar: {last}")
    items, snap = [], {}
    for aid, x in zip(ids, d):
        if not x: continue
        items.append({"id": aid, "title": (x.get("title") or "")[:200], "citations": x.get("citationCount"),
                      "influential": x.get("influentialCitationCount"), "year": x.get("year"), "url": f"https://arxiv.org/abs/{aid}"})
        snap[aid] = x.get("citationCount")
    ch = []
    for k, v in snap.items():
        if k in prev and isinstance(prev[k], int) and isinstance(v, int) and v != prev[k]:
            ch.append({"kind": "citations", "key": k, "delta": v - prev[k], "to": v})
    ch.sort(key=lambda c: -c["delta"])
    return items, snap, ch, {"queried": len(ids)}


def c_openreview(prev):
    items, snap = [], {}
    for term in CFG["openreview_terms"]:
        q = urllib.parse.urlencode({"term": term, "type": "terms", "content": "all", "source": "forum", "limit": 100})
        d = get("https://api2.openreview.net/notes/search?" + q)
        for n in d.get("notes", []):
            c = n.get("content", {})
            t = (c.get("title") or {}).get("value") if isinstance(c.get("title"), dict) else c.get("title")
            if not t or n["id"] in snap or n.get("forum") != n["id"]: continue
            venue = (c.get("venue") or {}).get("value") if isinstance(c.get("venue"), dict) else c.get("venue")
            items.append({"id": n["id"], "title": t[:240], "venue": venue, "cdate": n.get("cdate"), "term": term,
                          "url": f"https://openreview.net/forum?id={n['id']}"})
            snap[n["id"]] = n.get("cdate")
    items.sort(key=lambda x: -(x["cdate"] or 0))
    return items, snap, [c for c in _rank_diff(prev, snap, "cdate") if c["kind"] == "new"], {}


SOURCES = {
    "6h": {"hn": c_hn, "lobsters": c_lobsters},
    "daily": {"swebench": c_swebench, "aider_polyglot": c_aider, "openrouter": c_openrouter, "lmarena": c_lmarena,
              "gh_repos": c_gh_repos, "hf_trending": c_hf_trending, "hf_agent_models": c_hf_agent_models,
              "hf_daily_papers": c_hf_daily_papers, "pypi": c_pypi, "npm": c_npm},
    "weekly": {"s2_citations": c_s2, "epoch_models": c_epoch, "openreview": c_openreview},
}
import extra  # AGE-12 build 3: frontier release tracker, more arenas, CISA KEV detail (collect/extra.py)
SOURCES["6h"]["lab_blogs"] = extra.c_lab_blogs
SOURCES["daily"].update({"hf_lab_models": extra.c_hf_lab_models, "lmarena_extra": extra.c_lmarena_extra, "cisa_kev": extra.c_cisa_kev})
import rsi  # RSI-coding leg: arXiv terms, curated repos, benchmark leaderboards (collect/rsi.py)
SOURCES["daily"].update({"rsi_arxiv": rsi.c_rsi_arxiv, "rsi_repos": rsi.c_rsi_repos, "rsi_benchmarks": rsi.c_rsi_benchmarks})
SKIPPED = {"hf_open_llm_leaderboard": "Open LLM Leaderboard is archived (static since 2025); 4,576 frozen rows, no new data",
           "bfcl": "gorilla.cs.berkeley.edu/data/live.csv 404; no stable public JSON found",
           "metr_time_horizon_raw": "METR eval-analysis-public raw all_runs.jsonl path 404; repo watched via gh_repos instead"}


def jdump(p, o, indent=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(o, ensure_ascii=False, indent=indent, default=str) + "\n")


def run(cadence, data):
    regress = []
    for name, fn in SOURCES[cadence].items():
        sp = data / "state" / f"{name}.json"
        st = json.loads(sp.read_text()) if sp.is_file() else {}
        prev = st.get("snapshot", {})
        t0 = time.time()
        try:
            res = fn(prev, data) if name == "s2_citations" else fn(prev)
            items, snap, changes, extra = res
            n = len(items); status = "ok" if n else "empty"; err = None
        except Exception as e:
            traceback.print_exc()
            items, snap, changes, extra = [], prev, [], {}
            n = NF; status = "error"; err = f"{type(e).__name__}: {str(e)[:200]}"
        if status == "ok":
            day = data / name / f"{TODAY}.jsonl"
            day.parent.mkdir(parents=True, exist_ok=True)
            if cadence == "6h" and day.is_file():  # append unseen ids only
                seen = {json.loads(l)["id"] for l in day.read_text().splitlines() if l.strip()}
                add = [i for i in items if i["id"] not in seen]
                with day.open("a") as f:
                    for i in add: f.write(json.dumps({**i, "_at": utc()}, ensure_ascii=False, default=str) + "\n")
            else:
                day.write_text("".join(json.dumps({**i, "_at": utc()}, ensure_ascii=False, default=str) + "\n" for i in items))
            first_run = not prev
            jdump(sp, {"snapshot": snap, "last_ok_n": n, "last_ok_utc": utc()})
        else:
            first_run = False
            jdump(sp, {**st, "last_attempt_utc": utc(), "last_status": status})
        last_ok_n = st.get("last_ok_n")
        regressed = isinstance(last_ok_n, int) and last_ok_n > 0 and status != "ok"
        if regressed: regress.append(name)
        jdump(data / "status" / f"{name}.json", {
            "source": name, "cadence": cadence, "status": status, "n": n, "prev_n": last_ok_n if last_ok_n is not None else NF,
            "error": err, "first_run": first_run, "n_changes": len(changes) if status == "ok" else NF,
            "changes": changes[:15] if not first_run else [], "extra": extra, "regressed": regressed,
            "secs": round(time.time() - t0, 1), "at_utc": utc(), "run": os.environ.get("RUN_URL")}, indent=1)
        print(f"{name}: status={status} n={n} prev={last_ok_n} changes={len(changes)} {err or ''}")
    build_digest(data)
    return regress


def build_digest(data, budget=58000):
    sts = [json.loads(p.read_text()) for p in sorted((data / "status").glob("*.json"))]
    def make(k):
        src = {}
        for s in sts:
            src[s["source"]] = {"status": s["status"], "n": s["n"], "prev_n": s["prev_n"], "cadence": s["cadence"],
                                "at_utc": s["at_utc"], "n_changes": s["n_changes"], "first_run": s["first_run"],
                                "regressed": s["regressed"], "error": s["error"], "top_changes": s["changes"][:k],
                                "extra": s.get("extra") if k > 2 else None}
        ok = sum(1 for s in sts if s["status"] == "ok")
        return {"schema": "a7-feeds-digest-v1", "generated_at": utc(), "repo": "ThatLife4U/a7-feeds",
                "sources_ok": f"{ok}/{len(sts)}", "skipped": SKIPPED, "sources": src,
                "note": "n=NOT_FOUND means the fetch failed (not zero). first_run=true means no diff baseline yet."}
    for k in (10, 6, 4, 2, 1, 0):
        dg = make(k); s = json.dumps(dg, ensure_ascii=False, default=str)
        if len(s.encode()) < budget: break
    (data / "digest").mkdir(parents=True, exist_ok=True)
    (data / "digest" / "latest.json").write_text(s + "\n")
    md = [f"# a7-feeds digest {dg['generated_at']}", "", f"Sources ok: {dg['sources_ok']}", "",
          "| source | cadence | status | n | prev_n | changes | at (UTC) |", "|---|---|---|---|---|---|---|"]
    for k_, v in dg["sources"].items():
        md.append(f"| {k_} | {v['cadence']} | {v['status']} | {v['n']} | {v['prev_n']} | {v['n_changes']} | {v['at_utc']} |")
    md += ["", "## Top changes"]
    for k_, v in dg["sources"].items():
        if v["top_changes"]:
            md.append(f"### {k_}")
            md += [f"- {json.dumps(c, ensure_ascii=False, default=str)[:220]}" for c in v["top_changes"][:5]]
    md += ["", "## Skipped"] + [f"- {k_}: {v}" for k_, v in SKIPPED.items()]
    (data / "digest" / "latest.md").write_text("\n".join(md) + "\n")
    print(f"digest: {len(s.encode())} bytes, sources_ok={dg['sources_ok']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--cadence", required="--digest-only" not in sys.argv, choices=list(SOURCES)); ap.add_argument("--data", required=True)
    ap.add_argument("--only"); ap.add_argument("--digest-only", action="store_true")
    if "--digest-only" in sys.argv:
        a = ap.parse_known_args()[0]; build_digest(Path(a.data)); sys.exit(0)
    a = ap.parse_args()
    if a.only: SOURCES[a.cadence] = {k: v for k, v in SOURCES[a.cadence].items() if k in a.only.split(",")}
    reg = run(a.cadence, Path(a.data))
    if reg:
        print(f"SELFTEST FAIL: regressed (prev n>0, now empty/error): {reg}"); sys.exit(2)
    print("SELFTEST OK")
