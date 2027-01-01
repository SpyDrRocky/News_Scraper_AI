"""Configuration loading and data models for the news scraper."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent.parent / "sources.json"
DEFAULT_HOME_SOURCES_PATH = Path(__file__).resolve().parent.parent / "home_sources.json"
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
    is_home: bool = False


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


def _outlet_from_dict(item: dict, is_home: bool = False) -> OutletConfig:
    return OutletConfig(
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
        is_home=bool(item.get("is_home", is_home)),
    )


def load_outlets(
    sources_path: Path | str = DEFAULT_SOURCES_PATH,
    outlet_ids: list[str] | None = None,
    home_sources_path: Path | str | None = DEFAULT_HOME_SOURCES_PATH,
    home_only: bool = False,
) -> list[OutletConfig]:
    """Load global outlets from `sources.json` merged with optional `home_sources.json`."""
    wanted = {oid.strip().lower() for oid in outlet_ids} if outlet_ids else None
    merged: dict[str, OutletConfig] = {}

    if not home_only:
        path = Path(sources_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        for item in payload.get("outlets", []):
            outlet = _outlet_from_dict(item, is_home=False)
            merged[outlet.id] = outlet

    if home_sources_path is not None:
        h_path = Path(home_sources_path)
        if h_path.exists():
            home_payload = json.loads(h_path.read_text(encoding="utf-8"))
            for item in home_payload.get("outlets", []):
                outlet = _outlet_from_dict(item, is_home=True)
                merged[outlet.id] = outlet

    outlets = list(merged.values())
    if home_only:
        outlets = [o for o in outlets if o.is_home]
    if wanted is not None:
        outlets = [o for o in outlets if o.id.lower() in wanted]
    return outlets


def save_home_sources(
    country: str,
    outlets: list[OutletConfig],
    home_sources_path: Path | str = DEFAULT_HOME_SOURCES_PATH,
) -> Path:
    """Persist user-chosen home-country outlets locally into `home_sources.json`."""
    path = Path(home_sources_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = []
    for o in outlets:
        d = asdict(o)
        d["is_home"] = True
        serialized.append(d)

    payload = {
        "home_country": country,
        "outlets": serialized,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path
