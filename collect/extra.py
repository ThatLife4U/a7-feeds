#!/usr/bin/env python3
"""a7-feeds extra collectors (AGE-12 build 3): frontier release tracker + more arenas + CISA KEV detail. Stdlib only, public keyless URLs.
Each collector returns (items, snapshot, changes, extra) like collect.py. NOT_FOUND (error) is never written as 0:
a source only errors if EVERY sub-fetch failed; partial failures are listed in extra.errors.
"""
from __future__ import annotations
import json, re, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

UA = "a7-feeds/1.0 (+https://github.com/ThatLife4U/a7-feeds; public research collector)"
LAB_FEEDS = {
    "openai": "https://openai.com/news/rss.xml",
    "deepmind": "https://deepmind.google/blog/rss.xml",
    "huggingface": "https://huggingface.co/blog/feed.xml",
    "nvidia": "https://blogs.nvidia.com/feed/",
    "mistral": "https://mistral.ai/rss.xml",
}
HF_LABS = ["meta-llama", "Qwen", "deepseek-ai", "mistralai", "google", "nvidia", "openai", "microsoft", "moonshotai", "zai-org",
           "MiniMaxAI", "allenai", "ibm-granite", "xai-org", "tencent", "HuggingFaceTB"]
ARENAS = ["agent_capability", "agent_tool_efficiency", "agent_task_outcome", "document", "text_factuality", "text_to_image", "image_edit", "text_to_video"]
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
KEV_WINDOW_DAYS = 45


def get(url, raw=False, timeout=30, tries=3):
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                b = r.read()
                return b if raw else json.loads(b.decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code} {url[:100]}"
            if e.code in (429, 500, 502, 503, 504): time.sleep(5 * (i + 1)); continue
            raise RuntimeError(last)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"; time.sleep(3 * (i + 1))
    raise RuntimeError(last or "unknown")


def _new_only(prev, snap, label):
    return [{"kind": "new", "key": k, label: v} for k, v in snap.items() if k not in prev]


def _tag(e):
    return e.tag.rsplit("}", 1)[-1]


def parse_feed(xml_bytes):
    """RSS 2.0 or Atom -> [{title, link, published}] (published ISO UTC or None)."""
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter():
        t = _tag(it)
        if t not in ("item", "entry"): continue
        d = {_tag(c): c for c in it}
        title = (d["title"].text or "").strip() if "title" in d else ""
        link = ""
        if "link" in d:
            link = (d["link"].text or "").strip() or d["link"].attrib.get("href", "")
        pub = None
        for k in ("pubDate", "published", "updated", "date"):
            if k in d and d[k].text:
                try:
                    dt = parsedate_to_datetime(d[k].text) if k == "pubDate" else datetime.fromisoformat(d[k].text.strip().replace("Z", "+00:00"))
                    pub = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"); break
                except Exception:
                    pass
        if link and title: out.append({"title": title[:200], "link": link[:300], "published": pub})
    return out


def c_lab_blogs(prev):
    items, snap, errors = [], {}, []
    for lab, url in LAB_FEEDS.items():
        try:
            ents = parse_feed(get(url, raw=True))
        except Exception as e:
            errors.append(f"{lab}: {str(e)[:100]}"); continue
        ents.sort(key=lambda x: x["published"] or "", reverse=True)
        for e in ents[:15]:
            items.append({"id": e["link"], "lab": lab, "title": e["title"], "published": e["published"]})
            snap[e["link"]] = e["title"]
    if not items: raise RuntimeError("all lab feeds failed: " + "; ".join(errors)[:300])
    ch = [{**c, "lab": next((i["lab"] for i in items if i["id"] == c["key"]), None)} for c in _new_only(prev, snap, "title")]
    ch.sort(key=lambda c: next((i["published"] or "" for i in items if i["id"] == c["key"]), ""), reverse=True)
    latest = sorted(items, key=lambda x: x["published"] or "", reverse=True)[:6]
    return items, snap, ch, {"latest": [(i["lab"], i["title"][:90], i["published"]) for i in latest], "errors": errors}


