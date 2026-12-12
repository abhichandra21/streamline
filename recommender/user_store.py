"""SQLite user store for watchlist, ratings, and manual archive entries."""

import json as _json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("recommender.user_store")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS saved_titles (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    content_type     TEXT NOT NULL CHECK (content_type IN ('tv', 'movie')),
    tmdb_id          INTEGER,
    status           TEXT NOT NULL CHECK (status IN ('watchlist', 'dismissed')),
    saved_at         TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    source_query     TEXT
);

CREATE TABLE IF NOT EXISTS title_ratings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    content_type     TEXT NOT NULL CHECK (content_type IN ('tv', 'movie')),
    tmdb_id          INTEGER,
    rating           TEXT NOT NULL CHECK (rating IN ('more', 'neutral', 'less')),
    rated_at         TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manual_archive_entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    content_type     TEXT NOT NULL CHECK (content_type IN ('tv', 'movie')),
    tmdb_id          INTEGER,
    watched_at       TEXT NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('web', 'cli', 'feedback_migration'))
);

CREATE TABLE IF NOT EXISTS show_tracking (
    tmdb_id               INTEGER PRIMARY KEY,
    title                 TEXT NOT NULL,
    state                 TEXT NOT NULL CHECK (state IN ('following', 'ignored')),
    tracking_from_season  INTEGER,
    caught_up_season      INTEGER,
    caught_up_episode     INTEGER,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    CHECK (tracking_from_season IS NULL OR tracking_from_season > 0),
    CHECK (
        (caught_up_season IS NULL AND caught_up_episode IS NULL)
        OR (caught_up_season > 0 AND caught_up_episode > 0)
    )
);

CREATE TABLE IF NOT EXISTS user_store_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS arr_sends (
    content_type TEXT NOT NULL CHECK (content_type IN ('tv', 'movie')),
    tmdb_id      INTEGER NOT NULL,
    service      TEXT NOT NULL CHECK (service IN ('radarr', 'sonarr')),
    result       TEXT NOT NULL CHECK (result IN ('sent', 'exists')),
    open_url     TEXT NOT NULL,
    sent_at      TEXT NOT NULL,
    PRIMARY KEY (content_type, tmdb_id)
);
"""

_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS saved_titles_tmdb_unique
ON saved_titles (content_type, tmdb_id)
WHERE tmdb_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS saved_titles_title_unique
ON saved_titles (content_type, normalized_title)
WHERE tmdb_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS title_ratings_tmdb_unique
ON title_ratings (content_type, tmdb_id)
WHERE tmdb_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS title_ratings_title_unique
ON title_ratings (content_type, normalized_title)
WHERE tmdb_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS manual_archive_tmdb_unique
ON manual_archive_entries (content_type, tmdb_id)
WHERE tmdb_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS manual_archive_title_unique
ON manual_archive_entries (content_type, normalized_title)
WHERE tmdb_id IS NULL;
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _normalize(title: str) -> str:
    """Lowercase, strip parenthetical suffixes. Same rule as watch_index._normalize."""
    title = title.lower()
    title = re.sub(r'\s*\([^)]*\)', '', title)
    return title.strip()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reconcile_identity(conn: sqlite3.Connection, table: str, title: str,
                        content_type: str, tmdb_id: int | None) -> None:
    """Promote a NULL-tmdb row to a concrete tmdb_id before upsert."""
    if tmdb_id is None:
        return
    norm = _normalize(title)
    row = conn.execute(
        f"SELECT id, tmdb_id FROM {table} "
        "WHERE normalized_title = ? AND content_type = ? "
        "ORDER BY tmdb_id IS NOT NULL DESC, id ASC LIMIT 1",
        (norm, content_type),
    ).fetchone()
    if row and row[1] is None:
        conn.execute(
            f"UPDATE {table} SET title = ?, normalized_title = ?, tmdb_id = ? WHERE id = ?",
            (title, norm, tmdb_id, row[0]),
        )


def resolve_rating_content_type(db_path: str, title: str,
                                tmdb_id: int | None = None) -> str:
    """Infer legacy rating/addition content_type or raise a clear error."""
    from recommender.event_store import load_events

    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        if tmdb_id is not None:
            for table in ("saved_titles", "title_ratings", "manual_archive_entries"):
                row = conn.execute(
                    f"SELECT content_type FROM {table} WHERE tmdb_id = ? LIMIT 1",
                    (tmdb_id,),
                ).fetchone()
                if row:
                    return row[0]

        for table in ("saved_titles", "title_ratings", "manual_archive_entries"):
            rows = conn.execute(
                f"SELECT DISTINCT content_type FROM {table} WHERE normalized_title = ?",
                (norm,),
            ).fetchall()
            if len(rows) == 1:
                return rows[0][0]

        try:
            events = load_events(db_path)
        except sqlite3.OperationalError:
            events = []
        event_matches = {
            event.content_type
            for event in events
            if _normalize(event.series_name if event.content_type == "tv" else event.title) == norm
        }
        if len(event_matches) == 1:
            return event_matches.pop()
    finally:
        conn.close()

    raise ValueError(
        f"Could not infer content type for {title!r}. "
        "Use an explicit tv/movie type or migrate matching watch history first."
    )


def _migrate_rating_vocabulary(conn) -> bool:
    """Move title_ratings from liked/disliked to more/neutral/less.

    The old CHECK constraint permits only the two old words, and SQLite cannot
    alter a CHECK in place, so the table is rebuilt. Existing rows carry over:
    liked becomes more, disliked becomes less. Nothing is discarded.

    Idempotent -- it inspects the stored CHECK and returns immediately once the
    table already allows the new vocabulary.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'title_ratings'"
    ).fetchone()
    if row is None or "'liked'" not in (row["sql"] or ""):
        return False

    with conn:
        conn.execute("ALTER TABLE title_ratings RENAME TO title_ratings_old")
        # Recreate from the current schema, then drop the stale indexes that
        # followed the old table under its new name.
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO title_ratings "
            "(id, title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
            "SELECT id, title, normalized_title, content_type, tmdb_id, "
            "       CASE rating WHEN 'liked' THEN ? WHEN 'disliked' THEN ? ELSE rating END, "
            "       rated_at, updated_at "
            "FROM title_ratings_old",
            (RATING_MORE, RATING_LESS),
        )
        conn.execute("DROP TABLE title_ratings_old")
        conn.executescript(_INDEXES)
    return True


