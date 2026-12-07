#!/usr/bin/env python3
"""Copy security-scan outputs (small files only) to DATA/security-scan/{latest,<date>}/ and write DATA/status/security_scan.json."""
import json, os, shutil, sys
from datetime import datetime, timezone
from pathlib import Path

src, data = Path(sys.argv[1]), Path(sys.argv[2])
now = datetime.now(timezone.utc)
day = now.strftime("%Y-%m-%d")
lat = data / "security-scan" / "latest"
shutil.rmtree(lat, ignore_errors=True); lat.mkdir(parents=True)
dated = data / "security-scan" / day; dated.mkdir(parents=True, exist_ok=True)
copied = 0
for f in sorted(src.glob("*.json")) if src.is_dir() else []:
    if f.stat().st_size <= 1_500_000:
        shutil.copy2(f, lat / f.name); shutil.copy2(f, dated / f.name); copied += 1
m = Path("out/scan-metrics.json")
metrics = json.loads(m.read_text()) if m.is_file() else None
summ = json.loads((src / "summary.json").read_text()) if (src / "summary.json").is_file() else None
sp = data / "status" / "security_scan.json"
prev = json.loads(sp.read_text()) if sp.is_file() else {}
ok = summ is not None
n = (metrics or {}).get("osv_vulns", (summ or {}).get("osv", {}).get("n_vulns") if summ else None) if ok else "NOT_FOUND"
sp.parent.mkdir(parents=True, exist_ok=True)
sp.write_text(json.dumps({"source": "security_scan", "cadence": "daily", "status": "ok" if ok else "error",
    "n": n if n is not None else "NOT_FOUND", "prev_n": prev.get("n", "NOT_FOUND"), "error": None if ok else "no summary.json",
    "first_run": not prev, "n_changes": "NOT_FOUND", "changes": [], "extra": {"metrics": metrics, "files": copied},
    "regressed": bool(prev.get("status") == "ok" and not ok), "secs": None,
    "at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "run": os.environ.get("RUN_URL")}, indent=1) + "\n")
print("scan publish:", copied, "files; metrics:", metrics)
