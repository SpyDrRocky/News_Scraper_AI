"""Historical news lookup using the Internet Archive Wayback Machine CDX API."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from .config import OutletConfig, ScrapedArticle
from .db import NewsDatabase, new_run_id
from .scraper import _default_extract
from .text_utils import extract_article_links, extract_media_urls, matches_keywords

logger = logging.getLogger(__name__)


def _default_cdx_snapshots(
    target_url: str,
    start_timestamp: str,
    end_timestamp: str,
    user_agent: str,
) -> list[Any]:
    """Query the Wayback CDX Server API for archived snapshots matching a URL prefix."""
    try:
        from waybackpy import WaybackMachineCDXServerAPI
    except ImportError as exc:
        raise RuntimeError(
            "Missing 'waybackpy'. Run: pip install -r requirements.txt"
        ) from exc

    cdx = WaybackMachineCDXServerAPI(
        url=target_url,
        user_agent=user_agent,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
        match_type="prefix",
        collapses=["timestamp:8"],
        filters=["statuscode:200"],
    )
    return list(cdx.snapshots())


def _default_fetcher_get(url: str, timeout_seconds: float = 20.0) -> Any:
    """Fetch a single Wayback snapshot URL with Scrapling's Fetcher."""
    try:
        from scrapling.fetchers import Fetcher
    except ImportError as exc:
        raise RuntimeError(
            'Missing \'scrapling[fetchers]\'. Run: pip install "scrapling[fetchers]" && scrapling install'
        ) from exc

    return Fetcher.get(url, timeout=timeout_seconds, retries=1)


class WaybackScraper:
    """Searches historical archived URLs via Wayback CDX and extracts article text."""

    def __init__(
        self,
        db: NewsDatabase,
        delay_seconds: float = 2.0,
        user_agent: str = "NewsResearchBot/1.0",
        cdx_snapshots_fn: Callable[[str, str, str, str], list[Any]] = _default_cdx_snapshots,
        fetch_fn: Callable[[str], Any] = _default_fetcher_get,
        extract_fn: Callable[[str], dict[str, Any] | None] = _default_extract,
    ) -> None:
        self.db = db
        self.delay_seconds = delay_seconds
        self.user_agent = user_agent
        self._cdx_snapshots = cdx_snapshots_fn
        self._fetch = fetch_fn
        self._extract = extract_fn

    def scrape_history(
        self,
        outlets: list[OutletConfig],
        keywords: list[str],
        start_timestamp: str = "20220101",
        end_timestamp: str = "20251231",
        limit_per_outlet: int = 5,
    ) -> dict[str, int]:
        """Search Wayback snapshots per outlet, filter by keyword in URL/text, and save."""
        stats = {"snapshots_checked": 0, "saved": 0, "skipped_existing": 0, "failed": 0}
        query_tag = ",".join(keywords)
        run_id = new_run_id()

        for outlet in outlets:
            self.db.upsert_outlet(outlet)
            target_prefixes = outlet.section_urls or [f"https://{outlet.domain}/"]

            seen_originals: set[str] = set()
            saved_for_outlet = 0

            for prefix in target_prefixes:
                if saved_for_outlet >= limit_per_outlet:
                    break

                try:
                    snapshots = self._cdx_snapshots(
                        prefix,
                        start_timestamp,
                        end_timestamp,
                        self.user_agent,
                    )
                except Exception as exc:
                    logger.warning("Wayback CDX query failed for %s: %s", prefix, exc)
                    continue

                for snap in snapshots:
                    if saved_for_outlet >= limit_per_outlet:
                        break
                    stats["snapshots_checked"] += 1

                    status = str(getattr(snap, "statuscode", "200"))
                    original_url = str(getattr(snap, "original", ""))
                    archive_url = str(getattr(snap, "archive_url", ""))
                    ts = str(getattr(snap, "timestamp", getattr(snap, "datetime_timestamp", "")))

                    if status != "200" or not original_url or not archive_url:
                        continue
                    if original_url in seen_originals:
                        continue
                    if not matches_keywords(original_url, keywords):
                        continue

                    seen_originals.add(original_url)
                    if self.db.article_exists(archive_url) or self.db.article_exists(original_url):
                        stats["skipped_existing"] += 1
                        continue

                    try:
                        page = self._fetch(archive_url)
                        extracted = self._extract(str(page.html_content))
                    except Exception as exc:
                        logger.warning("Failed fetching Wayback snapshot %s: %s", archive_url, exc)
                        stats["failed"] += 1
                        continue

                    if not extracted or not str(extracted.get("text", "")).strip():
                        stats["failed"] += 1
                        continue

                    text = str(extracted["text"]).strip()
                    title = str(extracted.get("title") or original_url).strip()

                    if not matches_keywords(f"{title}\n{text}", keywords):
                        continue

                    article = ScrapedArticle(
                        outlet_id=outlet.id,
                        url=archive_url,
                        canonical_url=original_url,
                        title=title,
                        raw_text=text,
                        source_type="wayback",
                        wayback_timestamp=ts,
                        author=extracted.get("author"),
                        published_at=extracted.get("date"),
                        media_urls=extract_media_urls(page, archive_url),
                        article_links=extract_article_links(page, archive_url),
                        query_tag=query_tag,
                        run_id=run_id,
                    )
                    article_id = self.db.save_article(article)
                    if article_id is not None:
                        stats["saved"] += 1
                        saved_for_outlet += 1
                    else:
                        stats["skipped_existing"] += 1

                    if self.delay_seconds > 0:
                        time.sleep(self.delay_seconds)

        return stats
