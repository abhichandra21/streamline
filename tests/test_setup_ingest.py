"""Tests for multi-export ingest orchestration, _dedup_events, and runtime fallback."""
import sqlite3
from datetime import datetime, timedelta

import pytest

from recommender.ingestion.base import WatchEvent
from recommender.setup import _dedup_events


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(
    platform="netflix",
    title="Succession S1E1",
    content_type="tv",
    series_name="Succession",
    duration_secs=3600,
    timestamp=None,
    profile="user1",
):
    return WatchEvent(
        platform=platform,
        title=title,
        content_type=content_type,
        series_name=series_name,
        watched_duration=timedelta(seconds=duration_secs),
        total_duration=None,
        timestamp=timestamp or datetime(2026, 1, 15, 20, 0, 0),
        profile=profile,
    )


# ---------------------------------------------------------------------------
# _dedup_events unit tests
# ---------------------------------------------------------------------------

def test_dedup_events_removes_exact_duplicate():
    """Two identical events collapse to one."""
    e = _make_event()
    deduped, dup_count = _dedup_events([e, e])
    assert len(deduped) == 1
    assert dup_count == 1


def test_dedup_events_different_profile_same_event_counts_as_duplicate():
    """Same event watched by two profiles -> dedup treats them as one."""
    ts = datetime(2026, 1, 1, 20, 0, 0)
    e1 = _make_event(title="Show X", timestamp=ts, profile="alice")
    e2 = _make_event(title="Show X", timestamp=ts, profile="bob")
    deduped, dup_count = _dedup_events([e1, e2])
    assert len(deduped) == 1
    assert dup_count == 1


def test_dedup_events_order_independence():
    """Regardless of input order, the dedup count and final set are the same."""
    ts = datetime(2026, 3, 10, 18, 0, 0)
    shared = _make_event(title="Shared", timestamp=ts, profile="user")
    unique_a = _make_event(title="Only A", timestamp=datetime(2026, 1, 1), profile="user")
    unique_b = _make_event(title="Only B", timestamp=datetime(2026, 2, 1), profile="user")

    order1, dups1 = _dedup_events([shared, unique_a, shared, unique_b])
    order2, dups2 = _dedup_events([unique_b, shared, unique_a, shared])

    assert dups1 == dups2 == 1
    titles1 = {e.title for e in order1}
    titles2 = {e.title for e in order2}
    assert titles1 == titles2 == {"Shared", "Only A", "Only B"}


def test_dedup_events_no_false_dedup_different_timestamps():
    """Events with different timestamps are NOT deduplicated."""
    e1 = _make_event(title="Show Z", timestamp=datetime(2026, 1, 1, 20, 0, 0))
    e2 = _make_event(title="Show Z", timestamp=datetime(2026, 1, 2, 20, 0, 0))
    deduped, dup_count = _dedup_events([e1, e2])
    assert len(deduped) == 2
    assert dup_count == 0


def test_dedup_events_no_false_dedup_different_duration():
    """Events with different watch durations are NOT deduplicated."""
    ts = datetime(2026, 5, 1, 10, 0, 0)
    e1 = _make_event(title="Film", content_type="movie", series_name="Film",
                     duration_secs=3600, timestamp=ts)
    e2 = _make_event(title="Film", content_type="movie", series_name="Film",
                     duration_secs=5400, timestamp=ts)
    deduped, dup_count = _dedup_events([e1, e2])
    assert len(deduped) == 2
    assert dup_count == 0


def test_dedup_events_empty_list():
    deduped, dup_count = _dedup_events([])
    assert deduped == []
    assert dup_count == 0


# ---------------------------------------------------------------------------
# Setup ingest: multiple files merge into one provider snapshot
# ---------------------------------------------------------------------------

def test_ingest_two_paths_for_one_provider_merges_events(monkeypatch, tmp_path):
    """Configuring two paths for a provider parses both and merges their events."""
    import config
    import recommender.setup as setup

    ts1 = datetime(2026, 1, 1, 20, 0, 0)
    ts2 = datetime(2026, 2, 1, 20, 0, 0)

    events_file1 = [_make_event(title="File1 Show", timestamp=ts1)]
    events_file2 = [_make_event(title="File2 Show", timestamp=ts2)]

    call_order = []

    def fake_parser(path):
        call_order.append(path)
        if "file1" in path:
            return events_file1
        return events_file2

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": ["/fake/file1.zip", "/fake/file2.zip"],
        "prime": [],
        "apple_tv": [],
    })
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", fake_parser)])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "fakesha256")

    setup.ingest_providers(fail_on_error=True)

    # Both paths were parsed
    assert "/fake/file1.zip" in call_order
    assert "/fake/file2.zip" in call_order

    # Both events are persisted
    from recommender.event_store import load_events
    db_path = str(tmp_path / "streamline.db")
    loaded = load_events(db_path)
    titles = {e.title for e in loaded}
    assert "File1 Show" in titles
    assert "File2 Show" in titles


