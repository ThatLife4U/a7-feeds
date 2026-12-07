#!/usr/bin/env python3
"""Fetch Hugging Face daily papers from the public API (no token)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from common import NOT_FOUND, envelope, http_get, write_json

# Public, unauthenticated. If this path changes, the envelope records NOT_FOUND (never 0).
URL = "https://huggingface.co/api/daily_papers"


def normalize(raw) -> list[dict]:
    rows = raw if isinstance(raw, list) else (raw.get("papers") or raw.get("items") or [])
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        paper = row.get("paper") if isinstance(row.get("paper"), dict) else row
        pid = paper.get("id") or paper.get("paperId") or row.get("id")
        title = paper.get("title") or row.get("title") or ""
        items.append({
            "id": pid,
            "title": title,
            "published_at": row.get("publishedAt") or paper.get("publishedAt") or row.get("date"),
            "upvotes": paper.get("upvotes") if paper.get("upvotes") is not None else row.get("upvotes"),
            "submitted_by": (row.get("submittedBy") or {}).get("name") if isinstance(row.get("submittedBy"), dict) else row.get("submittedBy"),
            "url": f"https://huggingface.co/papers/{pid}" if pid else None,
        })
    return items


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default="out/feeds/hf_papers.json")
    args = p.parse_args(argv)
    status, body, err = http_get(URL, accept="application/json")
    if err or body is None:
        rec = envelope("hf_papers", URL, NOT_FOUND, [], err or "empty body")
    else:
        try:
            raw = json.loads(body.decode("utf-8"))
            items = normalize(raw)
            rec = envelope("hf_papers", URL, status, items, None)
        except Exception as e:
            rec = envelope("hf_papers", URL, NOT_FOUND, [], f"parse error: {type(e).__name__}: {e}")
    write_json(Path(args.out), rec)
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
