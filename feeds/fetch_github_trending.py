#!/usr/bin/env python3
"""Trending-style public GitHub repo search (unauthenticated Search API).

No token is used. Unauthenticated search is rate-limited; a 403/429 is recorded
as NOT_FOUND (never 0) rather than retried with a secret.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from common import NOT_FOUND, envelope, http_get, write_json

BASE = "https://api.github.com/search/repositories"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default="out/feeds/github_trending.json")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--per-page", type=int, default=25)
    args = p.parse_args(argv)
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).date().isoformat()
    # Approximate "trending this week": new repos with traction. Topic filters often
    # return 0 hits on unauthenticated search; keep the query simple and reliable.
    q = f"created:>={since} stars:>10"
    url = BASE + "?" + urlencode({"q": q, "sort": "stars", "order": "desc", "per_page": str(args.per_page)})
    status, body, err = http_get(url, accept="application/vnd.github+json")
    if err or body is None:
        rec = envelope("github_trending", url, NOT_FOUND, [], err or "empty body", extra={"query": q, "since": since})
    else:
        try:
            raw = json.loads(body.decode("utf-8"))
            items = []
            for r in raw.get("items") or []:
                items.append({
                    "full_name": r.get("full_name"),
                    "html_url": r.get("html_url"),
                    "description": (r.get("description") or "")[:240],
                    "language": r.get("language"),
                    "stargazers_count": r.get("stargazers_count"),
                    "forks_count": r.get("forks_count"),
                    "created_at": r.get("created_at"),
                    "pushed_at": r.get("pushed_at"),
                    "topics": (r.get("topics") or [])[:12],
                })
            rec = envelope(
                "github_trending", url, status, items, None,
                extra={"query": q, "since": since, "incomplete_results": raw.get("incomplete_results")},
            )
        except Exception as e:
            rec = envelope("github_trending", url, NOT_FOUND, [], f"parse error: {type(e).__name__}: {e}", extra={"query": q})
    write_json(Path(args.out), rec)
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