# ---------------------------------------------------------------------------
# Setup ingest: dedup result is order-independent
# ---------------------------------------------------------------------------

def test_ingest_dedup_is_order_independent(monkeypatch, tmp_path):
    """Two event lists with overlapping events produce the same dedup count regardless of order."""
    import config
    import recommender.setup as setup
    from recommender.event_store import load_events, init_db

    ts_shared = datetime(2026, 3, 10, 12, 0, 0)
    shared = _make_event(title="Shared Show", timestamp=ts_shared)
    unique_a = _make_event(title="Unique A", timestamp=datetime(2026, 1, 1))
    unique_b = _make_event(title="Unique B", timestamp=datetime(2026, 2, 1))

    def run_ingest(file1_events, file2_events, db_path):
        def fake_parser(path):
            if "file1" in path:
                return file1_events
            return file2_events

        monkeypatch.setattr(config, "PLATFORM_PATHS", {
            "netflix": ["/fake/file1.zip", "/fake/file2.zip"],
            "prime": [],
            "apple_tv": [],
        })
        monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
        monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
        monkeypatch.setattr(config, "EVENT_DB_PATH", str(db_path))
        monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", fake_parser)])
        monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")
        setup.ingest_providers(fail_on_error=True)
        return {e.title for e in load_events(str(db_path))}

    db1 = tmp_path / "db1.db"
    db2 = tmp_path / "db2.db"

    # Order 1: file1=[shared, unique_a], file2=[shared, unique_b]
    titles1 = run_ingest([shared, unique_a], [shared, unique_b], db1)

    # Order 2: file1=[shared, unique_b], file2=[unique_a, shared]
    titles2 = run_ingest([shared, unique_b], [unique_a, shared], db2)

    assert titles1 == titles2 == {"Shared Show", "Unique A", "Unique B"}


# ---------------------------------------------------------------------------
# Setup ingest: one bad file aborts that provider without deleting previous data
# ---------------------------------------------------------------------------

def test_ingest_bad_file_preserves_previous_snapshot_in_non_strict_mode(monkeypatch, tmp_path):
    """A bad file on non-strict re-ingest keeps the prior provider snapshot intact."""
    import config
    import recommender.setup as setup
    from recommender.event_store import load_events

    db_path = str(tmp_path / "streamline.db")

    # --- Step 1: successful first ingest with one good file ---
    good_event = _make_event(title="Good Show", timestamp=datetime(2026, 1, 1))

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": ["/fake/good.zip"],
        "prime": [],
        "apple_tv": [],
    })
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [good_event])])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha_good")

    setup.ingest_providers(fail_on_error=False)

    loaded_after_first = {e.title for e in load_events(db_path)}
    assert "Good Show" in loaded_after_first

    # --- Step 2: reconfigure with one good + one bad file; bad file raises ---
    def flaky_parser(path):
        if "bad" in path:
            raise ValueError("Corrupt export file")
        return [good_event]

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": ["/fake/good.zip", "/fake/bad.zip"],
        "prime": [],
        "apple_tv": [],
    })
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", flaky_parser)])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha_v2")

    result = setup.ingest_providers(fail_on_error=False)

    # Previous snapshot is still intact
    loaded_after_fail = {e.title for e in load_events(db_path)}
    assert {e.title for e in result} == {"Good Show"}
    assert "Good Show" in loaded_after_fail


# ---------------------------------------------------------------------------
# Runtime fallback: load_platform_events_from_exports handles multi-path config
# ---------------------------------------------------------------------------

def test_load_platform_events_from_exports_multi_path(monkeypatch, tmp_path):
    """load_platform_events_from_exports returns merged deduped events from multiple paths."""
    import config
    import recommender.setup as setup

    ts_shared = datetime(2026, 6, 1, 12, 0, 0)
    shared = _make_event(title="Shared", timestamp=ts_shared)
    file1_unique = _make_event(title="File1 Only", timestamp=datetime(2026, 1, 1))
    file2_unique = _make_event(title="File2 Only", timestamp=datetime(2026, 2, 1))

    def fake_parser(path):
        if "file1" in path:
            return [shared, file1_unique]
        return [shared, file2_unique]

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": ["/fake/file1.zip", "/fake/file2.zip"],
        "prime": [],
        "apple_tv": [],
    })
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", fake_parser)])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")

    events = setup.load_platform_events_from_exports(fail_on_error=False)

    titles = {e.title for e in events}
    assert titles == {"Shared", "File1 Only", "File2 Only"}
    # Shared appears only once (deduped)
    assert len([e for e in events if e.title == "Shared"]) == 1


