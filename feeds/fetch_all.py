#!/usr/bin/env python3
"""Run every public feed fetcher and write out/feeds/summary.json."""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import fetch_arxiv
import fetch_hf_papers
import fetch_github_trending
from common import fmt_pt, fmt_utc, write_json

OUT = ROOT / "out" / "feeds"


def run_one(name, fn) -> dict:
    try:
        rc = fn()
    except Exception as e:
        traceback.print_exc()
        rec = {
            "source": name,
            "ok": False,
            "n_items": "NOT_FOUND",
            "error": f"{type(e).__name__}: {e}",
            "http_status": "NOT_FOUND",
        }
        write_json(OUT / f"{name}.json", rec)
        return rec
    path = OUT / f"{name}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"source": name, "ok": False, "n_items": "NOT_FOUND", "error": f"missing {path}", "exit_code": rc}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    results = [
        run_one("arxiv", lambda: fetch_arxiv.main(["--out", str(OUT / "arxiv.json")])),
        run_one("hf_papers", lambda: fetch_hf_papers.main(["--out", str(OUT / "hf_papers.json")])),
        run_one("github_trending", lambda: fetch_github_trending.main(["--out", str(OUT / "github_trending.json")])),
    ]
    summary = {
        "kind": "hourly-feeds",
        "fetched_at_pt": fmt_pt(),
        "fetched_at_utc": fmt_utc(),
        "feeds": [
            {
                "source": r.get("source"),
                "ok": r.get("ok"),
                "n_items": r.get("n_items"),
                "http_status": r.get("http_status"),
                "error": r.get("error"),
            }
            for r in results
        ],
        "all_ok": all(r.get("ok") for r in results),
        "model_calls": 0,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("feeds summary:", "all_ok=", summary["all_ok"], "->", OUT / "summary.json")
    # Hourly job stays green unless a fetcher crashed; a single NOT_FOUND is recorded, not a workflow failure.
    # Individual feed failures stay in the envelope as NOT_FOUND (never 0).
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
