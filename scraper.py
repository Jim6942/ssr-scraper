#!/usr/bin/env python3
"""
Scrape a single US legal section from Cornell LII into structured JSON.

Usage:
    python scraper.py 6707A
    python scraper.py "Code Sec. 6707A"
    python scraper.py "Reg. § 1.1031(a)-1"
    python scraper.py --no-cache 6707A
    python scraper.py -o output.json 6707A
"""

import argparse
import json
import sys
from pathlib import Path

from legal_parser import scrape


def main():
    parser = argparse.ArgumentParser(
        description="Scrape a US legal section from Cornell LII into structured JSON.",
    )
    parser.add_argument(
        "citation",
        help='Citation to scrape, e.g. "Code Sec. 6707A", "Reg. § 301.6707A-1", or bare "6707A"',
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

    try:
        result = scrape(args.citation, use_cache=not args.no_cache)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    output = json.dumps(result, indent=2, ensure_ascii=False)

    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Written to {args.output}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