# ---------------------------------------------------------------------------
# Event store migration: user-store tables preserved
# ---------------------------------------------------------------------------

def test_init_db_migration_preserves_user_store_tables(tmp_path):
    """After schema migration, saved_titles and title_ratings rows survive."""
    from recommender.event_store import init_db

    db_path = str(tmp_path / "test.db")

    # Bootstrap legacy schema with user-store tables and data
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE imports (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            provider      TEXT NOT NULL UNIQUE,
            source_path   TEXT NOT NULL,
            source_sha256 TEXT NOT NULL,
            imported_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE TABLE watch_events (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            provider                 TEXT NOT NULL,
            title                    TEXT NOT NULL,
            content_type             TEXT NOT NULL,
            series_name              TEXT NOT NULL,
            watched_duration_seconds INTEGER NOT NULL,
            total_duration_seconds   INTEGER,
            timestamp_iso            TEXT NOT NULL,
            profile                  TEXT NOT NULL,
            import_id                INTEGER NOT NULL,
            source_hash              TEXT NOT NULL UNIQUE
        );
        CREATE TABLE saved_titles (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL
        );
        CREATE TABLE title_ratings (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            title  TEXT NOT NULL,
            rating TEXT NOT NULL
        );
        INSERT INTO saved_titles (title) VALUES ('Watchlisted Show');
        INSERT INTO title_ratings (title, rating) VALUES ('Rated Show', 'liked');
    """)
    conn.close()

    # Migration must succeed
    init_db(db_path)

    conn = sqlite3.connect(db_path)

    # New schema present
    cols = {row[1] for row in conn.execute("PRAGMA table_info(imports)").fetchall()}
    assert "source_manifest_json" in cols

    # saved_titles rows preserved
    saved = conn.execute("SELECT title FROM saved_titles").fetchall()
    assert ("Watchlisted Show",) in saved

    # title_ratings rows preserved
    ratings = conn.execute("SELECT title, rating FROM title_ratings").fetchall()
    assert ("Rated Show", "liked") in ratings

    conn.close()


# ---------------------------------------------------------------------------
# Runtime fallback: all-or-nothing per provider on bad file
# ---------------------------------------------------------------------------

def test_load_platform_events_from_exports_bad_file_skips_provider(monkeypatch):
    """If one file for a provider fails to parse, that provider is entirely skipped."""
    import config
    from recommender import setup

    good_event = _make_event(title="Good Event", timestamp=datetime(2026, 1, 1))

    def bad_parser(path):
        if "bad" in path:
            raise FileNotFoundError(f"Not found: {path}")
        return [good_event]

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": ["/fake/good.zip", "/fake/bad.zip"],
        "prime": [],
        "apple_tv": [],
    })
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", bad_parser)])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")

    events = setup.load_platform_events_from_exports(fail_on_error=False)

    # Netflix should be entirely skipped, no partial results
    assert events == []


# ---------------------------------------------------------------------------
# Stale flag tests
# ---------------------------------------------------------------------------

def _run_setup_with_stale_mocks(
    tmp_path,
    monkeypatch,
    profile_path=None,
    structured_profile_path=None,
    structured_side_effect=None,
    scores=None,
    refresh_profile=True,
    rethink_themes=False,
    llm=None,
):
    """Helper: run run_setup with all heavy lifting mocked out; returns the tag-profile mock and console."""
    import config
    import recommender.setup as setup
    from unittest.mock import MagicMock, patch

    watch_index_file = tmp_path / "watch_index.json"
    watch_index_file.write_text("[]")  # must exist to skip data-fetch branch

    monkeypatch.setattr(config, "TMDB_API_KEY", "test-key")
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(watch_index_file))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(tmp_path / "taste_profile.txt"))
    monkeypatch.setattr(
        config,
        "STRUCTURED_TASTE_PROFILE_PATH",
        str(structured_profile_path or tmp_path / "taste_profile_structured.json"),
    )
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    monkeypatch.setattr(config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrichments"))
    monkeypatch.setattr(config, "FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    monkeypatch.setattr(config, "OVERRIDES_PATH", str(tmp_path / "overrides.json"))
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)

    fake_event = _make_event()
    mock_index = MagicMock()
    mock_index.entries = []
    mock_llm = llm or MagicMock()
    mock_llm.provider = "anthropic"

    structured_profile = {"version": 1, "clusters": [{"label": "Fresh", "members": ["Loved"]}]}
    structured_patch = patch.object(
        setup,
        "build_tag_profile",
        side_effect=structured_side_effect,
        return_value=(structured_profile, ["One row holds too much"]),
    )

    with patch.object(setup, "create_client", return_value=mock_llm), \
         patch.object(setup.event_store, "init_db"), \
         patch.object(setup.event_store, "load_events", return_value=[fake_event]), \
         patch.object(setup.wi, "load", return_value=mock_index), \
         patch.object(setup.user_store, "ensure_user_store"), \
         patch.object(setup.user_store, "load_ratings", return_value=[]), \
         patch.object(setup.user_store, "apply_rating_multipliers", return_value={}), \
         patch.object(setup.user_store, "get_disliked_titles", return_value=[]), \
         patch.object(setup, "compute_scores", return_value={}), \
         patch.object(setup, "_profile_scores", return_value=scores or {}), \
         patch.object(setup, "build_taste_profile", return_value="profile text"), \
         structured_patch as tag_profile, \
         patch.object(setup, "console") as console:
        setup.run_setup(refresh_profile=refresh_profile, profile_path=profile_path,
                        rethink_themes=rethink_themes)
    return tag_profile, console


def test_setup_prints_ai_usage_at_the_end(tmp_path, monkeypatch):
    """The run's AI calls, tokens and cost are printed once, so the rebuild log shows what it spent."""
    from unittest.mock import MagicMock
    from recommender.llm import UsageStats

    llm = MagicMock()
    llm.usage = UsageStats()
    llm.usage.record("claude-haiku-4-5-20251001", 1000, 200)

    _, console = _run_setup_with_stale_mocks(tmp_path, monkeypatch, llm=llm)

    printed = [str(c.args[0]) for c in console.print.call_args_list if c.args]
    usage_lines = [line for line in printed if "AI usage" in line]
    assert len(usage_lines) == 1
    assert "1 calls" in usage_lines[0]
    assert "~$0.0020" in usage_lines[0]


def test_stale_flag_not_cleared_for_custom_profile_path(tmp_path, monkeypatch):
    """Stale flag must not be cleared when writing a custom --profile-path."""
    import config

    stale_flag = tmp_path / ".profile_stale"
    stale_flag.touch()
    custom_path = str(tmp_path / "sidecar.txt")

    monkeypatch.setattr(config, "PROFILE_STALE_FLAG", str(stale_flag))

    _run_setup_with_stale_mocks(tmp_path, monkeypatch, profile_path=custom_path)

    assert stale_flag.exists(), "Stale flag must not be cleared for a custom profile path"


def test_stale_flag_cleared_for_canonical_profile(tmp_path, monkeypatch):
    """Stale flag is cleared after a successful canonical profile rebuild."""
    import config

    stale_flag = tmp_path / ".profile_stale"
    stale_flag.touch()

    monkeypatch.setattr(config, "PROFILE_STALE_FLAG", str(stale_flag))

    _run_setup_with_stale_mocks(tmp_path, monkeypatch)

    assert not stale_flag.exists(), "Stale flag should be cleared after canonical profile rebuild"


def test_structured_profile_provider_failure_does_not_block_profile_rebuild(tmp_path, monkeypatch):
    """A provider SDK failure in the optional structured profile path must not abort setup."""
    class ProviderSDKError(Exception):
        pass

    structured_path = tmp_path / "taste_profile_structured.json"
    structured_path.write_text('{"version":1,"clusters":[{"label":"stale"}]}')

    _run_setup_with_stale_mocks(
        tmp_path,
        monkeypatch,
        structured_profile_path=structured_path,
        structured_side_effect=ProviderSDKError("rate limit after retries"),
    )

    assert (tmp_path / "taste_profile.txt").read_text() == "profile text"
    assert "stale" in structured_path.read_text()


def test_structured_profile_invalid_output_keeps_the_last_good_one(tmp_path, monkeypatch):
    """If the new structured profile is skipped, the previous one stays in place."""
    structured_path = tmp_path / "taste_profile_structured.json"
    structured_path.write_text('{"version":1,"clusters":[{"label":"stale"}]}')

    _run_setup_with_stale_mocks(
        tmp_path,
        monkeypatch,
        structured_profile_path=structured_path,
        structured_side_effect=ValueError("invalid structured profile JSON"),
    )

    assert (tmp_path / "taste_profile.txt").read_text() == "profile text"
    assert "stale" in structured_path.read_text()


def test_tag_profile_gets_only_loves_and_its_warnings_are_printed(tmp_path, monkeypatch):
    structured_path = tmp_path / "taste_profile_structured.json"
    tag_profile, console = _run_setup_with_stale_mocks(
        tmp_path, monkeypatch, structured_profile_path=structured_path,
        scores={"Loved": 2.0, "Followed": 4.0, "Just watched": 1.0},
    )
    loves = tag_profile.call_args[0][0]
    assert loves == {"Loved": 2.0, "Followed": 4.0}
    assert tag_profile.call_args.kwargs["rethink"] is False
    printed = " ".join(str(c) for c in console.print.call_args_list)
    assert "One row holds too much" in printed
    assert "Fresh" in structured_path.read_text()


def test_rethink_themes_rebuilds_the_profile_and_asks_for_new_themes(tmp_path, monkeypatch):
    import config
    profile_file = tmp_path / "taste_profile.txt"
    profile_file.write_text("old")
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(profile_file))
    tag_profile, _ = _run_setup_with_stale_mocks(
        tmp_path, monkeypatch, scores={"Loved": 2.0}, refresh_profile=False, rethink_themes=True)
    assert tag_profile.call_args.kwargs["rethink"] is True


