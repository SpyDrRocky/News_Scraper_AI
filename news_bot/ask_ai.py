"""Bring-Your-Own-AI terminal runner for querying scraped data or text files via Ollama."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

from .db import NewsDatabase
from .diff_utils import format_side_by_side_diff
from .text_utils import matches_keywords

# Predefined defaults (easy to inspect, override via CLI flags, or edit directly).
DEFAULT_OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
DEFAULT_MIN_CTX = 4096
DEFAULT_RESPONSE_RESERVE = 4096
DEFAULT_MAX_CTX = 131072
DEFAULT_TEMPERATURE = 0.6
DEFAULT_TOP_P = 0.95
DEFAULT_TOP_K = 20

DEFAULT_SYSTEM_PROMPT = (
    "You are an objective news and editorial analysis assistant. "
    "Base your claims strictly on the provided text, metadata, and diffs. "
    "Quote exact sentence/diff IDs (e.g., [DOC-1-S2], [DOC-1-WB-OLD-1]) and verbatim text "
    "or URLs whenever citing evidence, and clearly separate verified facts from hypotheses."
)


def estimate_context_window(
    prompt_text: str,
    min_ctx: int = DEFAULT_MIN_CTX,
    response_reserve: int = DEFAULT_RESPONSE_RESERVE,
    max_ctx: int = DEFAULT_MAX_CTX,
) -> int:
    """Compute a context window large enough to hold the entire input plus reply headroom.

    Uses a conservative ~3 chars/token estimate so dense URLs and [DOC-...] IDs are not cut off.
    Rounds up to the nearest 1024-token boundary and clamps to [min_ctx, max_ctx].
    """
    estimated_input_tokens = math.ceil(len(prompt_text) / 3)
    needed = estimated_input_tokens + response_reserve
    rounded = ((needed + 1023) // 1024) * 1024
    return max(min_ctx, min(rounded, max_ctx))


def format_article_for_prompt(
    article: dict[str, Any],
    include_diffs: bool = True,
) -> str:
    """Format one database article (with metadata, [DOC-x-Sy] sentences, and diffs)."""
    lines = [
        f"=== ARTICLE #{article['id']} ===",
        f"Outlet: {article['outlet_name']} | Country: {article['country']} | Wing/Leaning: {article['leaning']}",
        f"Owners/Funding: {', '.join(article.get('owners') or []) or 'Unknown'}",
        f"Key People: {', '.join(article.get('key_people') or []) or 'Unknown'}",
        f"Title: {article['title']}",
        f"Published: {article.get('published_at') or article.get('scraped_at')} | URL: {article['url']}",
        "",
        "Indexed Sentences:",
    ]
    for sent in article.get("sentences", []):
        lines.append(f"[{sent['citation_id']}] {sent['text']}")

    if include_diffs and article.get("revisions"):
        lines.extend(["", "Detected Revisions / Silent Edits (Old vs New):"])
        for rev in article["revisions"]:
            lines.append(
                format_side_by_side_diff(
                    old_label=f"OLD ({rev['comparison_source']} @ {rev.get('old_timestamp') or 'unknown'})",
                    new_label="NEW (current)",
                    old_title=rev.get("old_title", ""),
                    new_title=rev.get("new_title", ""),
                    sentence_changes=rev.get("changes", []),
                    removed_links=rev.get("removed_links", []),
                    added_links=rev.get("added_links", []),
                )
            )

    return "\n".join(lines)


def build_data_slice(
    db: NewsDatabase | None = None,
    article_ids: list[int] | None = None,
    outlet_id: str | None = None,
    country: str | None = None,
    source_type: str | None = None,
    keywords: list[str] | None = None,
    limit: int | None = 10,
    include_diffs: bool = False,
    data_file: Path | str | None = None,
) -> tuple[str, list[int]]:
    """Collect a text slice from a file and/or filtered SQLite articles.

    Returns (combined_data_text, matched_article_ids).
    """
    sections: list[str] = []
    matched_ids: list[int] = []

    if data_file is not None:
        path = Path(data_file)
        file_text = path.read_text(encoding="utf-8")
        sections.append(f"=== FILE DATA: {path.name} ===\n{file_text}")

    use_db = db is not None and (
        data_file is None
        or any(
            x is not None
            for x in (article_ids, outlet_id, country, source_type, keywords)
        )
        or include_diffs
    )
    if use_db and db is not None:
        fetch_limit = None if (article_ids or keywords) else limit
        rows = db.list_articles(
            limit=fetch_limit,
            outlet_id=outlet_id,
            source_type=source_type,
            country=country,
        )

        wanted_ids = set(article_ids) if article_ids else None
        selected: list[dict[str, Any]] = []
        for art in rows:
            if wanted_ids is not None and art["id"] not in wanted_ids:
                continue
            if keywords and not matches_keywords(f"{art['title']}\n{art['raw_text']}", keywords):
                continue
            selected.append(art)
            if limit is not None and not wanted_ids and len(selected) >= limit:
                break

        for art in selected:
            matched_ids.append(int(art["id"]))
            sections.append(format_article_for_prompt(art, include_diffs=include_diffs))

    return "\n\n".join(sections).strip(), matched_ids


def ask_ollama(
    model: str,
    messages: list[dict[str, str]],
    host: str = DEFAULT_OLLAMA_HOST,
    num_ctx: int | None = None,
    think: bool = True,
    temperature: float = DEFAULT_TEMPERATURE,
    top_p: float = DEFAULT_TOP_P,
    top_k: int = DEFAULT_TOP_K,
    timeout_seconds: int = 900,
    stream: bool = True,
    stream_fn: Callable[[str, str], None] | None = None,
    opener_fn: Callable[..., Any] = urlopen,
) -> tuple[str, str, dict[str, Any]]:
    """Send a chat request to Ollama, auto-sizing `num_ctx` to fit the full input when None.

    `stream_fn(kind, text)` receives `("thinking", chunk)` or `("content", chunk)`.
    Returns (thinking_text, content_text, response_metadata).
    """
    combined_chars = "\n".join(m.get("content", "") for m in messages)
    resolved_ctx = (
        num_ctx
        if num_ctx is not None
        else estimate_context_window(combined_chars)
    )

    payload: dict[str, Any] = {
        "model": model,
        "stream": stream,
        "think": think,
        "options": {
            "num_ctx": resolved_ctx,
            "temperature": temperature,
            "top_p": top_p,
            "top_k": top_k,
        },
        "messages": messages,
    }

    req = Request(
        f"{host.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    thinking_parts: list[str] = []
    content_parts: list[str] = []
    final_meta: dict[str, Any] = {"resolved_num_ctx": resolved_ctx}

    try:
        with opener_fn(req, timeout=timeout_seconds) as resp:
            if not stream:
                data = json.loads(resp.read().decode("utf-8"))
                msg = data.get("message", {})
                t_text = msg.get("thinking", "")
                c_text = msg.get("content", "")
                final_meta.update(data)
                return t_text, c_text, final_meta

            for raw_line in resp:
                if not raw_line.strip():
                    continue
                chunk = json.loads(raw_line.decode("utf-8"))
                msg = chunk.get("message", {})

                t_part = msg.get("thinking", "")
                if t_part:
                    thinking_parts.append(t_part)
                    if stream_fn is not None:
                        stream_fn("thinking", t_part)

                c_part = msg.get("content", "")
                if c_part:
                    content_parts.append(c_part)
                    if stream_fn is not None:
                        stream_fn("content", c_part)

                if chunk.get("done"):
                    final_meta.update(chunk)
    except URLError as exc:
        raise RuntimeError(
            f"Could not connect to Ollama at {host}. Make sure Ollama is running (`ollama serve`)."
        ) from exc

    return "".join(thinking_parts), "".join(content_parts), final_meta


def build_default_output_path(
    model: str,
    timestamp_iso: str,
    base_dir: Path | None = None,
) -> Path:
    """Create `<cwd>/outputs/` and return a timestamped `.txt` output file path."""
    out_dir = (base_dir if base_dir is not None else Path.cwd()) / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_ts = re.sub(r"[^0-9T]+", "", timestamp_iso)[:15] or "run"
    short_model = model.split("/")[-1].split(":")[0]
    safe_model = re.sub(r"[^A-Za-z0-9._-]+", "_", short_model)[:40] or "model"
    return out_dir / f"ask_{safe_ts}_{safe_model}.txt"


def save_ask_output(
    output_path: Path,
    model: str,
    prompt_text: str,
    matched_ids: list[int],
    resolved_ctx: int,
    thinking_text: str,
    response_text: str,
    meta: dict[str, Any] | None = None,
    append_followup: bool = False,
) -> Path:
    """Write or append an `ask` run's response to a `.txt` file, ensuring parent folder exists."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    meta = meta or {}

    if not append_followup:
        sections = [
            f"MODEL: {model}",
            f"ARTICLES: {matched_ids if matched_ids else 'file/custom'}",
            f"NUM_CTX: {resolved_ctx}",
            f"PROMPT_TOKENS: {meta.get('prompt_eval_count')} | OUTPUT_TOKENS: {meta.get('eval_count')}",
            "",
            "=== PROMPT ===",
            prompt_text.strip(),
            "",
        ]
        if thinking_text.strip():
            sections.extend(["=== THINKING ===", thinking_text.strip(), ""])
        sections.extend(["=== RESPONSE ===", response_text.strip(), ""])
        output_path.write_text("\n".join(sections), encoding="utf-8")
    else:
        sections = [
            "",
            "-" * 60,
            "=== FOLLOW-UP PROMPT ===",
            prompt_text.strip(),
            "",
        ]
        if thinking_text.strip():
            sections.extend(["=== THINKING ===", thinking_text.strip(), ""])
        sections.extend(["=== RESPONSE ===", response_text.strip(), ""])
        with output_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(sections))

    return output_path
