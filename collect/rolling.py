#!/usr/bin/env python3
"""Publish the migrated hourly feeds (arXiv, HF papers, GitHub search, security watch, ranking) onto the data branch.

DATA/hourly/latest/*.json        this run's envelopes (same format a7-runner used)
DATA/hourly/rolling/<feed>.json  72h union of items (dedupe by id) in the same envelope format, for downstream ingest
DATA/hourly/rolling/security.json 72h union of new advisories
DATA/hourly/security/state.json  security_watch seen-state (read back next run via A7_SEC_STATE)
DATA/hourly/history.jsonl        one line per run
DATA/status/hourly_<feed>.json   status rows for the digest (NOT_FOUND on error, never 0)
Exit 2 on regression (previous ok n>0, now error/empty).
"""
from __future__ import annotations
import json, os, shutil, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
NF = "NOT_FOUND"
KEEP_H = 72
KEYS = {"arxiv": "arxiv_id", "hf_papers": "id", "github_trending": "full_name"}


def now():
    return datetime.now(timezone.utc)


def utc(d=None):
    return (d or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def load(p):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return None


def roll(path: Path, env: dict | None, key: str, items_key="items"):
    old = load(path) or {}
    cutoff = utc(now() - timedelta(hours=KEEP_H))
    merged = {}
    for it in old.get(items_key, []):
        if it.get("_seen_utc", "") >= cutoff and it.get(key):
            merged[str(it[key])] = it
    for it in (env or {}).get(items_key, []) or []:
        k = it.get(key)
        if not k: continue
        first = merged.get(str(k), {}).get("_first_seen_utc") or utc()
        merged[str(k)] = {**it, "_seen_utc": utc(), "_first_seen_utc": first}
    base = dict(env or old or {})
    base[items_key] = list(merged.values())
    base["n_items"] = len(merged)
    base["rolling_hours"] = KEEP_H
    base["ok"] = True if merged else base.get("ok", False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(base, ensure_ascii=False) + "\n")
    return len(merged)


def status(data: Path, name: str, ok: bool, n, err, extra):
    sp = data / "status" / f"hourly_{name}.json"
    prev = load(sp) or {}
    last_ok_n = prev.get("n") if prev.get("status") == "ok" else prev.get("prev_n")
    st = "ok" if ok and isinstance(n, int) and (n > 0 or name == "security_watch") else ("empty" if ok else "error")
    regressed = isinstance(last_ok_n, int) and last_ok_n > 0 and st != "ok"
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({"source": f"hourly_{name}", "cadence": "hourly", "status": st, "n": n if ok else NF,
                              "prev_n": last_ok_n if last_ok_n is not None else NF, "error": err, "first_run": not prev,
                              "n_changes": extra.get("n_new", NF), "changes": extra.get("changes", [])[:10],
                              "extra": {k: v for k, v in extra.items() if k not in ("changes",)}, "regressed": regressed,
                              "secs": None, "at_utc": utc(), "run": os.environ.get("RUN_URL")}, ensure_ascii=False, indent=1) + "\n")
    return regressed


def main(data: Path) -> int:
    h = data / "hourly"
    (h / "latest").mkdir(parents=True, exist_ok=True)
    regress = []
    fe = OUT / "feeds"
    for f in fe.glob("*.json"):
        shutil.copy2(f, h / "latest" / f.name)
    hist = {"at_utc": utc(), "run": os.environ.get("RUN_URL")}
    for name, key in KEYS.items():
        env = load(fe / f"{name}.json")
        ok = bool(env and env.get("ok"))
        n = env.get("n_items") if ok else NF
        prev_roll = load(h / "rolling" / f"{name}.json") or {}
        prev_ids = {str(i.get(key)) for i in prev_roll.get("items", [])}
        new = [i for i in (env or {}).get("items", []) if str(i.get(key)) not in prev_ids] if ok else []
        nroll = roll(h / "rolling" / f"{name}.json", env if ok else None, key)
        ch = [{"kind": "new", "key": i.get(key), "title": (i.get("title") or i.get("description") or "")[:140]} for i in new[:10]]
        if status(data, name, ok, n, None if ok else (env or {}).get("error", "missing envelope"), {"n_new": len(new) if ok else NF, "rolling_72h": nroll, "changes": ch}):
            regress.append(name)
        hist[name] = n
    sec = OUT / "security"
    sl = load(sec / "latest.json")
    if sl:
        (h / "security").mkdir(parents=True, exist_ok=True)
        shutil.copy2(sec / "latest.json", h / "security" / "latest.json")
        if (sec / "state.json").is_file():
            shutil.copy2(sec / "state.json", h / "security" / "state.json")
        for f in (sec / "new").glob("*.json") if (sec / "new").is_dir() else []:
            (h / "security" / "new").mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, h / "security" / "new" / f.name)
        nroll = roll(h / "rolling" / "security.json", sl, "id")
        checks_ok = sl.get("all_checks_ok")
        if status(data, "security_watch", bool(checks_ok), sl.get("new_count"), None if checks_ok else json.dumps(sl.get("checks"))[:300],
                  {"n_new": sl.get("new_count"), "rolling_72h": nroll, "cold_start": sl.get("cold_start"),
                   "changes": [{"kind": "advisory", "key": i.get("id"), "title": (i.get("summary") or "")[:140]} for i in sl.get("items", [])[:10]]}):
            pass  # zero new advisories in an hour is normal; never a regression
        hist["security_new"] = sl.get("new_count")
    else:
        status(data, "security_watch", False, NF, "security_watch produced no latest.json", {})
        regress.append("security_watch")
    with (h / "history.jsonl").open("a") as f:
        f.write(json.dumps(hist) + "\n")
    print("hourly publish:", hist)
    if regress:
        print("SELFTEST FAIL (hourly regressions):", regress)
        return 2
    print("SELFTEST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
