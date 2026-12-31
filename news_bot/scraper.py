"""Live news scraper combining RSS discovery, Scrapling fetchers, and Trafilatura."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from .config import OutletConfig, ScrapedArticle
from .db import NewsDatabase
from .text_utils import extract_media_urls, matches_keywords

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CandidateLink:
    """Candidate article URL discovered from an RSS feed or section page."""

    url: str
    title_hint: str = ""
    published_hint: str | None = None


def _default_extract(html: str) -> dict[str, Any] | None:
    """Extract structured article text and metadata from HTML using Trafilatura."""
    try:
        import trafilatura
    except ImportError as exc:
        raise RuntimeError(
            "Missing 'trafilatura'. Run: pip install -r requirements.txt"
        ) from exc

    raw = trafilatura.extract(html, output_format="json", with_metadata=True)
    if not raw:
        return None
    data = json.loads(raw)
    if not data.get("text"):
        return None
    return data


def _default_parse_feed_xml(raw_feed: bytes | str) -> Any:
    """Parse already-downloaded RSS/Atom XML content with feedparser."""
    try:
        import feedparser
    except ImportError as exc:
        raise RuntimeError(
            "Missing 'feedparser'. Run: pip install -r requirements.txt"
        ) from exc

    return feedparser.parse(raw_feed)


def _default_http_session(timeout_seconds: float = 15.0) -> Any:
    """Create a Scrapling FetcherSession with bounded timeout and retries."""
    try:
        from scrapling.fetchers import FetcherSession
    except ImportError as exc:
        raise RuntimeError(
            'Missing \'scrapling\'. Run: pip install "scrapling[fetchers]" && scrapling install'
        ) from exc

    return FetcherSession(timeout=timeout_seconds, retries=1, retry_delay=1)


def _default_stealth_fetch(url: str, timeout_seconds: float = 25.0) -> Any:
    """Fetch a JS-rendered page using Scrapling's StealthyFetcher."""
    try:
        from scrapling.fetchers import StealthyFetcher
    except ImportError as exc:
        raise RuntimeError(
            'Missing \'scrapling[fetchers]\'. Run: pip install "scrapling[fetchers]" && scrapling install'
        ) from exc

    return StealthyFetcher.fetch(
        url,
        headless=True,
        network_idle=True,
        timeout=int(timeout_seconds * 1000),
        retries=1,
    )


def _is_same_domain(url: str, domain: str) -> bool:
    """Check whether a URL belongs to the outlet domain or one of its subdomains."""
    host = (urlparse(url).hostname or "").lower()
    target = domain.lower().lstrip(".")
    return host == target or host.endswith(f".{target}")


def _extract_response_bytes_or_text(page: Any) -> bytes | str:
    """Extract raw payload from a Scrapling Response for XML/HTML parsers."""
    body = getattr(page, "body", None)
    if body:
        return body
    text = getattr(page, "text", None)
    if text:
        return text
    return str(getattr(page, "html_content", ""))


