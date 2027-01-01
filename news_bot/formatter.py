"""Render scraped articles into the structured multi-AI document format."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .diff_utils import format_side_by_side_diff


def _clean_text(value: str | None) -> str:
    """Return stripped text or empty string when missing."""
    return value.strip() if value and value.strip() else ""


def _format_owners_block(article: dict[str, Any]) -> str:
    """Format corporate owners, funding, and key people; blank if none exist."""
    owners = [o for o in article.get("owners", []) if o]
    key_people = [p for p in article.get("key_people", []) if p]

    lines: list[str] = []
    if owners:
        lines.append(f"Owners / Funding: {', '.join(owners)}")
    if key_people:
        lines.append(f"Key People: {', '.join(key_people)}")
    return "\n".join(lines)


def _format_revisions_block(article: dict[str, Any]) -> str:
    """Format side-by-side Old vs. New diffs when silent edits were detected."""
    revisions = article.get("revisions") or []
    if not revisions:
        return ""

    rendered: list[str] = []
    for rev in revisions:
        src = rev.get("comparison_source", "revision")
        ts = rev.get("old_timestamp") or "unknown"
        old_label = f"OLD ({src} @ {ts})"
        new_label = "NEW (current)"
        rendered.append(
            format_side_by_side_diff(
                old_label=old_label,
                new_label=new_label,
                old_title=rev.get("old_title", ""),
                new_title=rev.get("new_title", ""),
                sentence_changes=rev.get("changes", []),
                removed_links=rev.get("removed_links", []),
                added_links=rev.get("added_links", []),
            )
        )
    return "\n\n".join(rendered)


def format_article_block(article: dict[str, Any]) -> str:
    """Format a single article into the user's structured document block.

    Empty fields (such as unpopulated AI outputs) are intentionally left blank.
    """
    site = _clean_text(article.get("outlet_name"))
    wing = _clean_text(article.get("leaning"))
    country = _clean_text(article.get("country"))
    published = _clean_text(article.get("published_at") or article.get("scraped_at"))
    url = _clean_text(article.get("url"))
    title = _clean_text(article.get("title"))
    body = _clean_text(article.get("raw_text"))

    revisions_block = _format_revisions_block(article)
    ai1 = _clean_text(article.get("ai1_output"))
    ai2 = _clean_text(article.get("ai2_output"))
    extra_ai: dict[str, str] = article.get("extra_ai_outputs") or {}
    corpos = _format_owners_block(article)
    people_bg = _clean_text(article.get("people_background"))

    news_block_parts = []
    if title:
        news_block_parts.append(f"Title: {title}")
    if published or url:
        meta_parts = [p for p in (f"Published: {published}" if published else "", f"URL: {url}" if url else "") if p]
        news_block_parts.append(" | ".join(meta_parts))
    if body:
        news_block_parts.append("")
        news_block_parts.append(body)
    news_block = "\n".join(news_block_parts)

    lines = [
        "=" * 80,
        f"[site]: {site} | [which winged]: {wing} | [country]: {country}",
        "[entire news block]:",
        news_block,
        "",
        "[revisions / silent edits (old vs new)]:",
        revisions_block,
        "",
        "[ai1 output]:",
        ai1,
        "",
        "[ai2 output]:",
        ai2,
    ]

    for slot_name, slot_value in extra_ai.items():
        lines.extend(["", f"[{slot_name}]:", _clean_text(slot_value)])

    lines.extend(
        [
            ".",
            ".",
            ".",
            ".",
            "[corpos behind the websites, owners, funding people, etc]:",
            corpos,
            "",
            "[names mentioned in news and background of the people]:",
            people_bg,
            "=" * 80,
        ]
    )

    return "\n".join(lines)


def render_formatted_document(articles: list[dict[str, Any]]) -> str:
    """Render a full document containing all provided articles, newest first."""
    updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    header = [
        f"NEWS SCRAPER FORMATTED REPORT (Updated: {updated_at})",
        f"Total articles: {len(articles)}",
        "",
    ]

    blocks = [format_article_block(article) for article in articles]
    return "\n".join(header) + "\n\n".join(blocks) + ("\n" if blocks else "")


def write_formatted_document(articles: list[dict[str, Any]], output_path: Path | str) -> Path:
    """Render and write the formatted news document to disk."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_formatted_document(articles), encoding="utf-8")
    return path
