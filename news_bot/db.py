"""SQLite persistence and sentence citation indexing for scraped news."""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .config import DEFAULT_DB_PATH, OutletConfig, ScrapedArticle
from .text_utils import split_sentences


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_run_id() -> str:
    """Return a unique sortable identifier for a scrape batch."""
    return f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:6]}"


_ARTICLE_MIGRATIONS = (
    ("run_id", "TEXT"),
    ("links_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("ai1_output", "TEXT"),
    ("ai2_output", "TEXT"),
    ("extra_ai_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("people_background", "TEXT"),
)

_OUTLET_MIGRATIONS = (
    ("last_scraped_at", "TEXT"),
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
                    updated_at TEXT NOT NULL,
                    last_scraped_at TEXT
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
                    links_json TEXT NOT NULL DEFAULT '[]',
                    query_tag TEXT,
                    run_id TEXT,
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

                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                    comparison_source TEXT NOT NULL,
                    old_timestamp TEXT,
                    old_url TEXT NOT NULL,
                    new_url TEXT NOT NULL,
                    old_title TEXT NOT NULL,
                    new_title TEXT NOT NULL,
                    old_text TEXT NOT NULL,
                    new_text TEXT NOT NULL,
                    old_links_json TEXT NOT NULL,
                    new_links_json TEXT NOT NULL,
                    changes_json TEXT NOT NULL,
                    removed_links_json TEXT NOT NULL,
                    added_links_json TEXT NOT NULL,
                    checked_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_revisions_article_id
                    ON revisions(article_id);

                CREATE TABLE IF NOT EXISTS scrape_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL UNIQUE,
                    command TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    window_start TEXT NOT NULL,
                    window_end TEXT,
                    status TEXT NOT NULL,
                    saved_count INTEGER NOT NULL DEFAULT 0,
                    outlet_filter TEXT
                );
                """
            )

            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(articles);").fetchall()
            }
            for col_name, col_def in _ARTICLE_MIGRATIONS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE articles ADD COLUMN {col_name} {col_def};")

            outlet_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(outlets);").fetchall()
            }
            for col_name, col_def in _OUTLET_MIGRATIONS:
                if col_name not in outlet_cols:
                    conn.execute(f"ALTER TABLE outlets ADD COLUMN {col_name} {col_def};")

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
                    raw_text, media_urls_json, links_json, query_tag, run_id,
                    ai1_output, ai2_output, extra_ai_json, people_background
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json.dumps(article.article_links),
                    article.query_tag,
                    article.run_id,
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

    def clear_latest_data(self) -> tuple[int, str | None]:
        """Delete articles (and cascaded sentences) from the most recent scrape run.

        Falls back to deleting the newest article row if legacy rows lack a run_id.
        Returns (deleted_count, deleted_run_id).
        """
        with self._connect() as conn:
            latest = conn.execute(
                "SELECT id, run_id FROM articles ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if latest is None:
                return 0, None

            run_id = latest["run_id"]
            if run_id:
                cur = conn.execute("DELETE FROM articles WHERE run_id = ?", (run_id,))
                conn.execute("DELETE FROM scrape_runs WHERE run_id = ?", (run_id,))
                return int(cur.rowcount), str(run_id)

            cur = conn.execute("DELETE FROM articles WHERE id = ?", (latest["id"],))
            return int(cur.rowcount), None

    def clear_all_data(self) -> int:
        """Delete all scraped articles, sentences, revisions, and outlets."""
        with self._connect() as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM articles").fetchone()
            deleted = int(count_row["cnt"]) if count_row else 0
            conn.execute("DELETE FROM revisions;")
            conn.execute("DELETE FROM sentences;")
            conn.execute("DELETE FROM articles;")
            conn.execute("DELETE FROM scrape_runs;")
            conn.execute("DELETE FROM outlets;")
            has_seq = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
            if has_seq:
                conn.execute(
                    "DELETE FROM sqlite_sequence WHERE name IN ('articles', 'sentences', 'revisions', 'scrape_runs');"
                )
            return deleted

    def get_outlet_last_scraped(self, outlet_id: str) -> str | None:
        """Return the ISO-8601 timestamp when `outlet_id` last finished a scrape, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_scraped_at FROM outlets WHERE id = ?",
                (outlet_id,),
            ).fetchone()
            if row is None:
                return None
            return row["last_scraped_at"]

    def set_outlet_last_scraped(self, outlet_id: str, finished_at_iso: str) -> None:
        """Record the exact completion timestamp for an outlet."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE outlets SET last_scraped_at = ? WHERE id = ?",
                (finished_at_iso, outlet_id),
            )

    def start_scrape_run(
        self,
        run_id: str,
        command: str,
        started_at: str,
        window_start: str,
        outlet_filter: str | None = None,
    ) -> None:
        """Record the start of a scrape batch."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scrape_runs (
                    run_id, command, started_at, window_start, status, outlet_filter
                )
                VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (run_id, command, started_at, window_start, outlet_filter),
            )

    def finish_scrape_run(
        self,
        run_id: str,
        finished_at: str,
        window_end: str,
        status: str,
        saved_count: int,
    ) -> None:
        """Finalize a scrape batch with its exact completion timestamp and count."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE scrape_runs
                SET finished_at = ?, window_end = ?, status = ?, saved_count = ?
                WHERE run_id = ?
                """,
                (finished_at, window_end, status, saved_count, run_id),
            )

    def get_last_completed_run(self) -> dict[str, Any] | None:
        """Return metadata for the most recent completed scrape run, if any."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM scrape_runs
                WHERE status = 'completed'
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row is not None else None

    def save_revision(
        self,
        article_id: int,
        comparison_source: str,
        old_timestamp: str | None,
        old_url: str,
        new_url: str,
        old_title: str,
        new_title: str,
        old_text: str,
        new_text: str,
        old_links: list[str],
        new_links: list[str],
        changes: list[dict[str, Any]],
        removed_links: list[str],
        added_links: list[str],
    ) -> int | None:
        """Store a detected text/title/link revision unless identical to the previous check."""
        if (
            old_title.strip() == new_title.strip()
            and not changes
            and not removed_links
            and not added_links
        ):
            return None

        with self._connect() as conn:
            prev = conn.execute(
                """
                SELECT old_title, new_title, old_text, new_text, new_links_json
                FROM revisions
                WHERE article_id = ? AND comparison_source = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (article_id, comparison_source),
            ).fetchone()
            if prev is not None and (
                prev["old_title"] == old_title
                and prev["new_title"] == new_title
                and prev["old_text"] == old_text
                and prev["new_text"] == new_text
                and json.loads(prev["new_links_json"]) == new_links
            ):
                return None

            cursor = conn.execute(
                """
                INSERT INTO revisions (
                    article_id, comparison_source, old_timestamp,
                    old_url, new_url, old_title, new_title,
                    old_text, new_text, old_links_json, new_links_json,
                    changes_json, removed_links_json, added_links_json, checked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    article_id,
                    comparison_source,
                    old_timestamp,
                    old_url,
                    new_url,
                    old_title,
                    new_title,
                    old_text,
                    new_text,
                    json.dumps(old_links),
                    json.dumps(new_links),
                    json.dumps(changes),
                    json.dumps(removed_links),
                    json.dumps(added_links),
                    _utc_now_iso(),
                ),
            )
            return int(cursor.lastrowid)

    def list_revisions(
        self,
        article_id: int | None = None,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        """Return stored revision diffs joined with outlet/article info."""
        clauses: list[str] = []
        params: list[Any] = []
        if article_id is not None:
            clauses.append("r.article_id = ?")
            params.append(article_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT ?"
            params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    r.*, a.outlet_id, o.name AS outlet_name
                FROM revisions r
                JOIN articles a ON a.id = r.article_id
                JOIN outlets o ON o.id = a.outlet_id
                {where_sql}
                ORDER BY r.id DESC
                {limit_sql}
                """,
                params,
            ).fetchall()

            return [
                {
                    "id": row["id"],
                    "article_id": row["article_id"],
                    "outlet_id": row["outlet_id"],
                    "outlet_name": row["outlet_name"],
                    "comparison_source": row["comparison_source"],
                    "old_timestamp": row["old_timestamp"],
                    "old_url": row["old_url"],
                    "new_url": row["new_url"],
                    "old_title": row["old_title"],
                    "new_title": row["new_title"],
                    "old_text": row["old_text"],
                    "new_text": row["new_text"],
                    "old_links": json.loads(row["old_links_json"]),
                    "new_links": json.loads(row["new_links_json"]),
                    "changes": json.loads(row["changes_json"]),
                    "removed_links": json.loads(row["removed_links_json"]),
                    "added_links": json.loads(row["added_links_json"]),
                    "checked_at": row["checked_at"],
                }
                for row in rows
            ]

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
                    a.raw_text, a.media_urls_json, a.links_json, a.query_tag,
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

                rev_rows = conn.execute(
                    """
                    SELECT *
                    FROM revisions
                    WHERE article_id = ?
                    ORDER BY id DESC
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
                        "article_links": json.loads(row["links_json"] or "[]"),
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
                        "revisions": [
                            {
                                "id": r["id"],
                                "comparison_source": r["comparison_source"],
                                "old_timestamp": r["old_timestamp"],
                                "old_url": r["old_url"],
                                "new_url": r["new_url"],
                                "old_title": r["old_title"],
                                "new_title": r["new_title"],
                                "old_text": r["old_text"],
                                "new_text": r["new_text"],
                                "changes": json.loads(r["changes_json"]),
                                "removed_links": json.loads(r["removed_links_json"]),
                                "added_links": json.loads(r["added_links_json"]),
                                "checked_at": r["checked_at"],
                            }
                            for r in rev_rows
                        ],
                    }
                )

            return results