def test_refresh_imdb_ratings_reports_failure_without_raising(monkeypatch):
    from recommender import setup
    assert setup.refresh_imdb_ratings() is False


def test_refresh_imdb_ratings_loads_the_dataset(monkeypatch):
    import gzip
    from recommender import imdb_ratings, setup

    def download(dest):
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("tconst\taverageRating\tnumVotes\ntt0000001\t7.0\t1000\n")
    monkeypatch.setattr(imdb_ratings, "_download", download)

    assert setup.refresh_imdb_ratings() is True
    assert imdb_ratings.lookup(setup.config.IMDB_RATINGS_DB_PATH, ["tt0000001"])


def test_refresh_language_lists_builds_each_language(monkeypatch):
    from recommender import language_catalog, setup
    monkeypatch.setattr(setup.config, "TMDB_API_KEY", "test-key")
    built = []
    monkeypatch.setattr(language_catalog, "build",
                        lambda tmdb, code, *a, **k: built.append(code) or 5)

    assert setup.refresh_language_lists() is True
    assert built == [code for code, _ in language_catalog.LANGUAGE_OPTIONS]


def test_refresh_language_lists_only_existing_skips_lists_never_built(monkeypatch, tmp_path):
    from recommender import language_catalog, setup
    monkeypatch.setattr(setup.config, "TMDB_API_KEY", "test-key")
    monkeypatch.setattr(setup.config, "FIND_CACHE_DIR", str(tmp_path))
    built = []
    monkeypatch.setattr(language_catalog, "build", lambda *a, **k: built.append(a[1]) or 5)

    assert setup.refresh_language_lists(only_existing=True) is True
    assert built == []


