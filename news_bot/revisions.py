"""Silent-edit / revision detection using local re-checks and Wayback snapshots."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

from .config import OutletConfig
from .db import NewsDatabase
from .diff_utils import compute_link_diff, compute_sentence_diff
from .scraper import _default_extract, _default_http_session, _default_stealth_fetch
from .text_utils import extract_article_links, extract_media_urls
from .wayback import _default_fetcher_get

logger = logging.getLogger(__name__)

_WAYBACK_PREFIX_RE = re.compile(r"^https?://web\.archive\.org/web/\d+(?:[a-z_]+)?/(https?://.+)$")


def normalize_wayback_link(url: str) -> str:
    """Strip Internet Archive's /web/<ts>/ wrapper so links compare cleanly to live URLs."""
    match = _WAYBACK_PREFIX_RE.match(url.strip())
    return match.group(1) if match else url.strip()


def _default_wayback_oldest(target_url: str, user_agent: str) -> Any | None:
    """Fetch the oldest HTTP 200 snapshot record for a URL via Wayback CDX."""
    try:
        from waybackpy import WaybackMachineCDXServerAPI
    except ImportError as exc:
        raise RuntimeError(
            "Missing 'waybackpy'. Run: pip install -r requirements.txt"
        ) from exc

    try:
        cdx = WaybackMachineCDXServerAPI(
            url=target_url,
            user_agent=user_agent,
            filters=["statuscode:200"],
        )
        return cdx.oldest()
    except Exception as exc:
        logger.debug("No Wayback oldest snapshot for %s: %s", target_url, exc)
        return None


