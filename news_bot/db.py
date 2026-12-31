"""SQLite persistence and sentence citation indexing for scraped news."""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import DEFAULT_DB_PATH, OutletConfig, ScrapedArticle
from .text_utils import split_sentences


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_ARTICLE_MIGRATIONS = (
    ("ai1_output", "TEXT"),
    ("ai2_output", "TEXT"),
    ("extra_ai_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("people_background", "TEXT"),
)


class NewsDatabase:
    """Manages outlets, scraped articles, AI slots, and citation-indexed sentences."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create tables and indexes if needed, and migrate missing AI columns."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS outlets (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    country TEXT NOT NULL,
                    leaning TEXT NOT NULL,
                    owners_json TEXT NOT NULL,
                    key_people_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    outlet_id TEXT NOT NULL REFERENCES outlets(id),
                    url TEXT NOT NULL UNIQUE,
                    canonical_url TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    wayback_timestamp TEXT,
                    title TEXT NOT NULL,
                    author TEXT,
                    published_at TEXT,
                    scraped_at TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    media_urls_json TEXT NOT NULL,
                    query_tag TEXT,
                    ai1_output TEXT,
                    ai2_output TEXT,
                    extra_ai_json TEXT NOT NULL DEFAULT '{}',
                    people_background TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_articles_outlet_id
                    ON articles(outlet_id);
                CREATE INDEX IF NOT EXISTS idx_articles_canonical_url
                    ON articles(canonical_url);

                CREATE TABLE IF NOT EXISTS sentences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                    sentence_index INTEGER NOT NULL,
                    citation_id TEXT NOT NULL UNIQUE,
                    text TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sentences_article_id
                    ON sentences(article_id);
                """
            )

            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(articles);").fetchall()
            }
            for col_name, col_def in _ARTICLE_MIGRATIONS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE articles ADD COLUMN {col_name} {col_def};")

    def upsert_outlet(self, outlet: OutletConfig) -> None:
        """Insert or update outlet metadata (country, leaning, owners, key people)."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO outlets (
                    id, name, domain, country, leaning,
                    owners_json, key_people_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    domain = excluded.domain,
                    country = excluded.country,
                    leaning = excluded.leaning,
                    owners_json = excluded.owners_json,
                    key_people_json = excluded.key_people_json,
                    updated_at = excluded.updated_at
                """,
                (
                    outlet.id,
                    outlet.name,
                    outlet.domain,
                    outlet.country,
                    outlet.leaning,
                    json.dumps(outlet.owners),
                    json.dumps(outlet.key_people),
                    _utc_now_iso(),
                ),
            )

    def article_exists(self, url: str) -> bool:
        """Return True if an exact or canonical URL has already been scraped."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM articles WHERE url = ? OR canonical_url = ? LIMIT 1",
                (url, url),
            ).fetchone()
            return row is not None

    def save_article(self, article: ScrapedArticle) -> int | None:
        """Persist an article and index its sentences with [DOC-<id>-S<n>] citation IDs.

        Returns the new article ID, or None if the URL already exists.
        """
        if self.article_exists(article.url) or self.article_exists(article.canonical_url):
            return None

        sentences = split_sentences(article.raw_text)
        scraped_at = _utc_now_iso()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO articles (
                    outlet_id, url, canonical_url, source_type, wayback_timestamp,
                    title, author, published_at, scraped_at,
                    raw_text, media_urls_json, query_tag,
                    ai1_output, ai2_output, extra_ai_json, people_background
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    article.outlet_id,
                    article.url,
                    article.canonical_url,
                    article.source_type,
                    article.wayback_timestamp,
                    article.title,
                    article.author,
                    article.published_at,
                    scraped_at,
                    article.raw_text,
                    json.dumps(article.media_urls),
                    article.query_tag,
                    article.ai1_output,
                    article.ai2_output,
                    json.dumps(article.extra_ai_outputs),
                    article.people_background,
                ),
            )
            article_id = int(cursor.lastrowid)

            sentence_rows = [
                (
                    article_id,
                    idx,
                    f"DOC-{article_id}-S{idx}",
                    sentence,
                )
                for idx, sentence in enumerate(sentences, start=1)
            ]
            if sentence_rows:
                conn.executemany(
                    """
                    INSERT INTO sentences (article_id, sentence_index, citation_id, text)
                    VALUES (?, ?, ?, ?)
                    """,
                    sentence_rows,
                )

        return article_id

    def update_ai_fields(
        self,
        article_id: int,
        ai1_output: str | None = None,
        ai2_output: str | None = None,
        extra_ai_outputs: dict[str, str] | None = None,
        people_background: str | None = None,
    ) -> None:
        """Update AI analysis slots for an existing article without overwriting unset fields."""
        updates: list[str] = []
        params: list[Any] = []

        if ai1_output is not None:
            updates.append("ai1_output = ?")
            params.append(ai1_output)
        if ai2_output is not None:
            updates.append("ai2_output = ?")
            params.append(ai2_output)
        if extra_ai_outputs is not None:
            updates.append("extra_ai_json = ?")
            params.append(json.dumps(extra_ai_outputs))
        if people_background is not None:
            updates.append("people_background = ?")
            params.append(people_background)

        if not updates:
            return

        params.append(article_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE articles SET {', '.join(updates)} WHERE id = ?",
                params,
            )

    def list_articles(
        self,
        limit: int | None = 20,
        outlet_id: str | None = None,
        source_type: str | None = None,
        country: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return stored articles joined with outlet metadata, newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if outlet_id:
            clauses.append("a.outlet_id = ?")
            params.append(outlet_id)
        if source_type:
            clauses.append("a.source_type = ?")
            params.append(source_type)
        if country:
            clauses.append("LOWER(o.country) = LOWER(?)")
            params.append(country)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT ?"
            params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    a.id, a.outlet_id, o.name AS outlet_name, o.country, o.leaning,
                    o.owners_json, o.key_people_json,
                    a.url, a.canonical_url, a.source_type, a.wayback_timestamp,
                    a.title, a.author, a.published_at, a.scraped_at,
                    a.raw_text, a.media_urls_json, a.query_tag,
                    a.ai1_output, a.ai2_output, a.extra_ai_json, a.people_background
                FROM articles a
                JOIN outlets o ON o.id = a.outlet_id
                {where_sql}
                ORDER BY COALESCE(a.published_at, a.scraped_at) DESC, a.id DESC
                {limit_sql}
                """,
                params,
            ).fetchall()

            results: list[dict[str, Any]] = []
            for row in rows:
                sent_rows = conn.execute(
                    """
                    SELECT sentence_index, citation_id, text
                    FROM sentences
                    WHERE article_id = ?
                    ORDER BY sentence_index ASC
                    """,
                    (row["id"],),
                ).fetchall()

                results.append(
                    {
                        "id": row["id"],
                        "outlet_id": row["outlet_id"],
                        "outlet_name": row["outlet_name"],
                        "country": row["country"],
                        "leaning": row["leaning"],
                        "owners": json.loads(row["owners_json"]),
                        "key_people": json.loads(row["key_people_json"]),
                        "url": row["url"],
                        "canonical_url": row["canonical_url"],
                        "source_type": row["source_type"],
                        "wayback_timestamp": row["wayback_timestamp"],
                        "title": row["title"],
                        "author": row["author"],
                        "published_at": row["published_at"],
                        "scraped_at": row["scraped_at"],
                        "raw_text": row["raw_text"],
                        "media_urls": json.loads(row["media_urls_json"]),
                        "query_tag": row["query_tag"],
                        "ai1_output": row["ai1_output"],
                        "ai2_output": row["ai2_output"],
                        "extra_ai_outputs": json.loads(row["extra_ai_json"] or "{}"),
                        "people_background": row["people_background"],
                        "sentences": [
                            {
                                "index": s["sentence_index"],
                                "citation_id": s["citation_id"],
                                "text": s["text"],
                            }
                            for s in sent_rows
                        ],
                    }
                )

            return results
