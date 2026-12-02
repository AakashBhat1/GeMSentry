"""Replay or push an Office Dell tender-ai-review report JSON to GeMSentry's shortlist sync endpoint.

Usage:
    python scripts/sync_dell_report.py path/to/report.json --url http://127.0.0.1:5000 --token <ADMIN_TOKEN>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse

import requests


def _validate_target_url(raw_url: str) -> str:
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid GeMSentry URL: {raw_url!r}")
    return raw_url.rstrip("/")


def push_dell_report(report_path: str, base_url: str, token: str, timeout: int = 30) -> dict:
    clean_base = _validate_target_url(base_url)
    with open(report_path, encoding="utf-8") as fh:
        payload = json.load(fh)

    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        raw_items = payload["items"]
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ValueError("Expected report JSON with an 'items' list.")

    sync_items = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        review = entry.get("review") if isinstance(entry.get("review"), dict) else entry
        tender = entry.get("tender") if isinstance(entry.get("tender"), dict) else {}
        bid_no = str(review.get("bid_no") or tender.get("bid_no") or "").strip()
        decision = str(review.get("decision") or "").strip().upper()
        if not bid_no or not decision:
            continue
        sync_items.append({"bid_no": bid_no, "review": review, "tender": tender})

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    resp = requests.post(
        f"{clean_base}/api/crm/ai-shortlist-sync",
        json={"source": "dell_report_cli", "items": sync_items},
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def main() -> int:
    parser = argparse.ArgumentParser(description="Push a Dell tender-ai-review JSON report into GeMSentry.")
    parser.add_argument("report_json", help="Path to Dell report JSON file")
    parser.add_argument(
        "--url",
        default=os.environ.get("GEMSENTRY_URL", "http://127.0.0.1:5000"),
        help="GeMSentry base URL (default: GEMSENTRY_URL or http://127.0.0.1:5000)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GEMSENTRY_API_TOKEN", ""),
        help="GeMSentry admin Bearer token (default: GEMSENTRY_API_TOKEN)",
    )
    args = parser.parse_args()
    result = push_dell_report(args.report_json, args.url, args.token)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
