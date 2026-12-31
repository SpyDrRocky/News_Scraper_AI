"""CLI entrypoint for scraping live news, Wayback history, and rendering reports."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from news_bot.config import (
    DEFAULT_DB_PATH,
    DEFAULT_REPORT_PATH,
    DEFAULT_SOURCES_PATH,
    OutletConfig,
    load_outlets,
)
from news_bot.db import NewsDatabase
from news_bot.formatter import write_formatted_document
from news_bot.scraper import NewsScraper
from news_bot.wayback import WaybackScraper
from news_bot.wikidata import fetch_outlet_metadata


def _parse_csv_arg(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [part.strip() for part in value.split(",") if part.strip()]
    return items or None


def _filter_by_country(outlets: list[OutletConfig], countries: list[str] | None) -> list[OutletConfig]:
    if not countries:
        return outlets
    wanted = {c.strip().lower() for c in countries}
    return [o for o in outlets if o.country.strip().lower() in wanted]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="news-bot",
        description="Multi-source news scraper using Scrapling, Trafilatura, and Wayback Machine.",
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_PATH,
        help="Path to sources.json outlet registry.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite database file.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Live scrape
    scrape_cmd = subparsers.add_parser("scrape", help="Scrape live articles from configured outlets.")
    scrape_cmd.add_argument(
        "--outlets",
        type=str,
        default=None,
        help="Comma-separated outlet IDs (e.g. bbc,thehindu). Defaults to all.",
    )
    scrape_cmd.add_argument(
        "--country",
        type=str,
        default=None,
        help="Comma-separated country filter (e.g. India or 'United States,United Kingdom').",
    )
    scrape_cmd.add_argument(
        "--keyword",
        type=str,
        default=None,
        help="Comma-separated keyword filter (e.g. cuba,mining).",
    )
    scrape_cmd.add_argument(
        "--perlatestlimit",
        type=int,
        default=5,
        help="Max new articles to save per outlet (default: 5).",
    )
    scrape_cmd.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="Delay in seconds between requests per outlet (default: 0.5).",
    )
    scrape_cmd.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP request timeout in seconds (default: 15.0).",
    )
    scrape_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Automatically update formatted document at this path (default: {DEFAULT_REPORT_PATH}).",
    )
    scrape_cmd.add_argument(
        "--render-limit",
        type=int,
        default=100,
        help="Max recent articles included in the updated formatted document (default: 100).",
    )

    # Wayback historical scrape
    wb_cmd = subparsers.add_parser("wayback", help="Scrape historical articles via Wayback Machine CDX.")
    wb_cmd.add_argument(
        "--outlets",
        type=str,
        default=None,
        help="Comma-separated outlet IDs. Defaults to all.",
    )
    wb_cmd.add_argument(
        "--country",
        type=str,
        default=None,
        help="Comma-separated country filter.",
    )
    wb_cmd.add_argument(
        "--keyword",
        type=str,
        required=True,
        help="Comma-separated keyword(s) to match in archived URLs and article text.",
    )
    wb_cmd.add_argument(
        "--from-date",
        type=str,
        default="20220101",
        help="Start timestamp YYYYMMDD (default: 20220101).",
    )
    wb_cmd.add_argument(
        "--to-date",
        type=str,
        default="20251231",
        help="End timestamp YYYYMMDD (default: 20251231).",
    )
    wb_cmd.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Max historical articles to save per outlet (default: 5).",
    )
    wb_cmd.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Delay in seconds between Archive.org requests (default: 2.0).",
    )
    wb_cmd.add_argument(
        "--render-out",
        type=Path,
        default=None,
        help="Optional formatted document path to update after Wayback scrape.",
    )

    # Render formatted document
    render_cmd = subparsers.add_parser(
        "render",
        help="Render stored articles into the formatted document template.",
    )
    render_cmd.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Output formatted document path (default: {DEFAULT_REPORT_PATH}).",
    )
    render_cmd.add_argument("--limit", type=int, default=100, help="Max articles to include.")
    render_cmd.add_argument("--outlet", type=str, default=None, help="Filter by outlet ID.")
    render_cmd.add_argument("--country", type=str, default=None, help="Filter by country.")
    render_cmd.add_argument(
        "--source-type",
        type=str,
        choices=["live", "wayback"],
        default=None,
        help="Filter by live or wayback articles.",
    )

    # Inspect latest stored articles
    inspect_latest_cmd = subparsers.add_parser(
        "inspectlatest",
        help="Inspect latest stored articles and sentence citations.",
    )
    inspect_latest_cmd.add_argument("--limit", type=int, default=10, help="Number of latest articles to display.")
    inspect_latest_cmd.add_argument("--outlet", type=str, default=None, help="Filter by outlet ID.")
    inspect_latest_cmd.add_argument("--country", type=str, default=None, help="Filter by country.")
    inspect_latest_cmd.add_argument(
        "--source-type",
        type=str,
        choices=["live", "wayback"],
        default=None,
        help="Filter by live or wayback articles.",
    )

    # Inspect all stored articles
    inspect_all_cmd = subparsers.add_parser(
        "inspectall",
        help="Inspect all stored articles and sentence citations.",
    )
    inspect_all_cmd.add_argument("--outlet", type=str, default=None, help="Filter by outlet ID.")
    inspect_all_cmd.add_argument("--country", type=str, default=None, help="Filter by country.")
    inspect_all_cmd.add_argument(
        "--source-type",
        type=str,
        choices=["live", "wayback"],
        default=None,
        help="Filter by live or wayback articles.",
    )

    # Export JSON for downstream AI pipeline
    export_cmd = subparsers.add_parser("export", help="Export stored articles and sentences to JSON.")
    export_cmd.add_argument("--out", type=Path, required=True, help="Output JSON file path.")
    export_cmd.add_argument("--limit", type=int, default=100, help="Max articles to export.")

    # Wikidata outlet metadata lookup
    wiki_cmd = subparsers.add_parser("wikidata", help="Look up outlet country/owners on Wikidata.")
    wiki_cmd.add_argument("name", type=str, help="Exact outlet name (e.g. 'BBC News').")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    if args.command == "wikidata":
        rows = fetch_outlet_metadata(args.name)
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    db = NewsDatabase(args.db)

    if args.command == "scrape":
        outlets = _filter_by_country(
            load_outlets(args.sources, _parse_csv_arg(args.outlets)),
            _parse_csv_arg(args.country),
        )
        scraper = NewsScraper(
            db=db,
            delay_seconds=args.delay,
            timeout_seconds=args.timeout,
        )
        stats = scraper.scrape_outlets(
            outlets=outlets,
            keywords=_parse_csv_arg(args.keyword),
            limit_per_outlet=args.perlatestlimit,
        )
        print(json.dumps(stats, indent=2))
        if args.render_out is not None:
            articles = db.list_articles(limit=args.render_limit)
            out_path = write_formatted_document(articles, args.render_out)
            print(f"Updated formatted report ({len(articles)} articles): {out_path}")
        return 0

    if args.command == "wayback":
        outlets = _filter_by_country(
            load_outlets(args.sources, _parse_csv_arg(args.outlets)),
            _parse_csv_arg(args.country),
        )
        keywords = _parse_csv_arg(args.keyword) or []
        wb_scraper = WaybackScraper(db=db, delay_seconds=args.delay)
        stats = wb_scraper.scrape_history(
            outlets=outlets,
            keywords=keywords,
            start_timestamp=args.from_date,
            end_timestamp=args.to_date,
            limit_per_outlet=args.limit,
        )
        print(json.dumps(stats, indent=2))
        if args.render_out is not None:
            articles = db.list_articles(limit=100)
            out_path = write_formatted_document(articles, args.render_out)
            print(f"Updated formatted report ({len(articles)} articles): {out_path}")
        return 0

    if args.command == "render":
        articles = db.list_articles(
            limit=args.limit,
            outlet_id=args.outlet,
            source_type=args.source_type,
            country=args.country,
        )
        out_path = write_formatted_document(articles, args.out)
        print(f"Rendered {len(articles)} articles to {out_path}")
        return 0

    if args.command in ("inspectlatest", "inspectall"):
        limit = args.limit if args.command == "inspectlatest" else None
        articles = db.list_articles(
            limit=limit,
            outlet_id=args.outlet,
            source_type=args.source_type,
            country=args.country,
        )
        for art in articles:
            print(
                f"[{art['id']}] ({art['source_type']}) {art['outlet_name']} "
                f"[{art['country']} | {art['leaning']}]"
            )
            print(f"  Title: {art['title']}")
            print(f"  URL:   {art['url']}")
            print(f"  Date:  {art['published_at']} | Media links: {len(art['media_urls'])}")
            sentences = art["sentences"] if args.command == "inspectall" else art["sentences"][:3]
            for sent in sentences:
                print(f"    [{sent['citation_id']}] {sent['text']}")
            print()
        print(f"Total shown: {len(articles)}")
        return 0

    if args.command == "export":
        articles = db.list_articles(limit=args.limit)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(articles, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Exported {len(articles)} articles to {args.out}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
