"""Dynamic discovery of national news websites and RSS feeds for any country."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

from .config import OutletConfig
from .scraper import _default_http_session, _default_parse_feed_xml, _extract_response_bytes_or_text
from .wikidata import WIKIDATA_SPARQL_ENDPOINT

logger = logging.getLogger(__name__)

WIKIDATA_API_ENDPOINT = "https://www.wikidata.org/w/api.php"
_COMMON_FEED_PATHS = ("/rss", "/feed", "/rss.xml", "/feed.xml", "/atom.xml")


def _slugify_id(name: str, domain: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if not base:
        base = re.sub(r"[^a-z0-9]+", "_", domain.lower()).strip("_")
    return base[:32] or "outlet"


def _clean_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _resolve_country_qid(
    country_name: str,
    user_agent: str = "NewsResearchBot/1.0",
    timeout: int = 15,
) -> str | None:
    """Resolve a country name (e.g. 'India', 'Germany') to its Wikidata Q-ID fast."""
    params = urlencode(
        {
            "action": "wbsearchentities",
            "search": country_name.strip(),
            "language": "en",
            "type": "item",
            "limit": 8,
            "format": "json",
        }
    )
    req = Request(
        f"{WIKIDATA_API_ENDPOINT}?{params}",
        headers={"User-Agent": user_agent},
    )
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    hits = data.get("search", [])
    if not hits:
        return None

    country_keywords = ("country", "sovereign state", "island country", "republic", "kingdom", "nation")
    for hit in hits:
        desc = (hit.get("description") or "").lower()
        if any(kw in desc for kw in country_keywords):
            return str(hit["id"])

    return str(hits[0]["id"])


def _fetch_outlet_ownership_batch(
    item_qids: list[str],
    user_agent: str = "NewsResearchBot/1.0",
    timeout: int = 20,
) -> dict[str, dict[str, Any]]:
    """Fetch owners, CEOs, and alignments for a small list of Wikidata Q-IDs."""
    if not item_qids:
        return {}

    values_clause = " ".join(f"wd:{qid}" for qid in item_qids)
    query = f"""
    SELECT ?item ?ownerLabel ?ceoLabel ?alignLabel WHERE {{
      VALUES ?item {{ {values_clause} }}
      OPTIONAL {{ ?item wdt:P127 ?owner . }}
      OPTIONAL {{ ?item wdt:P169 ?ceo . }}
      OPTIONAL {{ ?item wdt:P1387 ?align . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}
    """
    params = urlencode({"query": query, "format": "json"})
    req = Request(
        f"{WIKIDATA_SPARQL_ENDPOINT}?{params}",
        headers={
            "Accept": "application/sparql-results+json",
            "User-Agent": user_agent,
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    meta_by_qid: dict[str, dict[str, list[str]]] = {}
    for row in payload.get("results", {}).get("bindings", []):
        uri = row.get("item", {}).get("value", "")
        qid = uri.rsplit("/", 1)[-1]
        entry = meta_by_qid.setdefault(qid, {"owners": [], "key_people": [], "alignments": []})
        owner = row.get("ownerLabel", {}).get("value", "")
        ceo = row.get("ceoLabel", {}).get("value", "")
        align = row.get("alignLabel", {}).get("value", "")
        if owner and not re.match(r"^Q\d+$", owner) and owner not in entry["owners"]:
            entry["owners"].append(owner)
        if ceo and not re.match(r"^Q\d+$", ceo) and ceo not in entry["key_people"]:
            entry["key_people"].append(ceo)
        if align and not re.match(r"^Q\d+$", align) and align not in entry["alignments"]:
            entry["alignments"].append(align)

    return meta_by_qid


def query_country_outlets_wikidata(
    country_name: str,
    limit: int = 24,
    user_agent: str = "NewsResearchBot/1.0",
    timeout: int = 20,
) -> list[dict[str, Any]]:
    """Query Wikidata for active national newspapers, news sites, and agencies."""
    country_qid = _resolve_country_qid(country_name, user_agent=user_agent, timeout=timeout)
    if not country_qid:
        return []

    query = f"""
    SELECT ?item ?itemLabel ?website ?sitelinks WHERE {{
      VALUES ?type {{ wd:Q11032 wd:Q17232649 wd:Q192283 }}
      ?item wdt:P31 ?type ;
            wdt:P17 wd:{country_qid} ;
            wdt:P856 ?website ;
            wikibase:sitelinks ?sitelinks .
      FILTER NOT EXISTS {{ ?item wdt:P576 ?dissolved . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}
    ORDER BY DESC(?sitelinks)
    LIMIT {int(limit) * 2}
    """
    params = urlencode({"query": query, "format": "json"})
    req = Request(
        f"{WIKIDATA_SPARQL_ENDPOINT}?{params}",
        headers={
            "Accept": "application/sparql-results+json",
            "User-Agent": user_agent,
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    seen_domains: set[str] = set()
    seen_qids: set[str] = set()
    base_rows: list[dict[str, Any]] = []

    for row in payload.get("results", {}).get("bindings", []):
        uri = row.get("item", {}).get("value", "")
        qid = uri.rsplit("/", 1)[-1]
        name = row.get("itemLabel", {}).get("value", "").strip()
        website = row.get("website", {}).get("value", "").strip()
        if not qid or not name or not website or re.match(r"^Q\d+$", name):
            continue
        domain = _clean_domain(website)
        if not domain or domain in seen_domains or qid in seen_qids:
            continue
        seen_domains.add(domain)
        seen_qids.add(qid)
        base_rows.append({"qid": qid, "name": name, "website": website, "domain": domain})
        if len(base_rows) >= limit:
            break

    try:
        ownership = _fetch_outlet_ownership_batch(
            [r["qid"] for r in base_rows],
            user_agent=user_agent,
            timeout=timeout,
        )
    except Exception as exc:
        logger.debug("Ownership batch lookup failed (continuing without it): %s", exc)
        ownership = {}

    results: list[dict[str, Any]] = []
    for row in base_rows:
        meta = ownership.get(row["qid"], {})
        results.append(
            {
                "name": row["name"],
                "website": row["website"],
                "domain": row["domain"],
                "owners": meta.get("owners", []),
                "key_people": meta.get("key_people", []),
                "leaning": ", ".join(meta.get("alignments", [])) or "Unknown",
            }
        )
    return results


def _detect_html_lang(page: Any) -> str:
    try:
        vals = page.css("html::attr(lang)").getall()
        if vals and vals[0]:
            return str(vals[0]).strip().lower()
    except Exception:
        pass
    return ""


def _extract_feed_links_from_page(page: Any, base_url: str) -> list[str]:
    selectors = [
        "link[rel='alternate'][type*='rss']::attr(href)",
        "link[rel='alternate'][type*='atom']::attr(href)",
        "link[type='application/rss+xml']::attr(href)",
        "link[type='application/atom+xml']::attr(href)",
        "a[href*='rss']::attr(href)",
        "a[href*='/feed']::attr(href)",
    ]
    found: list[str] = []
    seen: set[str] = set()
    for sel in selectors:
        try:
            hrefs = page.css(sel).getall()
        except Exception:
            continue
        for href in hrefs:
            if not href:
                continue
            full = urljoin(base_url, str(href).strip())
            if full.startswith(("http://", "https://")) and full not in seen:
                seen.add(full)
                found.append(full)
    return found


def _validate_feed(feed_url: str, session: Any, parse_feed_fn: Callable[[Any], Any]) -> bool:
    try:
        resp = session.get(feed_url)
        status = getattr(resp, "status", 200)
        if status and int(status) >= 400:
            return False
        parsed = parse_feed_fn(_extract_response_bytes_or_text(resp))
        return len(getattr(parsed, "entries", [])) > 0
    except Exception:
        return False


def discover_country_outlets(
    country: str,
    limit: int = 6,
    lang: str | None = None,
    timeout_seconds: float = 10.0,
    wikidata_query_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
    session_factory: Callable[[], Any] | None = None,
    parse_feed_fn: Callable[[Any], Any] = _default_parse_feed_xml,
) -> list[OutletConfig]:
    """Discover up to `limit` active national news outlets for `country` and probe RSS feeds."""
    query_fn = wikidata_query_fn or (
        lambda c, lim: query_country_outlets_wikidata(c, limit=lim, timeout=int(max(20, timeout_seconds)))
    )
    sess_factory = session_factory or (lambda: _default_http_session(timeout_seconds=timeout_seconds))

    candidates = query_fn(country, max(limit * 4, 24))
    if not candidates:
        return []

    discovered: list[OutletConfig] = []
    seen_ids: set[str] = set()
    wanted_lang = lang.strip().lower() if lang else None

    with sess_factory() as session:
        for item in candidates:
            if len(discovered) >= limit:
                break

            website = item["website"]
            domain = item["domain"]
            name = item["name"]

            try:
                homepage = session.get(website)
                status = getattr(homepage, "status", 200)
                if status and int(status) >= 400:
                    continue
            except Exception as exc:
                logger.debug("Skipping %s (%s): homepage unreachable (%s)", name, website, exc)
                continue

            if wanted_lang:
                page_lang = _detect_html_lang(homepage)
                if page_lang and not page_lang.startswith(wanted_lang):
                    logger.debug("Skipping %s: lang=%s != %s", name, page_lang, wanted_lang)
                    continue

            feed_candidates = _extract_feed_links_from_page(homepage, website)
            for path in _COMMON_FEED_PATHS:
                probe = urljoin(website.rstrip("/") + "/", path.lstrip("/"))
                if probe not in feed_candidates:
                    feed_candidates.append(probe)

            working_feeds: list[str] = []
            for feed_url in feed_candidates[:8]:
                if _validate_feed(feed_url, session, parse_feed_fn):
                    working_feeds.append(feed_url)
                    break

            outlet_id = _slugify_id(name, domain)
            while outlet_id in seen_ids:
                outlet_id = f"{outlet_id}_2"
            seen_ids.add(outlet_id)

            discovered.append(
                OutletConfig(
                    id=outlet_id,
                    name=name,
                    domain=domain,
                    country=country,
                    leaning=item.get("leaning", "Unknown"),
                    owners=list(item.get("owners", [])),
                    key_people=list(item.get("key_people", [])),
                    rss_feeds=working_feeds,
                    section_urls=[website],
                    link_selector="article a::attr(href), h2 a::attr(href), h3 a::attr(href)",
                    use_stealth_fallback=not working_feeds,
                    is_home=True,
                )
            )
            logger.info(
                "Discovered home outlet: %s (%s) | rss=%d",
                name,
                domain,
                len(working_feeds),
            )

    return discovered