def test_refresh_language_lists_reports_failure_without_raising(monkeypatch):
    from recommender import language_catalog, setup
    monkeypatch.setattr(setup.config, "TMDB_API_KEY", "test-key")

    def broken(*a, **k):
        raise RuntimeError("TMDB down")
    monkeypatch.setattr(language_catalog, "build", broken)

    assert setup.refresh_language_lists() is False


def test_refresh_language_lists_needs_a_tmdb_key(monkeypatch):
    from recommender import setup
    monkeypatch.setattr(setup.config, "TMDB_API_KEY", "")
    assert setup.refresh_language_lists() is False


# ---------------------------------------------------------------------------
# Plex: exact TMDB IDs and preserved history
# ---------------------------------------------------------------------------

def _plex_episode(series="Grand Designs", tmdb_id=1831, day=1):
    event = _make_event(platform="plex", title=f"{series}: Season 25: E6",
                        series_name=series, timestamp=datetime(2026, 10, day, 20, 0, 0))
    event.tmdb_id_hint = tmdb_id
    return event


def test_build_tmdb_id_hints_takes_the_first_hint_per_title():
    from recommender.setup import _build_tmdb_id_hints

    events = [_make_event(), _plex_episode(tmdb_id=1831), _plex_episode(tmdb_id=1831, day=2)]

    assert _build_tmdb_id_hints(events) == {("Grand Designs", "tv"): 1831}


def test_build_tmdb_id_hints_logs_conflicting_hints(monkeypatch):
    from unittest.mock import MagicMock

    import recommender.setup as setup

    events = [_plex_episode(tmdb_id=1831), _plex_episode(tmdb_id=9999, day=2)]
    # Assert on the module logger directly: setup_logging() elsewhere in the
    # suite turns off propagation, which hides records from caplog.
    monkeypatch.setattr(setup, "log", MagicMock())

    hints = setup._build_tmdb_id_hints(events)

    assert hints == {("Grand Designs", "tv"): 1831}
    args = setup.log.warning.call_args.args
    assert "Grand Designs" in args and 9999 in args


