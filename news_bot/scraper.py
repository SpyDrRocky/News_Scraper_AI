"""Live news scraper combining RSS discovery, Scrapling fetchers, and Trafilatura."""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from .config import OutletConfig, ScrapedArticle
from .date_utils import (
    apply_overlap,
    get_local_timezone,
    is_within_window,
    local_midnight_today,
    parse_timestamp_utc,
)
from .db import NewsDatabase, new_run_id
from .text_utils import extract_article_links, extract_media_urls, matches_keywords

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
        max_per_outlet: int = 100,
        overlap_minutes: int = 5,
        adaptive_selectors: bool = True,
        session_factory: Callable[[], Any] | None = None,
        stealth_fetch_fn: Callable[[str], Any] | None = None,
        extract_fn: Callable[[str], dict[str, Any] | None] = _default_extract,
        feed_parse_fn: Callable[[Any], Any] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.delay_seconds = delay_seconds
        self.timeout_seconds = timeout_seconds
        self.max_per_outlet = max_per_outlet
        self.overlap_minutes = overlap_minutes
        self.adaptive_selectors = adaptive_selectors
        self._session_factory = session_factory or (
            lambda: _default_http_session(timeout_seconds=self.timeout_seconds)
        )
        self._stealth_fetch = stealth_fetch_fn or (
            lambda url: _default_stealth_fetch(url, timeout_seconds=max(25.0, self.timeout_seconds))
        )
        self._extract = extract_fn
        self._custom_feed_parse_fn = feed_parse_fn
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())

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

    def _resolve_outlet_since(
        self,
        outlet_id: str,
        now_local: datetime,
        explicit_since_utc: datetime | None,
        ignore_history: bool,
    ) -> tuple[datetime, str]:
        """Determine the UTC lower-bound timestamp and human label for an outlet."""
        if explicit_since_utc is not None:
            return explicit_since_utc, "explicit --since"

        if not ignore_history:
            last_iso = self.db.get_outlet_last_scraped(outlet_id)
            if last_iso:
                last_utc, _ = parse_timestamp_utc(last_iso, fallback_tz=now_local.tzinfo)
                if last_utc is not None:
                    return apply_overlap(last_utc, self.overlap_minutes), "since last scrape"

        midnight_utc = local_midnight_today(now_local).astimezone(timezone.utc)
        return midnight_utc, "since 00:00 local today (no history)"

    def discover_links(
        self,
        outlet: OutletConfig,
        session: Any,
        keywords: list[str] | None = None,
        limit: int = 100,
        since_utc: datetime | None = None,
        until_utc: datetime | None = None,
        local_tz: tzinfo | None = None,
    ) -> tuple[list[CandidateLink], int, int, bool]:
        """Discover candidate article URLs from RSS feeds and section pages.

        Returns (candidates, skipped_old_count, skipped_newer_count, discovery_succeeded).
        """
        candidates: list[CandidateLink] = []
        seen_urls: set[str] = set()
        skipped_old = 0
        skipped_newer = 0
        had_success = False

        for feed_url in outlet.rss_feeds:
            if len(candidates) >= limit:
                break
            try:
                parsed = self._parse_feed_via_session(feed_url, session)
                had_success = True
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
                published = (
                    getattr(entry, "published", None)
                    or getattr(entry, "updated", None)
                    or (
                        (entry.get("published") or entry.get("updated"))
                        if isinstance(entry, dict)
                        else None
                    )
                )

                if since_utc is not None:
                    pub_str = str(published) if published else None
                    if not is_within_window(pub_str, since_utc=since_utc, local_tz=local_tz):
                        skipped_old += 1
                        continue
                    if until_utc is not None and not is_within_window(
                        pub_str,
                        since_utc=since_utc,
                        until_utc=until_utc,
                        local_tz=local_tz,
                    ):
                        skipped_newer += 1
                        continue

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
            return candidates, skipped_old, skipped_newer, had_success

        for section_url in outlet.section_urls:
            if len(candidates) >= limit:
                break
            page = self._fetch_page(section_url, session, outlet.use_stealth_fallback)
            if page is None:
                continue
            had_success = True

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

        return candidates, skipped_old, skipped_newer, had_success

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
        run_id: str | None = None,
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
        article_links = extract_article_links(page, candidate.url)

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
            article_links=article_links,
            query_tag=query_tag,
            run_id=run_id,
        )

    def scrape_outlets(
        self,
        outlets: list[OutletConfig],
        keywords: list[str] | None = None,
        limit_per_outlet: int = 0,
        since: datetime | None = None,
        ignore_history: bool = False,
    ) -> dict[str, Any]:
        """Scrape all matching articles since each outlet's last run (or 00:00 local today).

        `limit_per_outlet=0` means uncapped within the time window (up to `self.max_per_outlet`).
        """
        now_local = self._now_fn()
        if now_local.tzinfo is None:
            now_local = now_local.replace(tzinfo=get_local_timezone())
        local_tz = now_local.tzinfo

        explicit_since_utc: datetime | None = None
        if since is not None:
            explicit_since_utc = (
                since.replace(tzinfo=local_tz) if since.tzinfo is None else since
            ).astimezone(timezone.utc)

        effective_limit = limit_per_outlet if limit_per_outlet > 0 else self.max_per_outlet
        run_id = new_run_id()
        started_utc = now_local.astimezone(timezone.utc)
        default_window_start = (
            explicit_since_utc
            if explicit_since_utc is not None
            else local_midnight_today(now_local).astimezone(timezone.utc)
        )

        self.db.start_scrape_run(
            run_id=run_id,
            command="scrape",
            started_at=started_utc.replace(microsecond=0).isoformat(),
            window_start=default_window_start.replace(microsecond=0).isoformat(),
            outlet_filter=",".join(o.id for o in outlets) if outlets else None,
        )

        stats: dict[str, Any] = {
            "run_id": run_id,
            "started_at": now_local.replace(microsecond=0).isoformat(),
            "cutoff_at": now_local.replace(microsecond=0).isoformat(),
            "finished_at": None,
            "discovered": 0,
            "saved": 0,
            "skipped_existing": 0,
            "skipped_old": 0,
            "skipped_newer": 0,
            "failed": 0,
        }
        started_utc_iso = started_utc.replace(microsecond=0).isoformat()
        query_tag = ",".join(keywords) if keywords else None
        total = len(outlets)
        run_status = "completed"

        try:
            with self._session_factory() as session:
                for idx, outlet in enumerate(outlets, start=1):
                    self.db.upsert_outlet(outlet)
                    outlet_since_utc, since_reason = self._resolve_outlet_since(
                        outlet.id,
                        now_local,
                        explicit_since_utc,
                        ignore_history,
                    )
                    outlet_since_local = outlet_since_utc.astimezone(local_tz).replace(microsecond=0)
                    logger.info(
                        "[%d/%d] Scraping %s (%s) | window: %s -> %s (%s)",
                        idx,
                        total,
                        outlet.name,
                        outlet.id,
                        outlet_since_local.isoformat(),
                        now_local.replace(microsecond=0).isoformat(),
                        since_reason,
                    )

                    candidates, old_from_feed, newer_from_feed, discovery_ok = self.discover_links(
                        outlet=outlet,
                        session=session,
                        keywords=keywords,
                        limit=max(effective_limit * 2, 120),
                        since_utc=outlet_since_utc,
                        until_utc=started_utc,
                        local_tz=local_tz,
                    )
                    stats["discovered"] += len(candidates)
                    stats["skipped_old"] += old_from_feed
                    stats["skipped_newer"] += newer_from_feed

                    saved_for_outlet = 0
                    skipped_for_outlet = 0
                    old_for_outlet = old_from_feed
                    newer_for_outlet = newer_from_feed
                    failed_for_outlet = 0

                    for candidate in candidates:
                        if saved_for_outlet >= effective_limit:
                            break
                        if self.db.article_exists(candidate.url):
                            stats["skipped_existing"] += 1
                            skipped_for_outlet += 1
                            continue

                        article = self._scrape_candidate(
                            outlet,
                            candidate,
                            session,
                            query_tag,
                            run_id=run_id,
                        )
                        if article is None:
                            stats["failed"] += 1
                            failed_for_outlet += 1
                        else:
                            if not is_within_window(
                                article.published_at,
                                since_utc=outlet_since_utc,
                                local_tz=local_tz,
                            ):
                                stats["skipped_old"] += 1
                                old_for_outlet += 1
                                continue
                            if not is_within_window(
                                article.published_at,
                                since_utc=outlet_since_utc,
                                until_utc=started_utc,
                                local_tz=local_tz,
                            ):
                                stats["skipped_newer"] += 1
                                newer_for_outlet += 1
                                continue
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

                    # Store the frozen scrape-start cutoff (started_utc) so next run resumes from it.
                    if discovery_ok:
                        self.db.set_outlet_last_scraped(outlet.id, started_utc_iso)

                    logger.info(
                        "  -> %s: saved=%d, skipped_existing=%d, skipped_old=%d, skipped_newer=%d, failed=%d",
                        outlet.id,
                        saved_for_outlet,
                        skipped_for_outlet,
                        old_for_outlet,
                        newer_for_outlet,
                        failed_for_outlet,
                    )
        except KeyboardInterrupt:
            run_status = "interrupted"
            raise
        except Exception:
            run_status = "failed"
            raise
        finally:
            finished_local = self._now_fn()
            if finished_local.tzinfo is None:
                finished_local = finished_local.replace(tzinfo=local_tz)
            finished_utc_iso = finished_local.astimezone(timezone.utc).replace(microsecond=0).isoformat()
            stats["finished_at"] = finished_local.replace(microsecond=0).isoformat()
            self.db.finish_scrape_run(
                run_id=run_id,
                finished_at=finished_utc_iso,
                window_end=started_utc_iso,
                status=run_status,
                saved_count=stats["saved"],
            )

        return stats
