"""Configuration loading and data models for the news scraper."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent.parent / "sources.json"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "news.db"
DEFAULT_REPORT_PATH = Path(__file__).resolve().parent.parent / "data" / "formatted_news.txt"


@dataclass(slots=True)
class OutletConfig:
    """Configuration and ownership metadata for a single news outlet."""

    id: str
    name: str
    domain: str
    country: str = "Unknown"
    leaning: str = "Unknown"
    owners: list[str] = field(default_factory=list)
    key_people: list[str] = field(default_factory=list)
    rss_feeds: list[str] = field(default_factory=list)
    section_urls: list[str] = field(default_factory=list)
    link_selector: str = "article a::attr(href)"
    use_stealth_fallback: bool = False


@dataclass(slots=True)
class ScrapedArticle:
    """Normalized article record produced by live or Wayback scraping."""

    outlet_id: str
    url: str
    canonical_url: str
    title: str
    raw_text: str
    source_type: str = "live"
    wayback_timestamp: str | None = None
    author: str | None = None
    published_at: str | None = None
    media_urls: list[str] = field(default_factory=list)
    article_links: list[str] = field(default_factory=list)
    query_tag: str | None = None
    run_id: str | None = None
    ai1_output: str | None = None
    ai2_output: str | None = None
    extra_ai_outputs: dict[str, str] = field(default_factory=dict)
    people_background: str | None = None


def load_outlets(
    sources_path: Path | str = DEFAULT_SOURCES_PATH,
    outlet_ids: list[str] | None = None,
) -> list[OutletConfig]:
    """Load outlet configurations from JSON, optionally filtering by outlet IDs."""
    path = Path(sources_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_outlets = payload.get("outlets", [])

    wanted = {oid.strip().lower() for oid in outlet_ids} if outlet_ids else None
    outlets: list[OutletConfig] = []

    for item in raw_outlets:
        outlet = OutletConfig(
            id=item["id"],
            name=item["name"],
            domain=item["domain"],
            country=item.get("country", "Unknown"),
            leaning=item.get("leaning", "Unknown"),
            owners=list(item.get("owners", [])),
            key_people=list(item.get("key_people", [])),
            rss_feeds=list(item.get("rss_feeds", [])),
            section_urls=list(item.get("section_urls", [])),
            link_selector=item.get("link_selector", "article a::attr(href)"),
            use_stealth_fallback=bool(item.get("use_stealth_fallback", False)),
        )
        if wanted is None or outlet.id.lower() in wanted:
            outlets.append(outlet)

    return outlets
