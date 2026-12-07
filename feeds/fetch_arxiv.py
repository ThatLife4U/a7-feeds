#!/usr/bin/env python3
"""Fetch recent cs.AI / cs.LG / cs.CL / cs.MA / cs.CR papers from the public arXiv Atom API."""
from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlencode

from common import NOT_FOUND, envelope, http_get, write_json

ATOM = "{http://www.w3.org/2005/Atom}"
# Global-scan relevant CS categories. Public API, no key.
QUERY = " OR ".join(
    f"cat:{c}" for c in ("cs.AI", "cs.LG", "cs.CL", "cs.MA", "cs.CR", "cs.SE", "cs.DC", "stat.ML")
)
BASE = "https://export.arxiv.org/api/query"


def text(el, tag: str) -> str:
    child = el.find(f"{ATOM}{tag}")
    return (child.text or "").strip() if child is not None else ""


def parse(atom: bytes, limit: int) -> list[dict]:
    root = ET.fromstring(atom)
    items = []
    for entry in root.findall(f"{ATOM}entry"):
        aid = text(entry, "id")
        # id is a URL like http://arxiv.org/abs/2612.06319v1
        arxiv_id = aid.rsplit("/abs/", 1)[-1] if "/abs/" in aid else aid
        cats = [c.attrib.get("term", "") for c in entry.findall(f"{ATOM}category")]
        authors = []
        for a in entry.findall(f"{ATOM}author"):
            name = a.find(f"{ATOM}name")
            if name is not None and name.text:
                authors.append(name.text.strip())
        summary = text(entry, "summary").replace("\n", " ")
        items.append({
            "arxiv_id": arxiv_id,
            "title": " ".join(text(entry, "title").split()),
            "published": text(entry, "published"),
            "updated": text(entry, "updated"),
            "authors": authors[:8],
            "categories": cats,
            "summary_head": summary[:280],
            "link": aid,
        })
        if len(items) >= limit:
            break
    return items


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default="out/feeds/arxiv.json")
    p.add_argument("--max", type=int, default=40)
    args = p.parse_args(argv)
    url = BASE + "?" + urlencode({
        "search_query": QUERY,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": str(args.max),
    })
    status, body, err = http_get(url, accept="application/atom+xml")
    items = []
    if err or body is None:
        rec = envelope("arxiv", url, NOT_FOUND, [], err or "empty body")
    else:
        try:
            items = parse(body, args.max)
            rec = envelope("arxiv", url, status, items, None, extra={"query": QUERY})
        except Exception as e:
            rec = envelope("arxiv", url, NOT_FOUND, [], f"parse error: {type(e).__name__}: {e}")
    write_json(Path(args.out), rec)
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