def init_db(db_path: str) -> None:
    """Create tables and indexes if not present, and migrate older stores."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    try:
        conn.executescript(_SCHEMA)
        conn.executescript(_INDEXES)
        _migrate_rating_vocabulary(conn)
        _add_saved_source_query(conn)
    finally:
        conn.close()


def _add_saved_source_query(conn) -> None:
    """Stores made before saves recorded their search get the empty column."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(saved_titles)")}
    if "source_query" not in columns:
        conn.execute("ALTER TABLE saved_titles ADD COLUMN source_query TEXT")
        conn.commit()


def save_title(db_path: str, title: str, content_type: str,
               tmdb_id: int | None = None, status: str = "watchlist",
               source_query: str | None = None) -> None:
    """Upsert a title into saved_titles. If dismissed, re-saving sets status to watchlist.

    source_query is the search the title was saved from; a save without one keeps the old one.
    """
    now = _now_iso()
    source_query = (source_query or "").strip() or None
    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        with conn:
            _reconcile_identity(conn, "saved_titles", title, content_type, tmdb_id)
            if tmdb_id is not None:
                conn.execute(
                    "INSERT INTO saved_titles "
                    "(title, normalized_title, content_type, tmdb_id, status, saved_at, updated_at, "
                    "source_query) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                    "DO UPDATE SET title=excluded.title, normalized_title=excluded.normalized_title, "
                    "status=excluded.status, updated_at=excluded.updated_at, "
                    "source_query=COALESCE(excluded.source_query, saved_titles.source_query)",
                    (title, norm, content_type, tmdb_id, status, now, now, source_query),
                )
            else:
                conn.execute(
                    "INSERT INTO saved_titles "
                    "(title, normalized_title, content_type, tmdb_id, status, saved_at, updated_at, "
                    "source_query) VALUES (?, ?, ?, NULL, ?, ?, ?, ?) "
                    "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                    "DO UPDATE SET title=excluded.title, status=excluded.status, "
                    "updated_at=excluded.updated_at, "
                    "source_query=COALESCE(excluded.source_query, saved_titles.source_query)",
                    (title, norm, content_type, status, now, now, source_query),
                )
    finally:
        conn.close()


