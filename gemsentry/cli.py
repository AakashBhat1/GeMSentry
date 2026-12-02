"""Command-line entry point for the daily portal run and deadline filtering.

Usage:  python -m gemsentry.cli --keywords drone "power supply" --pages 3

GeM is manual-import only (see ``gemsentry.sources.gem.policy``): a run
refreshes stored tenders and queries the non-GeM portals. The old GeM-only
flags are still accepted so existing scheduled tasks keep working, and are
ignored.
"""
import argparse
import datetime
import sys

from gemsentry.config_store import load_keywords
from gemsentry.constants import logger
from gemsentry.dateparse import parse_gem_date
from gemsentry.pipeline import ingest_external_tenders, scrape
from gemsentry.search import expand_keywords
from gemsentry.sources.gem.policy import GEM_MANUAL_IMPORT_NOTICE
from gemsentry.sources import SourceRegistry
from gemsentry.storage import load_existing_metadata

SORT_CHOICES = [
    "Bid-End-Date-Latest",
    "Bid-End-Date-Oldest",
    "Bid-Start-Date-Latest",
    "Bid-Start-Date-Oldest",
]


def build_parser():
    parser = argparse.ArgumentParser(description="GeMSentry daily portal run")
    parser.add_argument("--keywords", nargs="+", help="Keywords list to search")
    parser.add_argument("--pages", type=int, default=None,
                        help="Optional page limit per portal query (default 10)")
    parser.add_argument("--sort", default="Bid-Start-Date-Latest", choices=SORT_CHOICES,
                        help="Ignored: GeM search order (GeM is manual-import only)")
    parser.add_argument("--min-days-left", type=int, default=None,
                        help="Filter tenders ending after at least N days from today")
    parser.add_argument("--max-days-left", type=int, default=None,
                        help="Filter tenders ending within at most M days from today")
    parser.add_argument("--target-per-keyword", type=int, default=None,
                        help="Ignored: GeM search goal (GeM is manual-import only)")
    parser.add_argument("--filter-only", action="store_true",
                        help="Only filter existing database tenders without running the portals")
    parser.add_argument("--include-external", action="store_true",
                        help="Ignored: the non-GeM portals always run now")
    return parser


def filter_by_deadline(tenders, min_days, max_days):
    """Return [(tender, days_left)] for tenders closing inside the day window."""
    now = datetime.datetime.now()
    out = []
    for t in tenders:
        end_dt = parse_gem_date(t.get("end_date"))
        if not end_dt:
            continue
        days_left = (end_dt - now).days
        if min_days <= days_left <= max_days:
            out.append((t, days_left))
    return out


def report_deadlines(matches, min_days, max_days):
    logger.info("=" * 55)
    logger.info(" Tenders Closing in [%s to %s] Days (%d Found)", min_days, max_days, len(matches))
    logger.info("=" * 55)
    for tender, days_left in matches:
        title = (tender.get("title") or "")[:60]
        logger.info("- [%s] %s...", tender.get("bid_no"), title)
        logger.info("  Department: %s", tender.get("department"))
        logger.info("  End Date:   %s (%s days left)", tender.get("end_date"), days_left)
        logger.info("  Status:     %s", tender.get("status", "Pending Review"))


def main(argv=None):
    args = build_parser().parse_args(argv)
    warnings = []

    if args.filter_only:
        all_tenders = list(load_existing_metadata().values())
        logger.info("--- Filtering Existing Tenders (%d Total) ---", len(all_tenders))
    else:
        logger.warning("%s", GEM_MANUAL_IMPORT_NOTICE)
        scrape()
        try:
            registry = SourceRegistry()
            ext_kws = list(expand_keywords(args.keywords or load_keywords()))
            extra = registry.fetch_from_all_active(ext_kws, max_pages=args.pages or 10)
            if extra:
                ingest_external_tenders(extra, fetch_pdfs=True)
        except Exception as exc:
            warnings.append(f"External portal search did not complete: {exc}")
        all_tenders = list(load_existing_metadata().values())

    for warning in warnings:
        logger.error("%s", warning)

    if args.min_days_left is None and args.max_days_left is None:
        return 2 if warnings else 0

    min_days = args.min_days_left if args.min_days_left is not None else 0
    max_days = args.max_days_left if args.max_days_left is not None else 9999
    report_deadlines(filter_by_deadline(all_tenders, min_days, max_days), min_days, max_days)
    return 2 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
