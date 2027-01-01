"""Sentence splitting, keyword matching, and media URL extraction helpers."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin


# Common abbreviations that should not trigger sentence breaks.
_ABBREVIATIONS = (
    "Mr.",
    "Mrs.",
    "Ms.",
    "Dr.",
    "Prof.",
    "Gen.",
    "Sen.",
    "Rep.",
    "Gov.",
    "Pres.",
    "U.S.",
    "U.K.",
    "U.N.",
    "E.U.",
    "St.",
    "Inc.",
    "Ltd.",
    "Co.",
    "Corp.",
    "No.",
    "vs.",
    "etc.",
    "Jan.",
    "Feb.",
    "Mar.",
    "Apr.",
    "Aug.",
    "Sept.",
    "Oct.",
    "Nov.",
    "Dec.",
)

_ABBREV_PLACEHOLDER = "<DOT>"


def split_sentences(text: str) -> list[str]:
    """Split article text into clean, non-empty sentences for citation indexing."""
    if not text or not text.strip():
        return []

    sentences: list[str] = []
    # Respect paragraph breaks first so headings/lists stay separate.
    paragraphs = [p.strip() for p in re.split(r"\n+", text) if p.strip()]

    for paragraph in paragraphs:
        protected = paragraph
        for abbr in _ABBREVIATIONS:
            protected = protected.replace(abbr, abbr.replace(".", _ABBREV_PLACEHOLDER))

        # Protect decimal numbers like 3.14 or $1.5 billion.
        protected = re.sub(r"(\d)\.(\d)", rf"\1{_ABBREV_PLACEHOLDER}\2", protected)

        parts = re.split(r'(?<=[.!?])\s+(?=[A-Z0-9"\'\u201c\u2018(])', protected)
        for part in parts:
            restored = part.replace(_ABBREV_PLACEHOLDER, ".").strip()
            if restored:
                sentences.append(restored)

    return sentences


def matches_keywords(text: str, keywords: list[str] | None) -> bool:
    """Return True if no keywords are given or any keyword matches case-insensitively."""
    if not keywords:
        return True
    haystack = text.lower()
    return any(kw.strip().lower() in haystack for kw in keywords if kw.strip())


def extract_media_urls(page: Any, base_url: str) -> list[str]:
    """Extract video and embedded player URLs from a Scrapling Response/Selector."""
    if page is None:
        return []

    selectors = [
        "video::attr(src)",
        "video source::attr(src)",
        "meta[property='og:video']::attr(content)",
        "meta[property='og:video:url']::attr(content)",
        "iframe[src*='youtube']::attr(src)",
        "iframe[src*='youtu.be']::attr(src)",
        "iframe[src*='vimeo']::attr(src)",
        "iframe[src*='dailymotion']::attr(src)",
        "iframe[src*='jwplayer']::attr(src)",
    ]

    found: list[str] = []
    seen: set[str] = set()

    for selector in selectors:
        try:
            raw_values = page.css(selector).getall()
        except Exception:
            continue
        for val in raw_values:
            if not val:
                continue
            cleaned = urljoin(base_url, str(val).strip())
            if cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)

    return found


def extract_article_links(page: Any, base_url: str) -> list[str]:
    """Extract content hyperlinks from an article page for revision link-diffing."""
    if page is None:
        return []

    selectors = [
        "article a::attr(href)",
        "main a::attr(href)",
        "p a::attr(href)",
    ]

    found: list[str] = []
    seen: set[str] = set()

    for selector in selectors:
        try:
            raw_values = page.css(selector).getall()
        except Exception:
            continue
        for val in raw_values:
            if not val:
                continue
            cleaned = urljoin(base_url, str(val).strip())
            if not cleaned.startswith(("http://", "https://")):
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)

    return found