def dismiss_title(db_path: str, title: str, content_type: str,
                  tmdb_id: int | None = None) -> None:
    """Upsert a title as dismissed."""
    save_title(db_path, title, content_type, tmdb_id=tmdb_id, status="dismissed")


def remove_saved_title(db_path: str, title: str, content_type: str,
                       tmdb_id: int | None = None) -> None:
    """Delete a saved_titles row (watchlist only) using TMDB-first matching."""
    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        with conn:
            if tmdb_id is not None:
                conn.execute(
                    "DELETE FROM saved_titles "
                    "WHERE content_type = ? AND tmdb_id = ? AND status = 'watchlist'",
                    (content_type, tmdb_id),
                )
            else:
                conn.execute(
                    "DELETE FROM saved_titles "
                    "WHERE content_type = ? AND normalized_title = ? "
                    "AND tmdb_id IS NULL AND status = 'watchlist'",
                    (content_type, norm),
                )
    finally:
        conn.close()


def list_saved_titles(db_path: str, status: str | None = None) -> list[dict]:
    """Return saved titles, optionally filtered by status."""
    if not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        if status:
            rows = conn.execute(
                # * so a store not yet migrated (no source_query column) still reads.
                "SELECT * FROM saved_titles WHERE status = ? ORDER BY saved_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM saved_titles ORDER BY saved_at DESC",
            ).fetchall()
        return [
            {
                "title": r["title"], "normalized_title": r["normalized_title"],
                "content_type": r["content_type"], "tmdb_id": r["tmdb_id"],
                "status": r["status"], "saved_at": r["saved_at"], "updated_at": r["updated_at"],
                "source_query": dict(r).get("source_query"),
            }
            for r in rows
        ]
    finally:
        conn.close()


MORE_MULTIPLIER = 1.3
LESS_MULTIPLIER = 0.5

# What the reader is actually asked, and why the wording matters: a rating
# feeds profile weighting, not a verdict on quality. About a film someone
# watched and found fine, "did you like it?" forces a yes and "did you dislike
# it?" forces a no -- which is why `disliked` went unused for the whole life of
# the two-value vocabulary. "More like this?" is answerable.
RATING_MORE = "more"
RATING_NEUTRAL = "neutral"
RATING_LESS = "less"
RATINGS = (RATING_MORE, RATING_NEUTRAL, RATING_LESS)

# The old vocabulary, kept only so stored rows and any caller still passing the
# old words resolve to the new ones.
_LEGACY_RATINGS = {"liked": RATING_MORE, "disliked": RATING_LESS}


def normalize_rating(rating: str) -> str:
    """Accept either vocabulary and return the stored one."""
    return _LEGACY_RATINGS.get(rating, rating)


def rate_title(db_path: str, title: str, content_type: str | None,
               rating: str, tmdb_id: int | None = None) -> None:
    """Upsert a rating. rating='clear' removes it.

    Accepts the old liked/disliked words as well, so a stale bookmark or an
    older client cannot write a value the schema will reject.
    """
    if rating != "clear":
        rating = normalize_rating(rating)
        if rating not in RATINGS:
            raise ValueError(f"Unknown rating {rating!r}; expected one of {RATINGS} or 'clear'")
    content_type = content_type or resolve_rating_content_type(db_path, title, tmdb_id=tmdb_id)
    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        with conn:
            _reconcile_identity(conn, "title_ratings", title, content_type, tmdb_id)
            if rating == "clear":
                if tmdb_id is not None:
                    conn.execute(
                        "DELETE FROM title_ratings "
                        "WHERE content_type = ? AND tmdb_id = ?",
                        (content_type, tmdb_id),
                    )
                else:
                    conn.execute(
                        "DELETE FROM title_ratings "
                        "WHERE content_type = ? AND normalized_title = ? AND tmdb_id IS NULL",
                        (content_type, norm),
                    )
                return

            now = _now_iso()
            if tmdb_id is not None:
                conn.execute(
                    "INSERT INTO title_ratings "
                    "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                    "DO UPDATE SET title=excluded.title, normalized_title=excluded.normalized_title, "
                    "rating=excluded.rating, updated_at=excluded.updated_at",
                    (title, norm, content_type, tmdb_id, rating, now, now),
                )
            else:
                conn.execute(
                    "INSERT INTO title_ratings "
                    "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                    "VALUES (?, ?, ?, NULL, ?, ?, ?) "
                    "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                    "DO UPDATE SET title=excluded.title, rating=excluded.rating, "
                    "updated_at=excluded.updated_at",
                    (title, norm, content_type, rating, now, now),
                )
    finally:
        conn.close()