def test_setup_indexes_plex_plays_by_their_tmdb_id_and_keeps_them(monkeypatch, tmp_path):
    import json

    import config
    import recommender.setup as setup
    import recommender.watch_index as wi
    from recommender.event_store import append_provider_events, init_db, load_events

    db_path = str(tmp_path / "streamline.db")
    init_db(db_path)
    append_provider_events(db_path, "plex", [_plex_episode()])

    cache_dir = tmp_path / "cache"
    (cache_dir / "tv").mkdir(parents=True)
    (cache_dir / "tv" / "1831.json").write_text(json.dumps(
        {"id": 1831, "name": "Grand Designs", "first_air_date": "1999-04-29"}))

    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/netflix_export.zip"]})
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [])])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "TMDB_API_KEY", "fake-tmdb-key")
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(tmp_path / "watch_index.json"))
    monkeypatch.setattr(config, "CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrichments"))
    monkeypatch.setattr(config, "PROVIDERS_CACHE_DIR", str(tmp_path / "providers"))
    monkeypatch.setattr(config, "OVERRIDES_PATH", str(tmp_path / "overrides.json"))
    monkeypatch.setattr(config, "TMDB_AUDIT_PATH", str(tmp_path / "audit.txt"))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(tmp_path / "profile.txt"))
    monkeypatch.setattr(setup, "enrich_batch", lambda *_a, **_kw: {})

    class _FakeLLM:
        provider = "anthropic"
    monkeypatch.setattr(setup, "create_client", lambda _provider=None: _FakeLLM())

    def _no_search(self, *_a, **_kw):
        raise AssertionError("a hinted title must not be searched by name")
    monkeypatch.setattr(setup.TmdbClient, "get_metadata", _no_search)

    try:
        setup.run_setup(refresh_data=True)
    except (SystemExit, Exception):
        pass  # The profile build downstream is not mocked here.

    index = wi.load(config.WATCH_INDEX_PATH)
    assert [(e["title"], e["tmdb_id"]) for e in index.entries] == [("Grand Designs", 1831)]
    assert [e.platform for e in load_events(db_path)] == ["plex"]


def test_setup_stops_without_saving_when_index_backup_fails(monkeypatch, tmp_path):
    import json

    import config
    import pytest
    import recommender.setup as setup
    from recommender.event_store import append_provider_events, init_db

    db_path = str(tmp_path / "streamline.db")
    init_db(db_path)
    append_provider_events(db_path, "plex", [_plex_episode()])
    cache_dir = tmp_path / "cache"
    (cache_dir / "tv").mkdir(parents=True)
    (cache_dir / "tv" / "1831.json").write_text(json.dumps(
        {"id": 1831, "name": "Grand Designs", "first_air_date": "1999-04-29"}))
    index_path = tmp_path / "watch_index.json"
    old_text = '[{"title": "Old", "content_type": "tv", "tmdb_id": 9}]'
    index_path.write_text(old_text)

    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/netflix_export.zip"]})
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [])])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "TMDB_API_KEY", "fake-tmdb-key")
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrichments"))
    monkeypatch.setattr(config, "PROVIDERS_CACHE_DIR", str(tmp_path / "providers"))
    monkeypatch.setattr(config, "OVERRIDES_PATH", str(tmp_path / "overrides.json"))
    monkeypatch.setattr(config, "TMDB_AUDIT_PATH", str(tmp_path / "audit.txt"))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(tmp_path / "profile.txt"))
    monkeypatch.setattr(setup, "enrich_batch", lambda *_a, **_kw: {})

    class _FakeLLM:
        provider = "anthropic"
    monkeypatch.setattr(setup, "create_client", lambda _provider=None: _FakeLLM())

    def _deny(*_a, **_kw):
        raise PermissionError("read-only directory")
    monkeypatch.setattr(setup.shutil, "copy2", _deny)

    with pytest.raises(SystemExit) as exc:
        setup.run_setup(refresh_data=True)

    assert exc.value.code == 1
    assert index_path.read_text() == old_text
    assert not list(tmp_path.glob("watch_index_*.json"))


# ---------------------------------------------------------------------------
# Manual events are stored in SQLite like any provider
# ---------------------------------------------------------------------------

def _manual_setup(monkeypatch, tmp_path):
    import config
    import recommender.setup as setup

    tv = tmp_path / "tv.csv"
    movies = tmp_path / "movies.csv"
    tv.write_text("Show One\nShow Two\n", encoding="utf-8")
    movies.write_text("Movie One 2019\nMovie Two\n", encoding="utf-8")
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": [], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", str(tv))
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", str(movies))
    monkeypatch.setattr(config, "MANUAL_TIMESTAMP", "2026-01-01")
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [])
    return setup, tv, movies


def test_manual_events_are_stored_and_match_parsed(monkeypatch, tmp_path):
    import config
    from recommender.event_store import load_events
    from recommender.ingestion.manual import parse

    setup, tv, movies = _manual_setup(monkeypatch, tmp_path)
    loaded = setup.ingest_providers(fail_on_error=False)

    assert len(loaded) == 4
    stored = load_events(config.EVENT_DB_PATH, provider="manual")
    parsed = parse(str(tv), str(movies))
    key = lambda e: (e.content_type, e.title)
    assert sorted(stored, key=key) == sorted(parsed, key=key)