class NewsScraper:
    """Scrapes news articles across configured outlets and stores them in SQLite."""

    def __init__(
        self,
        db: NewsDatabase,
        delay_seconds: float = 0.5,
        timeout_seconds: float = 15.0,
        adaptive_selectors: bool = True,
        session_factory: Callable[[], Any] | None = None,
        stealth_fetch_fn: Callable[[str], Any] | None = None,
        extract_fn: Callable[[str], dict[str, Any] | None] = _default_extract,
        feed_parse_fn: Callable[[Any], Any] | None = None,
    ) -> None:
        self.db = db
        self.delay_seconds = delay_seconds
        self.timeout_seconds = timeout_seconds
        self.adaptive_selectors = adaptive_selectors
        self._session_factory = session_factory or (
            lambda: _default_http_session(timeout_seconds=self.timeout_seconds)
        )
        self._stealth_fetch = stealth_fetch_fn or (
            lambda url: _default_stealth_fetch(url, timeout_seconds=max(25.0, self.timeout_seconds))
        )
        self._extract = extract_fn
        self._custom_feed_parse_fn = feed_parse_fn

    def _parse_feed_via_session(self, feed_url: str, session: Any) -> Any:
        """Download an RSS feed with Scrapling's timed session, then parse XML."""
        if self._custom_feed_parse_fn is not None:
            return self._custom_feed_parse_fn(feed_url)

        page = session.get(feed_url)
        status = getattr(page, "status", 200)
        if status and int(status) >= 400:
            raise RuntimeError(f"HTTP {status}")
        payload = _extract_response_bytes_or_text(page)
        return _default_parse_feed_xml(payload)

    def discover_links(
        self,
        outlet: OutletConfig,
        session: Any,
        keywords: list[str] | None = None,
        limit: int = 10,
    ) -> list[CandidateLink]:
        """Discover candidate article URLs from an outlet's RSS feeds and section pages."""
        candidates: list[CandidateLink] = []
        seen_urls: set[str] = set()

        for feed_url in outlet.rss_feeds:
            if len(candidates) >= limit:
                break
            try:
                parsed = self._parse_feed_via_session(feed_url, session)
            except Exception as exc:
                logger.warning("Failed fetching RSS feed %s: %s", feed_url, exc)
                continue

            for entry in getattr(parsed, "entries", []):
                url = getattr(entry, "link", None) or (
                    entry.get("link") if isinstance(entry, dict) else None
                )
                if not url or url in seen_urls:
                    continue
                title = getattr(entry, "title", "") or (
                    entry.get("title", "") if isinstance(entry, dict) else ""
                )
                summary = getattr(entry, "summary", "") or (
                    entry.get("summary", "") if isinstance(entry, dict) else ""
                )
                published = getattr(entry, "published", None) or (
                    entry.get("published") if isinstance(entry, dict) else None
                )

                if not matches_keywords(f"{title} {summary} {url}", keywords):
                    continue

                seen_urls.add(url)
                candidates.append(
                    CandidateLink(
                        url=url,
                        title_hint=str(title),
                        published_hint=str(published) if published else None,
                    )
                )
                if len(candidates) >= limit:
                    break

        if len(candidates) >= limit:
            return candidates

        for section_url in outlet.section_urls:
            if len(candidates) >= limit:
                break
            page = self._fetch_page(section_url, session, outlet.use_stealth_fallback)
            if page is None:
                continue

            hrefs = self._select_links(page, outlet.link_selector)
            for href in hrefs:
                full_url = urljoin(section_url, str(href).strip())
                if not full_url.startswith(("http://", "https://")):
                    continue
                if not _is_same_domain(full_url, outlet.domain):
                    continue
                if full_url in seen_urls:
                    continue
                if not matches_keywords(full_url, keywords):
                    continue

                seen_urls.add(full_url)
                candidates.append(CandidateLink(url=full_url))
                if len(candidates) >= limit:
                    break

            if self.delay_seconds > 0:
                time.sleep(self.delay_seconds)

        return candidates

    def _select_links(self, page: Any, selector: str) -> list[str]:
        """Extract link hrefs using Scrapling's CSS selector and adaptive tracking."""
        if not self.adaptive_selectors:
            return page.css(selector).getall()

        try:
            links = page.css(selector, adaptive=True).getall()
            if links:
                return links
        except Exception:
            pass

        try:
            return page.css(selector, auto_save=True).getall()
        except Exception:
            return page.css(selector).getall()

    def _fetch_page(
        self,
        url: str,
        session: Any,
        allow_stealth_fallback: bool,
    ) -> Any | None:
        """Fetch a page via HTTP first, optionally falling back to StealthyFetcher."""
        try:
            page = session.get(url)
            status = getattr(page, "status", 200)
            if status and int(status) < 400 and getattr(page, "html_content", None):
                return page
        except Exception as exc:
            logger.debug("HTTP fetch failed for %s: %s", url, exc)

        if not allow_stealth_fallback:
            return None

        try:
            return self._stealth_fetch(url)
        except Exception as exc:
            logger.warning("Stealth fetch failed for %s: %s", url, exc)
            return None

    def _scrape_candidate(
        self,
        outlet: OutletConfig,
        candidate: CandidateLink,
        session: Any,
        query_tag: str | None,
    ) -> ScrapedArticle | None:
        """Download and extract a single article URL into a ScrapedArticle."""
        page = self._fetch_page(candidate.url, session, outlet.use_stealth_fallback)
        if page is None:
            return None

        extracted = self._extract(str(page.html_content))

        if extracted is None and outlet.use_stealth_fallback:
            try:
                page = self._stealth_fetch(candidate.url)
                if page is not None:
                    extracted = self._extract(str(page.html_content))
            except Exception as exc:
                logger.warning("Stealth fallback extraction failed for %s: %s", candidate.url, exc)

        if extracted is None:
            return None

        text = str(extracted.get("text", "")).strip()
        if not text:
            return None

        title = str(extracted.get("title") or candidate.title_hint or candidate.url).strip()
        media_urls = extract_media_urls(page, candidate.url)

        return ScrapedArticle(
            outlet_id=outlet.id,
            url=candidate.url,
            canonical_url=str(extracted.get("source") or candidate.url),
            title=title,
            raw_text=text,
            source_type="live",
            author=extracted.get("author"),
            published_at=extracted.get("date") or candidate.published_hint,
            media_urls=media_urls,
            query_tag=query_tag,
        )

    def scrape_outlets(
        self,
        outlets: list[OutletConfig],
        keywords: list[str] | None = None,
        limit_per_outlet: int = 5,
    ) -> dict[str, int]:
        """Scrape up to `limit_per_outlet` new articles from each configured outlet."""
        stats = {"discovered": 0, "saved": 0, "skipped_existing": 0, "failed": 0}
        query_tag = ",".join(keywords) if keywords else None
        total = len(outlets)

        with self._session_factory() as session:
            for idx, outlet in enumerate(outlets, start=1):
                logger.info("[%d/%d] Scraping %s (%s)...", idx, total, outlet.name, outlet.id)
                self.db.upsert_outlet(outlet)
                candidates = self.discover_links(
                    outlet=outlet,
                    session=session,
                    keywords=keywords,
                    limit=limit_per_outlet * 2,
                )
                stats["discovered"] += len(candidates)

                saved_for_outlet = 0
                skipped_for_outlet = 0
                failed_for_outlet = 0

                for candidate in candidates:
                    if saved_for_outlet >= limit_per_outlet:
                        break
                    if self.db.article_exists(candidate.url):
                        stats["skipped_existing"] += 1
                        skipped_for_outlet += 1
                        continue

                    article = self._scrape_candidate(outlet, candidate, session, query_tag)
                    if article is None:
                        stats["failed"] += 1
                        failed_for_outlet += 1
                    else:
                        if keywords and not matches_keywords(
                            f"{article.title}\n{article.raw_text}",
                            keywords,
                        ):
                            continue
                        article_id = self.db.save_article(article)
                        if article_id is not None:
                            stats["saved"] += 1
                            saved_for_outlet += 1
                        else:
                            stats["skipped_existing"] += 1
                            skipped_for_outlet += 1

                    if self.delay_seconds > 0:
                        time.sleep(self.delay_seconds)

                logger.info(
                    "  -> %s: saved=%d, skipped=%d, failed=%d (from %d candidates)",
                    outlet.id,
                    saved_for_outlet,
                    skipped_for_outlet,
                    failed_for_outlet,
                    len(candidates),
                )

        return stats
