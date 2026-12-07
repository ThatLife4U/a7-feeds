#!/usr/bin/env python3
"""Fold osv-scanner JSON + mcp-scanner raw JSON files into out/scan/summary.json and out/scan-metrics.json.

Counts only what the tools report. A missing input is recorded as NOT_FOUND, never 0.
usage: scan_summarize.py --dir out/scan
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

NF = "NOT_FOUND"


def load(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def osv_block(d):
    if d is None:
        return {"status": NF}
    pk = [p for r in d.get("results", []) for p in r.get("packages", [])]
    vulns = [(p["package"], v) for p in pk for v in p.get("vulnerabilities", [])]
    sev = Counter()
    for _, v in vulns:
        s = (v.get("database_specific") or {}).get("severity")
        sev[str(s).upper() if s else "UNSPECIFIED"] += 1
    return {"status": "ok", "packages_scanned": len(pk), "packages_with_vulns": len({(p["name"], p["version"]) for p, _ in vulns}),
            "vulnerabilities": len(vulns), "by_severity": dict(sev),
            "affected": sorted({f"{p['ecosystem']}:{p['name']}@{p['version']}" for p, _ in vulns}),
            "ids_sample": sorted({v["id"] for _, v in vulns})[:15]}


def mcp_block(path: Path):
    d = load(path)
    if d is None:
        return {"status": NF, "file": path.name}
    items = d.get("scan_results", [])
    unsafe = [i for i in items if not i.get("is_safe", True)]
    return {"status": "ok", "file": path.name, "target": d.get("server_url"), "items_scanned": len(items),
            "unsafe_items": len(unsafe),
            "unsafe": [{"tool": i.get("tool_name"), "threats": sorted({t for f in (i.get("findings") or {}).values() for t in f.get("threat_names", [])}),
                        "severity": sorted({f.get("severity") for f in (i.get("findings") or {}).values()})} for i in unsafe][:20]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="out/scan")
    a = ap.parse_args()
    d = Path(a.dir)
    man = load(d / "manifest.json") or {}
    osv = osv_block(load(d / "osv.json"))
    live = [mcp_block(p) for p in sorted(d.glob("mcp-live-*.json"))]
    static = [mcp_block(p) for p in sorted(d.glob("mcp-static-*.json"))]
    summary = {"schema": "a7-scan-summary-v1", "manifest": {k: man.get(k) for k in ("built_utc", "n_requested", "n_resolved", "unresolved")},
               "osv_scanner": osv, "mcp_scanner_live": live, "mcp_scanner_static_canary": static,
               "tools": json.loads((d / "versions.json").read_text()) if (d / "versions.json").is_file() else NF,
               "keys_used": [], "model_calls": 0}
    (d / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    Path("out").mkdir(exist_ok=True)
    m = {"osv_packages": osv.get("packages_scanned", NF), "osv_vulns": osv.get("vulnerabilities", NF),
         "osv_pkgs_with_vulns": osv.get("packages_with_vulns", NF),
         "mcp_live_servers": len(live), "mcp_live_tools": sum(b.get("items_scanned", 0) for b in live if b["status"] == "ok"),
         "mcp_live_unsafe": sum(b.get("unsafe_items", 0) for b in live if b["status"] == "ok"),
         "mcp_canary_unsafe": sum(b.get("unsafe_items", 0) for b in static if b["status"] == "ok")}
    Path("out/scan-metrics.json").write_text(json.dumps(m) + "\n", encoding="utf-8")
    print(json.dumps(m))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
