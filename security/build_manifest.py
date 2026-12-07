#!/usr/bin/env python3
"""Build a CycloneDX SBOM (purls) from security/watch.json package names, pinned to the latest registry version at run time.

Public registries only (PyPI JSON, npm registry, Go proxy). No keys. Writes out/scan/manifest.json (name->version, provenance)
and out/scan/sbom.cdx.json for osv-scanner (`scan source --sbom`). Names that fail to resolve are listed, never guessed.
usage: build_manifest.py [--watch security/watch.json] [--out out/scan]
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

UA = "ThatLife4U-a7-runner/1.0 (security manifest)"
HERE = Path(__file__).resolve().parent


def get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def resolve(eco: str, name: str):
    try:
        if eco == "pip":
            v = get_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json")["info"]["version"]
            return eco, name, v, f"pkg:pypi/{name.lower().replace('_', '-')}@{v}", None
        if eco == "npm":
            v = get_json(f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}/latest")["version"]
            purl_name = name.replace("@", "%40", 1) if name.startswith("@") else name
            return eco, name, v, f"pkg:npm/{purl_name}@{v}", None
        if eco == "go":
            v = get_json(f"https://proxy.golang.org/{name.lower()}/@latest")["Version"]
            return eco, name, v, f"pkg:golang/{name}@{v}", None
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError, OSError) as e:
        return eco, name, None, None, f"{type(e).__name__}: {e}"
    return eco, name, None, None, f"unknown ecosystem {eco}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", default=str(HERE / "watch.json"))
    ap.add_argument("--out", default="out/scan")
    a = ap.parse_args()
    watch = json.loads(Path(a.watch).read_text(encoding="utf-8"))
    jobs = [(eco, n) for eco, blk in watch["packages"].items() for n in blk["names"]]
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda j: resolve(*j), jobs))
    ok = [r for r in res if r[2]]
    bad = [{"ecosystem": r[0], "name": r[1], "error": r[4]} for r in res if not r[2]]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    comps = [{"type": "library", "name": r[1], "version": r[2], "purl": r[3], "bom-ref": r[3]} for r in ok]
    (out / "sbom.cdx.json").write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1, "components": comps}, indent=1) + "\n")
    manifest = {"schema": "a7-scan-manifest-v1", "built_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": "security/watch.json (package names) + latest registry versions at run time",
                "n_requested": len(jobs), "n_resolved": len(ok), "unresolved": bad,
                "packages": {f"{r[0]}:{r[1]}": r[2] for r in ok}}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    print(f"resolved {len(ok)}/{len(jobs)}; unresolved {len(bad)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