class RevisionChecker:
    """Detects title, body text, and link edits across live re-checks and Wayback."""

    def __init__(
        self,
        db: NewsDatabase,
        delay_seconds: float = 1.0,
        timeout_seconds: float = 15.0,
        user_agent: str = "NewsResearchBot/1.0",
        outlets_by_id: dict[str, OutletConfig] | None = None,
        session_factory: Callable[[], Any] | None = None,
        stealth_fetch_fn: Callable[[str], Any] | None = None,
        wayback_fetch_fn: Callable[[str], Any] = _default_fetcher_get,
        wayback_oldest_fn: Callable[[str, str], Any | None] = _default_wayback_oldest,
        extract_fn: Callable[[str], dict[str, Any] | None] = _default_extract,
    ) -> None:
        self.db = db
        self.delay_seconds = delay_seconds
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent
        self.outlets_by_id = outlets_by_id or {}
        self._session_factory = session_factory or (
            lambda: _default_http_session(timeout_seconds=self.timeout_seconds)
        )
        self._stealth_fetch = stealth_fetch_fn or (
            lambda url: _default_stealth_fetch(url, timeout_seconds=max(25.0, self.timeout_seconds))
        )
        self._wayback_fetch = wayback_fetch_fn
        self._wayback_oldest = wayback_oldest_fn
        self._extract = extract_fn

    def _fetch_live_page(self, url: str, session: Any, allow_stealth: bool) -> Any | None:
        try:
            page = session.get(url)
            status = getattr(page, "status", 200)
            if status and int(status) < 400 and getattr(page, "html_content", None):
                return page
        except Exception as exc:
            logger.debug("Live re-check HTTP fetch failed for %s: %s", url, exc)

        if not allow_stealth:
            return None
        try:
            return self._stealth_fetch(url)
        except Exception as exc:
            logger.warning("Live re-check stealth fetch failed for %s: %s", url, exc)
            return None

    def _extract_page_snapshot(
        self,
        page: Any,
        base_url: str,
        strip_wayback_links: bool = False,
    ) -> tuple[str, str, list[str]] | None:
        extracted = self._extract(str(page.html_content))
        if not extracted or not str(extracted.get("text", "")).strip():
            return None

        title = str(extracted.get("title") or base_url).strip()
        text = str(extracted["text"]).strip()
        raw_links = extract_article_links(page, base_url) + extract_media_urls(page, base_url)
        if strip_wayback_links:
            raw_links = [normalize_wayback_link(link) for link in raw_links]
        deduped_links = list(dict.fromkeys(raw_links))
        return title, text, deduped_links

    def check_local_changes(
        self,
        outlet_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Re-fetch stored live articles and diff against the baseline stored in SQLite."""
        articles = self.db.list_articles(limit=limit, outlet_id=outlet_id, source_type="live")
        stats: dict[str, Any] = {
            "checked": 0,
            "changed": 0,
            "unchanged": 0,
            "failed": 0,
            "revisions": [],
        }

        with self._session_factory() as session:
            for idx, art in enumerate(articles, start=1):
                logger.info("[%d/%d] Re-checking %s (%s)...", idx, len(articles), art["title"][:60], art["outlet_id"])
                outlet_cfg = self.outlets_by_id.get(art["outlet_id"])
                allow_stealth = outlet_cfg.use_stealth_fallback if outlet_cfg else False

                page = self._fetch_live_page(art["url"], session, allow_stealth)
                if page is None:
                    stats["failed"] += 1
                    continue

                snap = self._extract_page_snapshot(page, art["url"])
                if snap is None and allow_stealth:
                    try:
                        page = self._stealth_fetch(art["url"])
                        if page is not None:
                            snap = self._extract_page_snapshot(page, art["url"])
                    except Exception:
                        snap = None

                if snap is None:
                    stats["failed"] += 1
                    continue

                new_title, new_text, new_links = snap
                old_links = list(dict.fromkeys((art.get("article_links") or []) + (art.get("media_urls") or [])))
                stats["checked"] += 1

                changes = compute_sentence_diff(
                    art["raw_text"],
                    new_text,
                    revision_prefix=f"DOC-{art['id']}-REV",
                )
                removed_links, added_links = compute_link_diff(old_links, new_links)

                rev_id = self.db.save_revision(
                    article_id=art["id"],
                    comparison_source="local_recheck",
                    old_timestamp=art["published_at"] or art["scraped_at"],
                    old_url=art["url"],
                    new_url=art["url"],
                    old_title=art["title"],
                    new_title=new_title,
                    old_text=art["raw_text"],
                    new_text=new_text,
                    old_links=old_links,
                    new_links=new_links,
                    changes=changes,
                    removed_links=removed_links,
                    added_links=added_links,
                )

                if rev_id is not None:
                    stats["changed"] += 1
                    stats["revisions"].extend(self.db.list_revisions(article_id=art["id"], limit=1))
                else:
                    stats["unchanged"] += 1

                if self.delay_seconds > 0:
                    time.sleep(self.delay_seconds)

        return stats

    def check_wayback_changes(
        self,
        outlet_id: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Compare stored live articles against their oldest Wayback Machine snapshot."""
        articles = self.db.list_articles(limit=limit, outlet_id=outlet_id, source_type="live")
        stats: dict[str, Any] = {
            "checked": 0,
            "changed": 0,
            "no_snapshot": 0,
            "unchanged": 0,
            "failed": 0,
            "revisions": [],
        }

        for idx, art in enumerate(articles, start=1):
            target_url = art["canonical_url"] or art["url"]
            logger.info("[%d/%d] Checking Wayback oldest snapshot for %s...", idx, len(articles), target_url)

            oldest = self._wayback_oldest(target_url, self.user_agent)
            if oldest is None:
                stats["no_snapshot"] += 1
                continue

            archive_url = str(getattr(oldest, "archive_url", ""))
            old_ts = str(getattr(oldest, "timestamp", getattr(oldest, "datetime_timestamp", "")))
            if not archive_url:
                stats["no_snapshot"] += 1
                continue

            try:
                page = self._wayback_fetch(archive_url)
                snap = self._extract_page_snapshot(page, archive_url, strip_wayback_links=True)
            except Exception as exc:
                logger.warning("Failed fetching Wayback snapshot %s: %s", archive_url, exc)
                stats["failed"] += 1
                continue

            if snap is None:
                stats["failed"] += 1
                continue

            old_title, old_text, old_links = snap
            new_links = list(dict.fromkeys((art.get("article_links") or []) + (art.get("media_urls") or [])))
            stats["checked"] += 1

            changes = compute_sentence_diff(
                old_text,
                art["raw_text"],
                revision_prefix=f"DOC-{art['id']}-WB",
            )
            removed_links, added_links = compute_link_diff(old_links, new_links)

            rev_id = self.db.save_revision(
                article_id=art["id"],
                comparison_source="wayback",
                old_timestamp=old_ts,
                old_url=archive_url,
                new_url=art["url"],
                old_title=old_title,
                new_title=art["title"],
                old_text=old_text,
                new_text=art["raw_text"],
                old_links=old_links,
                new_links=new_links,
                changes=changes,
                removed_links=removed_links,
                added_links=added_links,
            )

            if rev_id is not None:
                stats["changed"] += 1
                stats["revisions"].extend(self.db.list_revisions(article_id=art["id"], limit=1))
            else:
                stats["unchanged"] += 1

            if self.delay_seconds > 0:
                time.sleep(self.delay_seconds)

        return stats
