"""CLI entrypoint for scraping live news, Wayback history, and rendering reports."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
import sys
from pathlib import Path

from news_bot.ask_ai import (
    DEFAULT_OLLAMA_HOST,
    DEFAULT_SYSTEM_PROMPT,
    ask_ollama,
    build_data_slice,
    build_default_output_path,
    estimate_context_window,
    save_ask_output,
)
from news_bot.config import (
    DEFAULT_DB_PATH,
    DEFAULT_HOME_SOURCES_PATH,
    DEFAULT_REPORT_PATH,
    DEFAULT_SOURCES_PATH,
    OutletConfig,
    load_outlets,
    save_home_sources,
)
from news_bot.country_discovery import discover_country_outlets
from news_bot.date_utils import parse_timestamp_utc
from news_bot.db import NewsDatabase
from news_bot.diff_utils import format_side_by_side_diff
from news_bot.formatter import write_formatted_document
from news_bot.progress import AskProgressTracker
from news_bot.revisions import RevisionChecker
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
        help="Path to sources.json global outlet registry.",
    )
    parser.add_argument(
        "--home-sources",
        type=Path,
        default=DEFAULT_HOME_SOURCES_PATH,
        help="Path to home_sources.json user home-country outlet registry.",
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
        help="Comma-separated outlet IDs (e.g. bbc,guardian). Defaults to all.",
    )
    scrape_cmd.add_argument(
        "--country",
        type=str,
        default=None,
        help="Comma-separated country filter (e.g. 'United Kingdom,Germany').",
    )
    scrape_cmd.add_argument(
        "--home-only",
        action="store_true",
        help="Scrape only the national outlets configured via `setcountry`.",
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
        default=0,
        help="Optional cap on new articles per outlet (default: 0 = all articles in window).",
    )
    scrape_cmd.add_argument(
        "--max-per-outlet",
        type=int,
        default=100,
        help="Safety ceiling per outlet when --perlatestlimit is 0 (default: 100).",
    )
    scrape_cmd.add_argument(
        "--since",
        type=str,
        default=None,
        help="Manual lower-bound date/time (e.g. '2026-12-30T21:15:00' or '2026-12-30').",
    )
    scrape_cmd.add_argument(
        "--ignore-history",
        action="store_true",
        help="Ignore saved scrape timestamps and pull from 00:00 local time today.",
    )
    scrape_cmd.add_argument(
        "--overlap-minutes",
        type=int,
        default=5,
        help="Overlap minutes before last scrape finish time to avoid missed articles (default: 5).",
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
        default=500,
        help="Max recent articles included in the updated formatted document (default: 500).",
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

    # Clear latest scraped data
    clear_latest_cmd = subparsers.add_parser(
        "clearlatestdat",
        help="Delete only the most recent scrape run and refresh the formatted report.",
    )
    clear_latest_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Formatted report path to refresh or remove (default: {DEFAULT_REPORT_PATH}).",
    )

    # Clear all scraped data and generated output files
    clear_all_cmd = subparsers.add_parser(
        "clearalldat",
        help="Delete all scraped news data, formatted reports, and exported files.",
    )
    clear_all_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Formatted report path to remove (default: {DEFAULT_REPORT_PATH}).",
    )

    # Check previously scraped live URLs for silent edits
    check_changes_cmd = subparsers.add_parser(
        "checkchanges",
        help="Re-fetch saved live articles and show side-by-side diffs for silent edits.",
    )
    check_changes_cmd.add_argument("--outlet", type=str, default=None, help="Filter by outlet ID.")
    check_changes_cmd.add_argument("--limit", type=int, default=20, help="Max saved articles to re-check.")
    check_changes_cmd.add_argument("--delay", type=float, default=1.0, help="Delay in seconds between requests.")
    check_changes_cmd.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds.")
    check_changes_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Formatted report path to refresh when edits are found (default: {DEFAULT_REPORT_PATH}).",
    )

    # Compare saved live articles against their oldest Wayback Machine snapshot
    wb_diff_cmd = subparsers.add_parser(
        "waybackdiff",
        help="Compare saved articles against their oldest Wayback snapshot (side-by-side diff).",
    )
    wb_diff_cmd.add_argument("--outlet", type=str, default=None, help="Filter by outlet ID.")
    wb_diff_cmd.add_argument("--limit", type=int, default=10, help="Max saved articles to check on Wayback.")
    wb_diff_cmd.add_argument("--delay", type=float, default=2.0, help="Delay in seconds between Archive.org calls.")
    wb_diff_cmd.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds.")
    wb_diff_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Formatted report path to refresh when edits are found (default: {DEFAULT_REPORT_PATH}).",
    )

    # Display saved side-by-side diffs from SQLite
    show_diffs_cmd = subparsers.add_parser(
        "showdiffs",
        help="Display all saved silent-edit side-by-side diffs from the database.",
    )
    show_diffs_cmd.add_argument("--article-id", type=int, default=None, help="Filter by article ID.")
    show_diffs_cmd.add_argument("--limit", type=int, default=20, help="Max diffs to display.")

    # Wikidata outlet metadata lookup
    wiki_cmd = subparsers.add_parser("wikidata", help="Look up outlet country/owners on Wikidata.")
    wiki_cmd.add_argument("name", type=str, help="Exact outlet name (e.g. 'BBC News').")

    # Ask any local Ollama model about a slice of scraped data or a text file
    ask_cmd = subparsers.add_parser(
        "ask",
        help="Send any scraped data slice or text file to your local Ollama model with a custom prompt.",
    )
    ask_cmd.add_argument(
        "--model",
        type=str,
        default=None,
        help="Ollama model name (or set OLLAMA_MODEL env var).",
    )
    ask_cmd.add_argument(
        "--host",
        type=str,
        default=DEFAULT_OLLAMA_HOST,
        help=f"Ollama base URL (default: {DEFAULT_OLLAMA_HOST}).",
    )
    ask_cmd.add_argument("--data-file", type=Path, default=None, help="Optional text/report file to feed in.")
    ask_cmd.add_argument("--article-id", type=str, default=None, help="Comma-separated article ID(s) from news.db.")
    ask_cmd.add_argument("--outlet", type=str, default=None, help="Filter DB articles by outlet ID.")
    ask_cmd.add_argument("--country", type=str, default=None, help="Filter DB articles by country.")
    ask_cmd.add_argument(
        "--source-type",
        type=str,
        choices=["live", "wayback"],
        default=None,
        help="Filter DB articles by live or wayback.",
    )
    ask_cmd.add_argument("--keyword", type=str, default=None, help="Filter DB articles by comma-separated keywords.")
    ask_cmd.add_argument("--limit", type=int, default=10, help="Max DB articles to include (0 = all, default: 10).")
    ask_cmd.add_argument(
        "--include-diffs",
        action="store_true",
        help="Include side-by-side silent-edit diffs for matching articles.",
    )
    ask_cmd.add_argument("--prompt", type=str, default=None, help="Prompt text to send with the data.")
    ask_cmd.add_argument("--prompt-file", type=Path, default=None, help="Read prompt from a file (e.g. instructions/...).")
    ask_cmd.add_argument("--system-prompt", type=str, default=DEFAULT_SYSTEM_PROMPT, help="Custom system prompt.")
    ask_cmd.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Context window size (default: auto-sized to fit the entire data slice + reply headroom).",
    )
    ask_cmd.add_argument("--no-think", action="store_true", help="Disable thinking trace for faster answers.")
    ask_cmd.add_argument("--chat", action="store_true", help="Keep interactive follow-up chat open after reply.")
    ask_cmd.add_argument(
        "--save-to",
        type=str,
        choices=["ai1", "ai2", "people"],
        default=None,
        help="Save response back into SQLite for a single --article-id and refresh formatted_news.txt.",
    )
    ask_cmd.add_argument(
        "--render-out",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help=f"Formatted report path updated when --save-to is used (default: {DEFAULT_REPORT_PATH}).",
    )
    ask_cmd.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output .txt file path (default: auto-creates ./outputs/ask_<timestamp>_<model>.txt).",
    )
    ask_cmd.add_argument(
        "--bar-only",
        action="store_true",
        help="Show only a single-line live progress bar in the terminal while saving output to ./outputs/.",
    )

    # Discover & save national outlets for a chosen home country
    set_country_cmd = subparsers.add_parser(
        "setcountry",
        help="Auto-discover national news outlets for your chosen home country and save to home_sources.json.",
    )
    set_country_cmd.add_argument(
        "country",
        nargs="?",
        default=None,
        help="Country name in English (e.g. 'India', 'Germany', 'Japan', 'Brazil').",
    )
    set_country_cmd.add_argument(
        "--limit",
        type=int,
        default=6,
        help="Number of national outlets to discover (default: 6).",
    )
    set_country_cmd.add_argument(
        "--lang",
        type=str,
        default=None,
        help="Optional HTML language code filter (e.g. en, de, ja, pt).",
    )
    set_country_cmd.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Timeout in seconds when probing outlet homepages/RSS feeds (default: 10.0).",
    )
    set_country_cmd.add_argument(
        "--clear",
        action="store_true",
        help="Remove home_sources.json and revert to global sources only.",
    )

    # Full command & --flag cheat sheet (also reachable via `/help`)
    help_cmd = subparsers.add_parser(
        "help",
        help="Show all commands, every --flag with descriptions, and quick examples (or `/help`).",
    )
    help_cmd.add_argument(
        "topic",
        nargs="?",
        default=None,
        help="Optional command name to show detailed help for (e.g. `scrape`, `ask`).",
    )

    return parser


def format_full_help(parser: argparse.ArgumentParser, topic: str | None = None) -> str:
    """Build a complete cheat sheet of every command and its --flags from `parser`."""
    subparser_actions = [
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ]
    sub_map: dict[str, argparse.ArgumentParser] = {}
    sub_helps: dict[str, str] = {}
    for act in subparser_actions:
        sub_map.update(act.choices)
        for choice_action in act._choices_actions:
            sub_helps[choice_action.dest] = choice_action.help or ""

    if topic:
        clean_topic = topic.lstrip("/")
        if clean_topic in sub_map:
            return sub_map[clean_topic].format_help()
        return f"Unknown command '{topic}'. Available: {', '.join(sub_map.keys())}\n"

    lines = [
        "NEWS-BOT COMMAND CHEAT SHEET (`python main.py /help` or `python main.py help <command>`)",
        "",
        "Global flags (place before the command):",
    ]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) or not action.option_strings:
            continue
        flags = ", ".join(action.option_strings)
        lines.append(f"  {flags:<22} {action.help or ''}")

    lines.append("")
    lines.append("Commands & Flags:")
    for name, sub in sub_map.items():
        summary = sub_helps.get(name, "")
        lines.append(f"\n  {name}  —  {summary}")
        for action in sub._actions:
            if action.dest == "help":
                continue
            if action.option_strings:
                flags = ", ".join(action.option_strings)
                if action.choices:
                    flags = f"{flags} {{{','.join(str(c) for c in action.choices)}}}"
                lines.append(f"      {flags:<34} {action.help or ''}")
            else:
                lines.append(f"      <{action.dest}>{' ' * max(1, 32 - len(action.dest))} {action.help or ''}")

    lines.extend(
        [
            "",
            "Quick Examples:",
            "  python main.py setcountry \"<Your Country>\" --limit 6   # auto-discover national outlets for your home country",
            "  python main.py scrape                                  # scrape all new news since last run (or 00:00 today)",
            "  python main.py scrape --home-only --perlatestlimit 5   # scrape only your configured home-country outlets",
            "  python main.py inspectlatest --limit 5                 # preview latest articles",
            "  python main.py inspectall                              # view all stored articles & sentences",
            "  python main.py waybackdiff --limit 10                  # compare saved articles vs oldest Wayback snapshot",
            "  python main.py checkchanges --limit 20                 # re-fetch live URLs & show side-by-side diffs",
            "  python main.py showdiffs                               # view all saved silent-edit diffs",
            "  python main.py clearlatestdat                          # delete only the latest scrape batch",
            "  python main.py clearalldat                             # wipe all scraped data & generated files",
            "  python main.py ask --model <model> --include-diffs --prompt \"Analyze framing\" --chat",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in ("/help", "--help-all", "-H"):
        raw_argv[0] = "help"

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if args.command == "help":
        print(format_full_help(parser, topic=args.topic))
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    if args.command == "wikidata":
        rows = fetch_outlet_metadata(args.name)
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    if args.command == "setcountry":
        if args.clear:
            if args.home_sources.exists():
                args.home_sources.unlink()
                print(f"Removed {args.home_sources}. Reverted to global sources only.")
            else:
                print(f"No home sources file found at {args.home_sources}.")
            return 0

        if not args.country:
            parser.error("Provide a country name (e.g. `python main.py setcountry \"Germany\"`) or --clear.")

        discovered = discover_country_outlets(
            country=args.country,
            limit=args.limit,
            lang=args.lang,
            timeout_seconds=args.timeout,
        )
        if not discovered:
            print(
                f"No reachable national news outlets found on Wikidata for {args.country!r}.",
                file=sys.stderr,
            )
            return 1

        saved_path = save_home_sources(args.country, discovered, args.home_sources)
        print(f"Saved {len(discovered)} national outlets for {args.country} -> {saved_path}")
        for outlet in discovered:
            rss_info = outlet.rss_feeds[0] if outlet.rss_feeds else "section fallback"
            print(f"  - {outlet.name} ({outlet.domain}) | rss: {rss_info}")
        return 0

    db = NewsDatabase(args.db)

    if args.command == "scrape":
        outlets = _filter_by_country(
            load_outlets(
                args.sources,
                _parse_csv_arg(args.outlets),
                home_sources_path=args.home_sources,
                home_only=args.home_only,
            ),
            _parse_csv_arg(args.country),
        )
        explicit_since = None
        if args.since:
            explicit_since, _ = parse_timestamp_utc(args.since)
            if explicit_since is None:
                parser.error(f"Could not parse --since timestamp: {args.since!r}")

        scraper = NewsScraper(
            db=db,
            delay_seconds=args.delay,
            timeout_seconds=args.timeout,
            max_per_outlet=args.max_per_outlet,
            overlap_minutes=args.overlap_minutes,
        )
        stats = scraper.scrape_outlets(
            outlets=outlets,
            keywords=_parse_csv_arg(args.keyword),
            limit_per_outlet=args.perlatestlimit,
            since=explicit_since,
            ignore_history=args.ignore_history,
        )
        print(json.dumps(stats, indent=2))
        if args.render_out is not None:
            articles = db.list_articles(limit=args.render_limit)
            out_path = write_formatted_document(articles, args.render_out)
            print(f"Updated formatted report ({len(articles)} articles): {out_path}")
        return 0

    if args.command == "wayback":
        outlets = _filter_by_country(
            load_outlets(
                args.sources,
                _parse_csv_arg(args.outlets),
                home_sources_path=args.home_sources,
            ),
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

    if args.command == "clearlatestdat":
        deleted_count, run_id = db.clear_latest_data()
        remaining = db.list_articles(limit=100)
        if args.render_out is not None:
            if remaining:
                write_formatted_document(remaining, args.render_out)
                print(
                    f"Cleared {deleted_count} articles from latest run ({run_id or 'legacy'}). "
                    f"Updated {args.render_out} ({len(remaining)} articles remaining)."
                )
            else:
                if args.render_out.exists():
                    args.render_out.unlink()
                print(
                    f"Cleared {deleted_count} articles from latest run ({run_id or 'legacy'}). "
                    "No articles remain."
                )
        else:
            print(f"Cleared {deleted_count} articles from latest run ({run_id or 'legacy'}).")
        return 0

    if args.command == "clearalldat":
        deleted_count = db.clear_all_data()
        removed_files: list[str] = []
        data_dir = args.db.parent
        if data_dir.exists():
            for pattern in ("*.txt", "*.json"):
                for file_path in data_dir.glob(pattern):
                    if file_path.is_file():
                        file_path.unlink()
                        removed_files.append(str(file_path))
        if args.render_out is not None and args.render_out.exists() and args.render_out.is_file():
            args.render_out.unlink()
            removed_files.append(str(args.render_out))

        print(
            f"Cleared all {deleted_count} articles from {args.db} "
            f"and removed {len(removed_files)} output file(s)."
        )
        return 0

    if args.command in ("checkchanges", "waybackdiff"):
        outlets_map = {
            o.id: o
            for o in load_outlets(args.sources, home_sources_path=args.home_sources)
        }
        checker = RevisionChecker(
            db=db,
            delay_seconds=args.delay,
            timeout_seconds=args.timeout,
            outlets_by_id=outlets_map,
        )
        if args.command == "checkchanges":
            stats = checker.check_local_changes(outlet_id=args.outlet, limit=args.limit)
        else:
            stats = checker.check_wayback_changes(outlet_id=args.outlet, limit=args.limit)

        revs = stats.pop("revisions", [])
        print(json.dumps(stats, indent=2))
        for rev in revs:
            print(
                f"\n[DIFF #{rev['id']}] Article #{rev['article_id']} ({rev['outlet_name']}): "
                f"{rev['new_url']}"
            )
            print(
                format_side_by_side_diff(
                    old_label=f"OLD ({rev['comparison_source']} @ {rev['old_timestamp']})",
                    new_label="NEW (current)",
                    old_title=rev["old_title"],
                    new_title=rev["new_title"],
                    sentence_changes=rev["changes"],
                    removed_links=rev["removed_links"],
                    added_links=rev["added_links"],
                )
            )
        if revs and args.render_out is not None:
            articles = db.list_articles(limit=100)
            write_formatted_document(articles, args.render_out)
            print(f"\nUpdated formatted report with diffs: {args.render_out}")
        return 0

    if args.command == "showdiffs":
        revs = db.list_revisions(article_id=args.article_id, limit=args.limit)
        for rev in revs:
            print(
                f"[DIFF #{rev['id']}] Article #{rev['article_id']} ({rev['outlet_name']}): "
                f"{rev['new_url']}"
            )
            print(
                format_side_by_side_diff(
                    old_label=f"OLD ({rev['comparison_source']} @ {rev['old_timestamp']})",
                    new_label="NEW (current)",
                    old_title=rev["old_title"],
                    new_title=rev["new_title"],
                    sentence_changes=rev["changes"],
                    removed_links=rev["removed_links"],
                    added_links=rev["added_links"],
                )
            )
            print()
        print(f"Total diffs shown: {len(revs)}")
        return 0

    if args.command == "ask":
        import os

        model_name = args.model or os.environ.get("OLLAMA_MODEL")
        if not model_name:
            parser.error("Provide --model <ollama_model_name> or set OLLAMA_MODEL.")

        article_ids: list[int] | None = None
        if args.article_id:
            article_ids = [int(x.strip()) for x in args.article_id.split(",") if x.strip()]

        data_text, matched_ids = build_data_slice(
            db=db,
            article_ids=article_ids,
            outlet_id=args.outlet,
            country=args.country,
            source_type=args.source_type,
            keywords=_parse_csv_arg(args.keyword),
            limit=None if args.limit == 0 else args.limit,
            include_diffs=args.include_diffs,
            data_file=args.data_file,
        )
        if not data_text:
            print("No matching articles or file content found for the selected filters.", file=sys.stderr)
            return 1

        prompt_parts: list[str] = []
        if args.prompt_file is not None:
            prompt_parts.append(args.prompt_file.read_text(encoding="utf-8").strip())
        if args.prompt:
            prompt_parts.append(args.prompt.strip())

        if not prompt_parts:
            if args.chat:
                prompt_parts.append(input("You> ").strip())
            else:
                parser.error("Provide --prompt, --prompt-file, or use --chat.")

        initial_user_msg = "\n\n".join(prompt_parts) + "\n\n=== PROVIDED DATA ===\n" + data_text
        messages = [
            {"role": "system", "content": args.system_prompt},
            {"role": "user", "content": initial_user_msg},
        ]

        resolved_ctx = (
            args.num_ctx
            if args.num_ctx is not None
            else estimate_context_window(args.system_prompt + "\n" + initial_user_msg)
        )
        print(
            f"[ask] model={model_name} | articles={len(matched_ids)} | "
            f"data_chars={len(data_text)} | num_ctx={resolved_ctx} | think={not args.no_think}"
        )

        def _run_with_progress(
            turn_messages: list[dict[str, str]],
            turn_ctx: int,
        ) -> tuple[str, str, dict[str, Any]]:
            est_tokens = max(1, sum(len(m.get("content", "")) for m in turn_messages) // 3)
            tracker = AskProgressTracker(est_prompt_tokens=est_tokens, bar_only=args.bar_only)
            state = {"mode": None}

            def _emit(kind: str, chunk: str) -> None:
                tracker.on_chunk(kind, chunk)
                if args.bar_only:
                    return
                if kind == "thinking" and state["mode"] != "thinking":
                    print("\n=== THINKING ===", flush=True)
                    state["mode"] = "thinking"
                elif kind == "content" and state["mode"] != "content":
                    print("\n\n=== RESPONSE ===", flush=True)
                    state["mode"] = "content"
                print(chunk, end="", flush=True)

            tracker.start_prefill()
            try:
                t_text, c_text, turn_meta = ask_ollama(
                    model=model_name,
                    messages=turn_messages,
                    host=args.host,
                    num_ctx=turn_ctx,
                    think=not args.no_think,
                    stream=True,
                    stream_fn=_emit,
                )
            finally:
                tracker.stop()

            if not args.bar_only:
                print()
            tracker.finish(
                prompt_tokens=turn_meta.get("prompt_eval_count"),
                output_tokens=turn_meta.get("eval_count"),
            )
            return t_text, c_text, turn_meta

        thinking_text, reply_text, meta = _run_with_progress(messages, resolved_ctx)

        output_file = args.out or build_default_output_path(
            model_name,
            datetime.now().astimezone().isoformat(),
        )
        save_ask_output(
            output_path=output_file,
            model=model_name,
            prompt_text="\n\n".join(prompt_parts),
            matched_ids=matched_ids,
            resolved_ctx=resolved_ctx,
            thinking_text=thinking_text,
            response_text=reply_text,
            meta=meta,
            append_followup=False,
        )
        print(f"[saved] Output written to: {output_file}")

        if args.save_to:
            if len(matched_ids) != 1:
                print(
                    f"Skipping --save-to {args.save_to}: expected exactly 1 matched article, got {len(matched_ids)}.",
                    file=sys.stderr,
                )
            else:
                target_id = matched_ids[0]
                if args.save_to == "ai1":
                    db.update_ai_fields(target_id, ai1_output=reply_text)
                elif args.save_to == "ai2":
                    db.update_ai_fields(target_id, ai2_output=reply_text)
                else:
                    db.update_ai_fields(target_id, people_background=reply_text)
                if args.render_out is not None:
                    write_formatted_document(db.list_articles(limit=500), args.render_out)
                print(f"Saved response to {args.save_to} for article #{target_id}.")

        if args.chat:
            messages.append({"role": "assistant", "content": reply_text})
            while True:
                try:
                    follow_up = input("\nYou> ").strip()
                except EOFError:
                    break
                if not follow_up or follow_up.lower() in ("/bye", "exit", "quit"):
                    break
                if follow_up.lower() == "/help":
                    print("Chat commands: /help (show this), /bye or exit or quit (leave chat).")
                    continue
                messages.append({"role": "user", "content": follow_up})
                follow_ctx = (
                    args.num_ctx
                    if args.num_ctx is not None
                    else estimate_context_window("\n".join(m["content"] for m in messages))
                )
                follow_thinking, reply_text, follow_meta = _run_with_progress(messages, follow_ctx)
                save_ask_output(
                    output_path=output_file,
                    model=model_name,
                    prompt_text=follow_up,
                    matched_ids=matched_ids,
                    resolved_ctx=follow_ctx,
                    thinking_text=follow_thinking,
                    response_text=reply_text,
                    meta=follow_meta,
                    append_followup=True,
                )
                print(f"[saved] Appended reply to: {output_file}")
                messages.append({"role": "assistant", "content": reply_text})

        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