def c_hf_lab_models(prev):
    items, snap, errors = [], {}, []
    for lab in HF_LABS:
        try:
            rows = get("https://huggingface.co/api/models?" + urllib.parse.urlencode({"author": lab, "sort": "createdAt", "direction": -1, "limit": 8}))
        except Exception as e:
            errors.append(f"{lab}: {str(e)[:80]}"); continue
        for x in rows:
            items.append({"id": x["id"], "lab": lab, "created": x.get("createdAt"), "pipeline": x.get("pipeline_tag"), "likes": x.get("likes"), "downloads": x.get("downloads")})
            snap[x["id"]] = x.get("createdAt")
    if not items: raise RuntimeError("all HF lab queries failed: " + "; ".join(errors)[:300])
    ch = [{**c, "lab": c["key"].split("/")[0]} for c in _new_only(prev, snap, "created")]
    ch.sort(key=lambda c: c.get("created") or "", reverse=True)
    latest = sorted(items, key=lambda x: x["created"] or "", reverse=True)[:6]
    return items, snap, ch, {"latest": [(i["id"], i["created"]) for i in latest], "errors": errors}


def c_lmarena_extra(prev):
    items, snap, errors = [], {}, []
    for cfg in ARENAS:
        try:
            q = urllib.parse.urlencode({"dataset": "lmarena-ai/leaderboard-dataset", "config": cfg, "split": "latest", "offset": 0, "length": 100})
            rows = [r["row"] for r in get("https://datasets-server.huggingface.co/rows?" + q).get("rows", [])]
        except Exception as e:
            errors.append(f"{cfg}: {str(e)[:80]}"); continue
        cats = [r.get("category") for r in rows if "category" in r]
        if cats:
            pick = "overall" if "overall" in cats else (cats[0])
            rows = [r for r in rows if r.get("category") == pick]
        def score(r):
            v = r.get("rating", r.get("index_score"))
            return v if isinstance(v, (int, float)) else None
        rows = [r for r in rows if r.get("model_name") and score(r) is not None]
        rows.sort(key=lambda r: -score(r))
        for i, r in enumerate(rows, 1):
            rank = r.get("rank") if isinstance(r.get("rank"), int) else i
            key = f"{cfg}|{r['model_name']}"
            items.append({"id": key, "arena": cfg, "model": r["model_name"], "org": r.get("organization"), "rank": rank, "score": round(score(r), 1), "license": r.get("license")})
            snap[key] = rank
    if not items: raise RuntimeError("all arena configs failed: " + "; ".join(errors)[:300])
    ch = []
    for k, v in snap.items():
        if k not in prev: ch.append({"kind": "new", "key": k, "rank": v})
        elif prev[k] != v: ch.append({"kind": "moved", "key": k, "from": prev[k], "to": v})
    ch.sort(key=lambda c: (c["kind"] != "new" and abs((c.get("from") or 0) - (c.get("to") or 0)) < 3, c.get("rank") or c.get("to") or 999))
    top = {a: [i["model"] for i in items if i["arena"] == a][:3] for a in ARENAS if any(i["arena"] == a for i in items)}
    return items, snap, ch, {"top3": top, "errors": errors}


def c_cisa_kev(prev):
    d = get(KEV_URL, timeout=60)
    vulns = d.get("vulnerabilities") or []
    if not vulns: raise RuntimeError("KEV catalog has no vulnerabilities")
    snap = {v["cveID"]: v.get("dateAdded") for v in vulns if v.get("cveID")}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEV_WINDOW_DAYS)).strftime("%Y-%m-%d")
    recent = [v for v in vulns if (v.get("dateAdded") or "") >= cutoff]
    recent.sort(key=lambda v: v.get("dateAdded") or "", reverse=True)
    items = [{"id": v["cveID"], "vendor": v.get("vendorProject"), "product": v.get("product"), "name": (v.get("vulnerabilityName") or "")[:140],
              "added": v.get("dateAdded"), "due": v.get("dueDate"), "ransomware": v.get("knownRansomwareCampaignUse")} for v in recent]
    byid = {v["cveID"]: v for v in vulns if v.get("cveID")}
    ch = [{"kind": "kev_added", "key": k, "vendor": byid[k].get("vendorProject"), "product": byid[k].get("product"), "added": snap[k]} for k in snap if k not in prev]
    ch.sort(key=lambda c: c.get("added") or "", reverse=True)
    return items, snap, ch, {"catalog_total": len(vulns), "catalog_version": d.get("catalogVersion"), "date_released": d.get("dateReleased"), "window_days": KEV_WINDOW_DAYS,
                             "latest": [(i["id"], i["vendor"], i["added"]) for i in items[:5]]}