def test_manual_rerun_makes_no_duplicates(monkeypatch, tmp_path):
    import config
    from recommender.event_store import load_events

    setup, _tv, _movies = _manual_setup(monkeypatch, tmp_path)
    setup.ingest_providers(fail_on_error=False)
    loaded = setup.ingest_providers(fail_on_error=False)

    assert len(loaded) == 4
    assert len(load_events(config.EVENT_DB_PATH, provider="manual")) == 4


def test_manual_missing_file_keeps_stored_events(monkeypatch, tmp_path):
    import config
    from recommender.event_store import load_events

    setup, tv, _movies = _manual_setup(monkeypatch, tmp_path)
    setup.ingest_providers(fail_on_error=False)
    tv.unlink()
    loaded = setup.ingest_providers(fail_on_error=False)

    assert len(loaded) == 4
    assert len(load_events(config.EVENT_DB_PATH, provider="manual")) == 4


def test_manual_empty_files_replace_stored_events(monkeypatch, tmp_path):
    import config
    from recommender.event_store import load_events

    setup, tv, movies = _manual_setup(monkeypatch, tmp_path)
    setup.ingest_providers(fail_on_error=False)
    tv.write_text("", encoding="utf-8")
    movies.write_text("", encoding="utf-8")
    setup.ingest_providers(fail_on_error=False)

    assert load_events(config.EVENT_DB_PATH, provider="manual") == []


def test_refresh_profile_imports_manual_once_when_none_stored(monkeypatch, tmp_path):
    import config
    from recommender.event_store import load_events

    setup, _tv, _movies = _manual_setup(monkeypatch, tmp_path)
    setup.event_store.init_db(config.EVENT_DB_PATH)
    assert load_events(config.EVENT_DB_PATH, provider="manual") == []

    setup._import_manual_events()  # what the --refresh-profile branch calls when none are stored
    assert len(load_events(config.EVENT_DB_PATH, provider="manual")) == 4


def test_profile_scores_match_ratings_and_follows_by_tmdb_id(monkeypatch):
    import config
    from recommender.setup import _profile_scores

    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    events = [
        _make_event(platform="archive", title="Film", content_type="movie", series_name="Film"),
        _make_event(platform="manual", title="Scary", content_type="movie", series_name="Scary"),
        _make_event(platform="manual", title="Vera S1E1", series_name="Vera"),
        _make_event(platform="netflix", title="Plain", content_type="movie", series_name="Plain"),
    ]
    index = [
        {"title": "Film", "content_type": "movie", "tmdb_id": 1},
        {"title": "Scary", "content_type": "movie", "tmdb_id": 2},
        {"title": "Vera", "content_type": "tv", "tmdb_id": 3},
    ]
    ratings = [
        {"title": "Film (Director's Cut)", "content_type": "movie", "tmdb_id": 1, "rating": "more"},
        {"title": "Scary!", "content_type": "movie", "tmdb_id": 2, "rating": "less"},
    ]
    tracking = [{"tmdb_id": 3, "title": "Vera: Series 1", "state": "following"}]

    scores = _profile_scores(events, {}, index, ratings, tracking)
    assert scores == {"Film": 2.0, "Vera": 2.0, "Plain": 1.0}



def test_profile_scores_drop_every_alias_of_a_less_rated_title(monkeypatch):
    import config
    from recommender.setup import _profile_scores

    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    events = [_make_event(title="Film", content_type="movie", series_name="Film"),
              _make_event(title="Film (Extended)", content_type="movie", series_name="Film (Extended)")]
    index = [{"title": "Film", "content_type": "movie", "tmdb_id": 1}]
    ratings = [{"title": "Film (Extended)", "content_type": "movie", "tmdb_id": 1, "rating": "less"}]
    assert _profile_scores(events, {}, index, ratings, []) == {}


def test_profile_scores_drop_event_titles_that_share_a_less_rated_tmdb_id(monkeypatch):
    """One show can arrive under several episode-prefixed names that all match the same TMDB title."""
    import config
    from types import SimpleNamespace
    from recommender.setup import _profile_scores

    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    names = ["Delhi to the Foothills-Tough Rides: India", "Southern India-Tough Rides: India"]
    events = [_make_event(title=n, series_name=n) for n in names]
    events.append(_make_event(title="Vera S1E1", series_name="Vera"))
    metadata = {(n, "tv"): SimpleNamespace(content_type="tv", tmdb_id=86002) for n in names}
    index = [{"title": names[0], "content_type": "tv", "tmdb_id": 86002}]
    ratings = [{"title": "Tough Rides: India", "content_type": "tv", "tmdb_id": 86002, "rating": "less"}]

    assert _profile_scores(events, metadata, index, ratings, []) == {"Vera": 1.0}


