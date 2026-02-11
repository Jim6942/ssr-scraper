#!/usr/bin/env python3
"""
Batch-scrape multiple US legal sections from Cornell LII.

Usage:
    python batch_scraper.py 6707A 409A 1031
    python batch_scraper.py "Code Sec. 6707A" "Reg. § 1.1031(a)-1"
    python batch_scraper.py --no-cache -o batch_output.json 6707A 6011
"""

import argparse
import json
import sys
from pathlib import Path

from legal_parser import scrape, LIIClient


def scrape_batch(citations: list[str], use_cache: bool = True) -> list[dict]:
    """Scrape multiple citations sequentially (rate-limited)."""
    client = LIIClient()
    results: list[dict] = []
    for cit in citations:
        try:
            result = scrape(cit, use_cache=use_cache, client=client)
            results.append(result)
        except Exception as e:
            results.append({"error": str(e), "citation": cit})
            print(f"Error scraping {cit}: {e}", file=sys.stderr)
    return results


def main():
    parser = argparse.ArgumentParser(
        description="Batch-scrape US legal sections from Cornell LII into structured JSON.",
    )
    parser.add_argument(
        "citations",
        nargs="+",
        help='Citations to scrape, e.g. "Code Sec. 6707A" "Reg. § 301.6707A-1" or bare "6707A"',
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Skip disk cache and always fetch fresh HTML",
    )
    parser.add_argument(
        "-o", "--output",
        help="Write JSON output to file instead of stdout",
    )
    args = parser.parse_args()

    results = scrape_batch(args.citations, use_cache=not args.no_cache)
    output = json.dumps(results, indent=2, ensure_ascii=False)

    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Written to {args.output}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
