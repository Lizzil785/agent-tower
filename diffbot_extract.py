#!/usr/bin/env python3
"""Diffbot Extract module for agent-tower.

Pure standard library. The token is read only from the DIFFBOT_TOKEN
environment variable and is never written to disk or printed.

Usage:
    set DIFFBOT_TOKEN in your environment first (never paste it into chat)
    python diffbot_extract.py https://example.com/some-article
    python diffbot_extract.py --out articles.jsonl URL1 URL2
    python diffbot_extract.py --demo          # offline, no token, no network

Each extracted article is normalized to one JSON object per line, shaped so
any tower seat can consume it: source_url, title, author, date, text, tags,
images, fetched_at, extractor.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_URL = "https://api.diffbot.com/v3/article"


def normalize(payload: dict, source_url: str) -> dict:
    """Turn a Diffbot Article API response into a tower-friendly record."""
    objects = payload.get("objects") or []
    if not objects:
        err = payload.get("error") or "empty objects in Diffbot response"
        raise ValueError(f"Diffbot returned no article for {source_url}: {err}")
    obj = objects[0]
    tags = []
    for t in obj.get("tags") or []:
        label = t.get("label") if isinstance(t, dict) else str(t)
        if label:
            tags.append(label)
    images = []
    for img in obj.get("images") or []:
        url = img.get("url") if isinstance(img, dict) else str(img)
        if url:
            images.append(url)
    return {
        "source_url": obj.get("pageUrl") or source_url,
        "title": obj.get("title", ""),
        "author": obj.get("author", ""),
        "date": obj.get("date", ""),
        "site": obj.get("siteName", ""),
        "language": obj.get("humanLanguage", ""),
        "text": obj.get("text", ""),
        "tags": tags,
        "images": images,
        "fetched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "extractor": "diffbot-article-v3",
    }


def extract_article(url: str, token: str, timeout_ms: int = 30000) -> dict:
    query = urllib.parse.urlencode({"token": token, "url": url, "timeout": timeout_ms})
    req = urllib.request.Request(f"{API_URL}?{query}", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_ms / 1000 + 10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Never echo the request URL: it contains the token.
        raise RuntimeError(f"Diffbot HTTP {e.code} for {url}") from None
    return normalize(payload, url)


DEMO_PAYLOAD = {
    "objects": [
        {
            "pageUrl": "https://example.com/demo",
            "title": "Demo article",
            "author": "A. Author",
            "date": "2026-12-30",
            "siteName": "Example",
            "humanLanguage": "en",
            "text": "Clean body text, chrome stripped.",
            "tags": [{"label": "agents"}, {"label": "web data"}],
            "images": [{"url": "https://example.com/demo.png"}],
        }
    ]
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Extract articles via Diffbot into JSONL.")
    p.add_argument("urls", nargs="*", help="article URLs to extract")
    p.add_argument("--out", default="", help="append JSONL to this file instead of stdout")
    p.add_argument("--demo", action="store_true", help="offline demo with a fixture payload")
    args = p.parse_args(argv)

    if args.demo:
        records = [normalize(DEMO_PAYLOAD, "https://example.com/demo")]
    else:
        token = os.environ.get("DIFFBOT_TOKEN", "").strip()
        if not token:
            print("DIFFBOT_TOKEN is not set. Set it in your environment; "
                  "do not paste the token into chat or code.", file=sys.stderr)
            return 2
        if not args.urls:
            print("Give at least one article URL, or run with --demo.", file=sys.stderr)
            return 2
        records = []
        for url in args.urls:
            records.append(extract_article(url, token))

    lines = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
    if args.out:
        with Path(args.out).open("a", encoding="utf-8") as f:
            f.write(lines)
        print(f"wrote {len(records)} record(s) to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