def test_profile_scores_use_the_type_tmdb_matched_when_dropping_less_titles(monkeypatch):
    """TMDB can match a name imported as a movie to a show; the Less rating is for the show."""
    import config
    from types import SimpleNamespace
    from recommender.setup import _profile_scores

    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    events = [_make_event(title="Southern India-Tough Rides: India", content_type="movie",
                          series_name="Southern India-Tough Rides: India")]
    metadata = {("Southern India-Tough Rides: India", "movie"): SimpleNamespace(content_type="tv", tmdb_id=86002)}
    ratings = [{"title": "Tough Rides: India", "content_type": "tv", "tmdb_id": 86002, "rating": "less"}]

    assert _profile_scores(events, metadata, [], ratings, []) == {}


def test_a_data_refresh_never_rebuilds_the_taste_profile_on_its_own(tmp_path, monkeypatch):
    """The profile rebuilds only on request (--refresh-profile), not when overrides or archive entries change."""
    import os
    from datetime import datetime
    from recommender.ingestion.base import WatchEvent
    from datetime import timedelta
    import recommender.setup as setup
    index = tmp_path / "watch_index.json"
    index.write_text("[]")
    overrides = tmp_path / "overrides.json"
    overrides.write_text("{}")
    os.utime(index, (1, 1))
    new_seen = WatchEvent(platform="archive", title="New", content_type="movie", series_name="New",
                          watched_duration=timedelta(0), total_duration=None, timestamp=datetime.now(),
                          profile="")
    reason = setup._auto_data_refresh(index, overrides, [new_seen])
    assert reason and "Overrides" in reason
    assert "profile" not in reason
    os.utime(overrides, (1, 1))
    os.utime(index, (2, 2))
    assert "Seen it" in setup._auto_data_refresh(index, overrides, [new_seen])
    assert setup._auto_data_refresh(index, overrides, []) is None


def test_an_export_that_reads_as_no_watches_keeps_the_saved_ones(monkeypatch, tmp_path):
    """A wrong file or mistyped Disney+ profile must not wipe a provider's history."""
    import config
    import recommender.setup as setup
    from recommender.event_store import load_events

    db_path = str(tmp_path / "streamline.db")
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"disney": ["/fake/export.pdf"]})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "sha")

    saved = [_make_event(title="Andor", timestamp=datetime(2026, 1, 1, 20, 0, 0))]
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("disney", lambda _path: saved)])
    setup.ingest_providers(fail_on_error=True)

    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("disney", lambda _path: [])])
    setup.ingest_providers(fail_on_error=True)

    assert {e.title for e in load_events(db_path)} == {"Andor"}


def test_check_exports_reads_the_exports_but_saves_nothing(monkeypatch, tmp_path):
    import config
    import recommender.setup as setup

    db_path = tmp_path / "streamline.db"
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/fake/export.zip"]})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(db_path))
    event = _make_event(title="Dark", timestamp=datetime(2026, 1, 1, 20, 0, 0))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [event])])

    setup.run_check_exports()

    assert not db_path.exists()


def test_check_exports_gives_no_dates_for_max(monkeypatch, tmp_path):
    """Max has no watch dates; its import time read as tomorrow in a UTC container."""
    from unittest.mock import patch
    import config
    import recommender.setup as setup

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"hbo": ["/fake/Max"], "netflix": ["/fake/export.zip"]})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    max_event = _make_event(title="The Pitt", timestamp=datetime(2026, 10, 18, 1, 0, 0))
    netflix_event = _make_event(title="Dark", timestamp=datetime(2026, 1, 1, 20, 0, 0))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [
        ("hbo", lambda _path: [max_event]), ("netflix", lambda _path: [netflix_event])])

    with patch.object(setup, "console") as console:
        setup.run_check_exports()

    printed = " ".join(str(c) for c in console.print.call_args_list)
    assert "no watch dates" in printed
    assert "2026-10-18" not in printed
    assert "2026-01-01 to 2026-01-01" in printed


def test_check_exports_fails_on_an_unreadable_export(monkeypatch, tmp_path):
    import config
    import recommender.setup as setup

    def broken(_path):
        raise FileNotFoundError("gone")

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/fake/export.zip"]})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", broken)])

    with pytest.raises(SystemExit):
        setup.run_check_exports()


def test_no_loved_titles_skips_taste_rows_without_an_ai_call(tmp_path, monkeypatch):
    """A fresh install has nothing Loved; the theme call would only fail."""
    tag_profile, console = _run_setup_with_stale_mocks(tmp_path, monkeypatch, scores={})

    tag_profile.assert_not_called()
    printed = " ".join(str(call.args[0]) for call in console.print.call_args_list if call.args)
    assert "Taste rows: none yet" in printed
    assert "skipped" not in printed
