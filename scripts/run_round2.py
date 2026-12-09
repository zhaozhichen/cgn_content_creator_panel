#!/usr/bin/env python3
"""End-to-end orchestrator for Round 2 multi-source guest research and host deliverables."""

from __future__ import annotations

import argparse
import logging

from v2.analyze_and_verify import run_analysis
from v2.collect_podcasts import run_podcasts
from v2.collect_sources import run_collection
from v2.generate_deliverables import run_generation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guests", help="Comma-separated guest names to process")
    parser.add_argument("--skip-collect", action="store_true", help="Skip web search & primary crawl")
    parser.add_argument("--skip-podcasts", action="store_true", help="Skip Xiaoyuzhou scraping & transcription")
    parser.add_argument("--skip-transcribe", action="store_true", help="Scrape podcast metadata but skip audio transcription")
    parser.add_argument("--only-generate", action="store_true", help="Only run final deliverable generation")
    parser.add_argument("--force", action="store_true", help="Re-run even when cached artifacts exist")
    args = parser.parse_args()

    guests_filter = {g.strip() for g in args.guests.split(",") if g.strip()} if args.guests else None

    if not args.only_generate:
        if not args.skip_collect:
            run_collection(guests_filter=guests_filter, force=args.force)
        if not args.skip_podcasts:
            run_podcasts(
                guests_filter=guests_filter,
                skip_transcribe=args.skip_transcribe,
                force=args.force,
            )
        run_analysis(guests_filter=guests_filter, force=args.force)

    run_generation(guests_filter=guests_filter)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
