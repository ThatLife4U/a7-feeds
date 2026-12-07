#!/usr/bin/env python3
"""Hourly security watch (stdlib, no model). GitHub Advisory DB + OSV + CISA KEV vs security/watch.json.

Writes out/security/{latest.json,state.json,new/<stamp>.json} and merges a `security` block into out/feeds/summary.json.
State persists on the results branch at results/security/state.json (read through the contents API).
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "feeds"))
import urllib.request
import urllib.error
from common import UA, http_get, fmt_utc

OUT = ROOT / "out" / "security"
SUMMARY = ROOT / "out" / "feeds" / "summary.json"
NF = "NOT_FOUND"
TOKEN = os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GITHUB_REPOSITORY", "ThatLife4U/a7-feeds")
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"


def gh_get(url: str):
    h = {"User-Agent": UA, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return int(r.status), json.loads(r.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        return NF, None, f"HTTP {e.code} {e.reason}"
    except Exception as e:
        return NF, None, f"{type(e).__name__}: {e}"


def post_json(url: str, body: dict):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return int(r.status), json.loads(r.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        return NF, None, f"HTTP {e.code} {e.reason}"
    except Exception as e:
        return NF, None, f"{type(e).__name__}: {e}"


def load_state() -> dict:
    # a7-feeds: state lives on the public data branch, checked out locally (A7_SEC_STATE path).
    local = os.environ.get("A7_SEC_STATE")
    if local:
        lp = Path(local)
        if not lp.is_file():
            return {"cold": True, "load_error": "no prior state (first run in a7-feeds)", "seen": [], "seen_kev": []}
        try:
            s = json.loads(lp.read_text(encoding="utf-8"))
            s["cold"] = False
            return s
        except Exception as e:
            return {"cold": True, "load_error": f"parse {e}", "seen": [], "seen_kev": []}
    st, body, err = gh_get(f"https://api.github.com/repos/{REPO}/contents/results/security/state.json?ref=results")
    if err or not body:
        return {"cold": True, "load_error": err, "seen": [], "seen_kev": []}
    try:
        s = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
        s["cold"] = False
        return s
    except Exception as e:
        return {"cold": True, "load_error": f"parse {e}", "seen": [], "seen_kev": []}


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def kw_hit(text: str, kws) -> list[str]:
    t = text.lower()
    return [k for k in kws if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", t)]


def main() -> int:
    cfg = json.loads((HERE / "watch.json").read_text(encoding="utf-8"))
    state = load_state()
    cold = state["cold"]
    seen = set(state.get("seen", []))
    seen_kev = set(state.get("seen_kev", []))
    now = datetime.now(timezone.utc)
    cd = cfg["cold_start_days"]
    checks: dict = {}
    new_items: list[dict] = []
    new_ids: set[str] = set()
    watch_names = {}  # (eco, lower name) -> eco key
    for eco, spec in cfg["packages"].items():
        for n in spec["names"]:
            watch_names[(eco, n.lower())] = n

    def consider(item_id: str, ts: str | None, days: int, rec: dict):
        """Record as new if unseen and (warm state or recent on cold start)."""
        if item_id in seen or item_id in new_ids:
            return
        t = parse_ts(ts) if ts else None
        recent = t is not None and (now - t) <= timedelta(days=days)
        if not cold or recent:
            new_ids.add(item_id)
            new_items.append(rec)
        seen.add(item_id)

    # 1) GitHub advisories for watched packages
    for eco, spec in cfg["packages"].items():
        names = ",".join(spec["names"])
        url = f"https://api.github.com/advisories?ecosystem={eco}&affects={urllib.request.quote(names, safe=',@/')}&per_page=100&sort=updated&direction=desc"
        st, data, err = gh_get(url)
        checks[f"ghsa_{eco}"] = {"status": st, "n": len(data) if data is not None else NF, "error": err}
        for a in data or []:
            pk = [v.get("package", {}) for v in a.get("vulnerabilities") or []]
            matched = sorted({p.get("name") for p in pk if (eco, (p.get("name") or "").lower()) in watch_names})
            if not matched:
                continue
            consider(a["ghsa_id"], a.get("published_at"), cd["ghsa"], {
                "source": "ghsa", "kind": "watch", "id": a["ghsa_id"], "cve": a.get("cve_id"), "severity": a.get("severity"),
                "packages": matched, "summary": (a.get("summary") or "")[:200], "published_at": a.get("published_at"), "url": a.get("html_url")})
    # 1b) recent reviewed advisories, keyword match (agent/MCP ecosystem outside the watch list)
    st, data, err = gh_get("https://api.github.com/advisories?type=reviewed&per_page=100&sort=published&direction=desc")
    checks["ghsa_recent_keyword"] = {"status": st, "n": len(data) if data is not None else NF, "error": err}
    for a in data or []:
        names = [v.get("package", {}).get("name", "") for v in a.get("vulnerabilities") or []]
        hits = kw_hit(" ".join([a.get("summary") or "", " ".join(names)]), cfg["keywords"])
        if hits:
            consider(a["ghsa_id"], a.get("published_at"), cd["ghsa"], {
                "source": "ghsa", "kind": "keyword", "id": a["ghsa_id"], "cve": a.get("cve_id"), "severity": a.get("severity"),
                "keywords": hits, "packages": names[:5], "summary": (a.get("summary") or "")[:200],
                "published_at": a.get("published_at"), "url": a.get("html_url")})

    # 2) OSV querybatch
    queries, qmeta = [], []
    for eco, spec in cfg["packages"].items():
        for n in spec["names"]:
            queries.append({"package": {"name": n, "ecosystem": spec["osv"]}})
            qmeta.append((eco, n))
    st, data, err = post_json("https://api.osv.dev/v1/querybatch", {"queries": queries})
    checks["osv"] = {"status": st, "n_queries": len(queries), "error": err}
    osv_vulns = 0
    if data:
        for (eco, n), res in zip(qmeta, data.get("results", [])):
            for v in res.get("vulns") or []:
                osv_vulns += 1
                consider(v["id"], v.get("modified"), cd["osv"], {
                    "source": "osv", "kind": "watch", "id": v["id"], "packages": [n], "modified": v.get("modified"),
                    "url": f"https://osv.dev/vulnerability/{v['id']}"})
            if res.get("next_page_token"):
                checks["osv"].setdefault("truncated_packages", []).append(n)
    checks["osv"]["n_vulns_total_for_watch"] = osv_vulns
    # enrich up to 10 new OSV items (summary/aliases)
    for it in [i for i in new_items if i["source"] == "osv"][:10]:
        s2, d2, e2 = http_get(f"https://api.osv.dev/v1/vulns/{it['id']}")
        if d2:
            try:
                j = json.loads(d2.decode("utf-8"))
                it["summary"] = (j.get("summary") or "")[:200]
                it["aliases"] = j.get("aliases", [])[:5]
            except Exception:
                pass

    # 3) CISA KEV
    st, body, err = http_get(KEV_URL, timeout=30)
    kev_new_total = 0
    kev_total = NF
    if body:
        try:
            kj = json.loads(body.decode("utf-8"))
            vulns = kj.get("vulnerabilities", [])
            kev_total = len(vulns)
            for v in vulns:
                cid = v["cveID"]
                if cid in seen_kev:
                    continue
                t = parse_ts(v.get("dateAdded", "") + "T00:00:00+00:00")
                recent = t is not None and (now - t) <= timedelta(days=cd["kev"])
                is_new = (not cold) or recent
                seen_kev.add(cid)
                if not is_new:
                    continue
                kev_new_total += 1
                text = " ".join([v.get("vendorProject", ""), v.get("product", ""), v.get("vulnerabilityName", ""), v.get("shortDescription", "")])
                hits = kw_hit(text, cfg["keywords"])
                if hits:
                    new_items.append({"source": "kev", "kind": "kev", "id": cid, "keywords": hits,
                                      "vendor": v.get("vendorProject"), "product": v.get("product"),
                                      "date_added": v.get("dateAdded"), "summary": v.get("shortDescription", "")[:200],
                                      "url": f"https://nvd.nist.gov/vuln/detail/{cid}"})
        except Exception as e:
            err = f"parse {type(e).__name__}: {e}"
    checks["kev"] = {"status": st, "n_total": kev_total, "new_since_last_run_all_vendors": kev_new_total, "error": err}

    # outputs
    stamp = now.strftime("%Y%m%dT%H%MZ")
    OUT.mkdir(parents=True, exist_ok=True)
    res = {
        "kind": "security-watch", "as_of_utc": fmt_utc(), "cold_start": cold, "state_load_error": state.get("load_error"),
        "new_count": len(new_items), "items": new_items, "checks": checks, "model_calls": 0,
        "all_checks_ok": all(c.get("error") is None and c.get("status") != NF for c in checks.values()),
    }
    (OUT / "latest.json").write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    if new_items:
        (OUT / "new").mkdir(exist_ok=True)
        (OUT / "new" / f"{stamp}.json").write_text(json.dumps({"as_of_utc": res["as_of_utc"], "items": new_items}, indent=2) + "\n", encoding="utf-8")
    # keep state only if every source answered, so a failed source does not hide items next run
    if res["all_checks_ok"] or cold:
        state_out = {"as_of_utc": res["as_of_utc"], "seen": sorted(seen)[-8000:], "seen_kev": sorted(seen_kev)[-4000:]}
    else:
        state_out = {"as_of_utc": state.get("as_of_utc"), "seen": state.get("seen", []), "seen_kev": state.get("seen_kev", [])}
    (OUT / "state.json").write_text(json.dumps(state_out) + "\n", encoding="utf-8")

    block = {"new_count": len(new_items), "items": new_items[: cfg["max_items_in_summary"]],
             "cold_start": cold, "all_checks_ok": res["all_checks_ok"],
             "checks": {k: {"status": v.get("status"), "error": v.get("error")} for k, v in checks.items()}}
    if SUMMARY.is_file():
        s = json.loads(SUMMARY.read_text(encoding="utf-8"))
        s["security"] = block
        SUMMARY.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    print(f"security: new_count={len(new_items)} cold={cold} checks_ok={res['all_checks_ok']}")
    for k, v in checks.items():
        print(" ", k, v.get("status"), v.get("error") or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