def remove_rating(db_path: str, title: str, content_type: str) -> None:
    """Remove a rating entirely."""
    rate_title(db_path, title, content_type, "clear")


def load_ratings(db_path: str) -> list[dict]:
    """Return all ratings."""
    if not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at "
            "FROM title_ratings ORDER BY rated_at DESC",
        ).fetchall()
        return [
            {
                "title": r["title"], "normalized_title": r["normalized_title"],
                "content_type": r["content_type"], "tmdb_id": r["tmdb_id"],
                "rating": r["rating"], "rated_at": r["rated_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_disliked_titles(db_path: str) -> list[str]:
    """Return titles the reader asked to see less like.

    These become the profile's negative examples. Note that a neutral rating is
    deliberately not one: "it was fine" says the title should stop being asked
    about, not that the profile should steer away from it.
    """
    if not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT title FROM title_ratings WHERE rating = ?", (RATING_LESS,),
        ).fetchall()
        return [r["title"] for r in rows]
    finally:
        conn.close()


def rating_score_key(entry: dict, key_for_tmdb: dict[tuple[str, int], str] | None) -> str:
    """The score key a rating belongs to: by TMDB ID when known, else its stored title."""
    if key_for_tmdb and entry.get("tmdb_id"):
        key = key_for_tmdb.get((entry.get("content_type"), entry["tmdb_id"]))
        if key:
            return key
    return entry["title"]


def apply_rating_multipliers(scores: dict[str, float],
                             ratings: list[dict],
                             key_for_tmdb: dict[tuple[str, int], str] | None = None) -> dict[str, float]:
    """Apply liked/disliked multipliers to engagement scores.

    "More like this" gets a 1.3x boost; "less like this" gets a
    0.5x penalty; "it was fine" is deliberately neutral. Ratings
    match their title by TMDB ID through key_for_tmdb when given,
    since a stored title can differ from the watch-index title.
    """
    modified = dict(scores)
    for entry in ratings:
        title = rating_score_key(entry, key_for_tmdb)
        rating = normalize_rating(entry["rating"])
        if title in modified:
            if rating == RATING_MORE:
                modified[title] = modified[title] * MORE_MULTIPLIER
            elif rating == RATING_LESS:
                modified[title] = modified[title] * LESS_MULTIPLIER
            # RATING_NEUTRAL leaves the score alone on purpose. Its value is
            # that it was recorded at all: it marks a title as considered, so a
            # rating pass can stop asking about it without anyone having to
            # overstate an opinion in either direction.
    return modified


def find_conflict(db_path: str, content_type: str, tmdb_id: int) -> dict | None:
    """Return the existing entry matching (content_type, tmdb_id) in the
    watchlist or archive, or None if there is no conflict.

    Checks saved_titles before manual_archive_entries: a watchlist hit
    usually implies a different intended action (mark as watched) than
    an archive hit (already logged as watched).
    """
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT title FROM saved_titles WHERE content_type = ? AND tmdb_id = ? AND status = 'watchlist'",
            (content_type, tmdb_id),
        ).fetchone()
        if row:
            return {"source": "watchlist", "title": row["title"]}

        row = conn.execute(
            "SELECT title FROM manual_archive_entries WHERE content_type = ? AND tmdb_id = ?",
            (content_type, tmdb_id),
        ).fetchone()
        if row:
            return {"source": "archive", "title": row["title"]}

        return None
    finally:
        conn.close()


def add_to_archive(db_path: str, title: str, content_type: str,
                   tmdb_id: int | None = None, source: str = "web",
                   watched_at: str | None = None) -> None:
    """Upsert a manual archive entry.

    watched_at defaults to now. Pass "" when the date is unknown (Seen It: watched
    at some point), so the Archive's recency sort doesn't treat it as today.
    """
    now = _now_iso() if watched_at is None else watched_at
    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        with conn:
            _reconcile_identity(conn, "manual_archive_entries", title, content_type, tmdb_id)
            if tmdb_id is not None:
                conn.execute(
                    "INSERT INTO manual_archive_entries "
                    "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                    "DO UPDATE SET title=excluded.title, normalized_title=excluded.normalized_title, "
                    "watched_at=excluded.watched_at, source=excluded.source",
                    (title, norm, content_type, tmdb_id, now, source),
                )
            else:
                conn.execute(
                    "INSERT INTO manual_archive_entries "
                    "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                    "VALUES (?, ?, ?, NULL, ?, ?) "
                    "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                    "DO UPDATE SET title=excluded.title, watched_at=excluded.watched_at, "
                    "source=excluded.source",
                    (title, norm, content_type, now, source),
                )
    finally:
        conn.close()


def mark_watched_from_watchlist(db_path: str, title: str, content_type: str,
                                rating: str | None = None,
                                tmdb_id: int | None = None,
                                watched_at: str | None = None) -> None:
    """Atomic: remove from saved_titles, add to manual_archive, optionally rate.

    watched_at defaults to now; "" means the watch date is unknown (Seen It).
    If any step fails, the entire transaction rolls back.
    """
    if rating and rating != "clear":
        rating = normalize_rating(rating)
    now = _now_iso()
    marked = now if watched_at is None else watched_at
    norm = _normalize(title)
    conn = _connect(db_path)
    try:
        with conn:
            # Delete from saved_titles
            if tmdb_id is not None:
                conn.execute(
                    "DELETE FROM saved_titles WHERE content_type = ? AND tmdb_id = ?",
                    (content_type, tmdb_id),
                )
            else:
                conn.execute(
                    "DELETE FROM saved_titles "
                    "WHERE content_type = ? AND normalized_title = ? AND tmdb_id IS NULL",
                    (content_type, norm),
                )

            # Upsert manual archive entry
            _reconcile_identity(conn, "manual_archive_entries", title, content_type, tmdb_id)
            if tmdb_id is not None:
                conn.execute(
                    "INSERT INTO manual_archive_entries "
                    "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                    "VALUES (?, ?, ?, ?, ?, 'web') "
                    "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                    "DO UPDATE SET title=excluded.title, normalized_title=excluded.normalized_title, "
                    "watched_at=excluded.watched_at, source=excluded.source",
                    (title, norm, content_type, tmdb_id, marked),
                )
            else:
                conn.execute(
                    "INSERT INTO manual_archive_entries "
                    "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                    "VALUES (?, ?, ?, NULL, ?, 'web') "
                    "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                    "DO UPDATE SET title=excluded.title, watched_at=excluded.watched_at, "
                    "source=excluded.source",
                    (title, norm, content_type, marked),
                )

            # Optional rating
            if rating and rating != "clear":
                _reconcile_identity(conn, "title_ratings", title, content_type, tmdb_id)
                if tmdb_id is not None:
                    conn.execute(
                        "INSERT INTO title_ratings "
                        "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                        "DO UPDATE SET title=excluded.title, normalized_title=excluded.normalized_title, "
                        "rating=excluded.rating, updated_at=excluded.updated_at",
                        (title, norm, content_type, tmdb_id, rating, now, now),
                    )
                else:
                    conn.execute(
                        "INSERT INTO title_ratings "
                        "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                        "VALUES (?, ?, ?, NULL, ?, ?, ?) "
                        "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                        "DO UPDATE SET title=excluded.title, rating=excluded.rating, "
                        "updated_at=excluded.updated_at",
                        (title, norm, content_type, rating, now, now),
                    )
    finally:
        conn.close()


def list_manual_archive(db_path: str) -> list[dict]:
    """Return all manual archive entries."""
    if not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT title, normalized_title, content_type, tmdb_id, watched_at, source "
            "FROM manual_archive_entries ORDER BY watched_at DESC",
        ).fetchall()
        return [
            {
                "title": r["title"], "normalized_title": r["normalized_title"],
                "content_type": r["content_type"], "tmdb_id": r["tmdb_id"],
                "watched_at": r["watched_at"], "source": r["source"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def follow_show(
    db_path: str,
    title: str,
    tmdb_id: int,
    tracking_from_season: int,
) -> None:
    """Follow a TMDB show from a specific returning season."""
    if tmdb_id <= 0:
        raise ValueError("tmdb_id must be positive")
    if tracking_from_season <= 0:
        raise ValueError("tracking_from_season must be positive")

    now = _now_iso()
    conn = _connect(db_path)
    try:
        with conn:
            existing = conn.execute(
                "SELECT state FROM show_tracking WHERE tmdb_id = ?",
                (tmdb_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO show_tracking "
                    "(tmdb_id, title, state, tracking_from_season, "
                    "caught_up_season, caught_up_episode, created_at, updated_at) "
                    "VALUES (?, ?, 'following', ?, NULL, NULL, ?, ?)",
                    (tmdb_id, title, tracking_from_season, now, now),
                )
            elif existing["state"] == "ignored":
                conn.execute(
                    "UPDATE show_tracking SET title = ?, state = 'following', "
                    "tracking_from_season = ?, caught_up_season = NULL, "
                    "caught_up_episode = NULL, updated_at = ? WHERE tmdb_id = ?",
                    (title, tracking_from_season, now, tmdb_id),
                )
            else:
                conn.execute(
                    "UPDATE show_tracking SET title = ?, updated_at = ? WHERE tmdb_id = ?",
                    (title, now, tmdb_id),
                )
    finally:
        conn.close()


def ignore_show(
    db_path: str,
    title: str,
    tmdb_id: int,
    tracking_from_season: int | None = None,
) -> None:
    """Remember an ignored show and its last useful regular season."""
    if tmdb_id <= 0:
        raise ValueError("tmdb_id must be positive")
    if tracking_from_season is not None and tracking_from_season <= 0:
        raise ValueError("tracking_from_season must be positive")

    now = _now_iso()
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO show_tracking "
                "(tmdb_id, title, state, tracking_from_season, "
                "caught_up_season, caught_up_episode, created_at, updated_at) "
                "VALUES (?, ?, 'ignored', ?, NULL, NULL, ?, ?) "
                "ON CONFLICT (tmdb_id) DO UPDATE SET "
                "title = excluded.title, state = 'ignored', "
                "tracking_from_season = COALESCE("
                "excluded.tracking_from_season, show_tracking.tracking_from_season), "
                "caught_up_season = NULL, caught_up_episode = NULL, "
                "updated_at = excluded.updated_at",
                (tmdb_id, title, tracking_from_season, now, now),
            )
    finally:
        conn.close()


def mark_show_caught_up(
    db_path: str,
    tmdb_id: int,
    season_number: int,
    episode_number: int,
) -> None:
    """Record the latest aired regular episode covered by a caught-up action."""
    if tmdb_id <= 0 or season_number <= 0 or episode_number <= 0:
        raise ValueError("tmdb_id, season_number, and episode_number must be positive")

    conn = _connect(db_path)
    try:
        with conn:
            cursor = conn.execute(
                "UPDATE show_tracking SET caught_up_season = ?, caught_up_episode = ?, "
                "updated_at = ? WHERE tmdb_id = ? AND state = 'following'",
                (season_number, episode_number, _now_iso(), tmdb_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"show {tmdb_id} is not followed")
    finally:
        conn.close()


def list_show_tracking(db_path: str) -> list[dict]:
    """Return all durable following and ignored choices."""
    if not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT tmdb_id, title, state, tracking_from_season, "
            "caught_up_season, caught_up_episode, created_at, updated_at "
            "FROM show_tracking ORDER BY title COLLATE NOCASE",
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_meta(db_path: str, key: str) -> str | None:
    """Return one install-local bookkeeping value, or None if it was never set.

    user_store_meta holds bookkeeping for this install only.
    """
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT value FROM user_store_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


def set_meta(db_path: str, key: str, value: str) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_store_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
    finally:
        conn.close()


def record_arr_send(db_path: str, content_type: str, tmdb_id: int, service: str,
                    result: str, open_url: str, sent_at: str | None = None) -> None:
    """Remember that a title was handed to Radarr or Sonarr. The first record wins,
    so the card keeps the date of the send that actually added it."""
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO arr_sends "
                "(content_type, tmdb_id, service, result, open_url, sent_at) VALUES (?, ?, ?, ?, ?, ?)",
                (content_type, tmdb_id, service, result, open_url, sent_at or _now_iso()),
            )
    finally:
        conn.close()


def load_arr_sends(db_path: str) -> dict[tuple[str, int], dict]:
    """Every recorded send, keyed by (content_type, tmdb_id)."""
    if not Path(db_path).exists():
        return {}
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM arr_sends").fetchall()
        return {(r["content_type"], r["tmdb_id"]): dict(r) for r in rows}
    finally:
        conn.close()


def ensure_user_store(db_path: str, feedback_path: str) -> None:
    """Create tables/indexes and run one-time migration from feedback.json if needed."""
    init_db(db_path)

    fp = Path(feedback_path)
    if not fp.exists():
        return

    conn = _connect(db_path)
    try:
        # Check for migration marker
        marker = conn.execute(
            "SELECT value FROM user_store_meta WHERE key = 'feedback_migrated'"
        ).fetchone()

        if marker:
            # Marker exists — just retry the rename if JSON still present
            fp.rename(str(fp) + ".migrated")
            log.info("Renamed leftover %s after prior migration", feedback_path)
            return

        # Check for existing rows (conflict guard)
        row_count = 0
        for table in (
            "saved_titles", "title_ratings", "manual_archive_entries", "show_tracking",
        ):
            row_count += conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        if row_count > 0:
            raise RuntimeError(
                f"User-store tables already contain {row_count} rows but "
                f"{feedback_path} has not been migrated. Cannot safely proceed. "
                "Remove the JSON file manually if the data has already been migrated."
            )

        # Load and import feedback.json
        data = _json.loads(fp.read_text())

        with conn:
            for entry in data.get("ratings", []):
                title = entry["title"]
                # feedback.json predates the vocabulary change, so every row in
                # it speaks the old one.
                rating = normalize_rating(entry.get("rating", "liked"))
                tmdb_id = entry.get("tmdb_id")
                ct = entry.get("content_type") or resolve_rating_content_type(db_path, title, tmdb_id=tmdb_id)
                ts = entry.get("timestamp", _now_iso())
                norm = _normalize(title)
                if tmdb_id is not None:
                    conn.execute(
                        "INSERT INTO title_ratings "
                        "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                        "DO UPDATE SET rating=excluded.rating, updated_at=excluded.updated_at",
                        (title, norm, ct, tmdb_id, rating, ts, ts),
                    )
                else:
                    conn.execute(
                        "INSERT INTO title_ratings "
                        "(title, normalized_title, content_type, tmdb_id, rating, rated_at, updated_at) "
                        "VALUES (?, ?, ?, NULL, ?, ?, ?) "
                        "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                        "DO UPDATE SET rating=excluded.rating, updated_at=excluded.updated_at",
                        (title, norm, ct, rating, ts, ts),
                    )

            for entry in data.get("additions", []):
                title = entry["title"]
                tmdb_id = entry.get("tmdb_id")
                ct = entry.get("content_type") or resolve_rating_content_type(db_path, title, tmdb_id=tmdb_id)
                ts = entry.get("timestamp", _now_iso())
                norm = _normalize(title)
                if tmdb_id is not None:
                    conn.execute(
                        "INSERT INTO manual_archive_entries "
                        "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                        "VALUES (?, ?, ?, ?, ?, 'feedback_migration') "
                        "ON CONFLICT (content_type, tmdb_id) WHERE tmdb_id IS NOT NULL "
                        "DO UPDATE SET watched_at=excluded.watched_at, source=excluded.source",
                        (title, norm, ct, tmdb_id, ts),
                    )
                else:
                    conn.execute(
                        "INSERT INTO manual_archive_entries "
                        "(title, normalized_title, content_type, tmdb_id, watched_at, source) "
                        "VALUES (?, ?, ?, NULL, ?, 'feedback_migration') "
                        "ON CONFLICT (content_type, normalized_title) WHERE tmdb_id IS NULL "
                        "DO UPDATE SET watched_at=excluded.watched_at, source=excluded.source",
                        (title, norm, ct, ts),
                    )

            # Write migration marker inside the transaction
            conn.execute(
                "INSERT OR REPLACE INTO user_store_meta (key, value) "
                "VALUES ('feedback_migrated', '1')"
            )

        # Rename after successful transaction
        fp.rename(str(fp) + ".migrated")
        log.info("Migrated %s to SQLite and renamed to %s.migrated", feedback_path, feedback_path)

    finally:
        conn.close()
