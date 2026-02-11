#!/usr/bin/env python3
"""
Scrape US legal sections from Cornell LII into structured JSON.

Usage:
    python scraper.py 6707A
    python scraper.py "Code Sec. 6707A" "Reg. § 1.1031(a)-1"
    python scraper.py --no-cache -o output.json 6707A 409A 1031
"""

import argparse
import json
import sys
from pathlib import Path

from legal_parser import scrape, LIIClient


def main():
    parser = argparse.ArgumentParser(
        description="Scrape US legal sections from Cornell LII into structured JSON.",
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

    client = LIIClient()
    use_cache = not args.no_cache

    if len(args.citations) == 1:
        try:
            data = scrape(args.citations[0], use_cache=use_cache, client=client)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        data = []
        for cit in args.citations:
            try:
                data.append(scrape(cit, use_cache=use_cache, client=client))
            except Exception as e:
                data.append({"error": str(e), "citation": cit})
                print(f"Error scraping {cit}: {e}", file=sys.stderr)

    output = json.dumps(data, indent=2, ensure_ascii=False)

    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Written to {args.output}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
