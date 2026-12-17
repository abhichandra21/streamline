"""Flask web UI for Streamline — taste profile dashboard, watch history, and recommendation search."""

import csv
import functools
import hmac
import importlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from copy import copy, deepcopy
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml
from flask import (Flask, Response, abort, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from markupsafe import Markup, escape

import config
from recommender import backup
from recommender import history as query_history
from recommender import imdb_ratings
from recommender import language_catalog
from recommender import arr, plex
from recommender import show_tracker
from recommender import setup_runs
from recommender import user_store
from recommender import watch_index as wi
from recommender import event_store
from recommender.signals import LIST_PLATFORMS
from recommender.event_store import has_event_store, load_events
from recommender.jobs import registry as job_registry
from recommender.llm import create_client
from recommender.log import setup_logging
from recommender.enricher import enrichment_key_from_parts
from recommender.query_engine import (
    RecommendContext, ask, attach_imdb_ratings, _canonical_provider, _safe_query_intent,
)
from recommender import loved_it
from recommender import wizard
from recommender import wizard_flow
from recommender.structured_profile import load_structured_profile
from recommender.tvdb import TvdbClient
from recommender.tmdb_client import (
    MOVIE_GENRE_IDS, TV_GENRE_IDS, CatalogTitle, TmdbClient, TmdbRateLimitError,
)
from recommender.language_catalog import LANGUAGE_OPTIONS, LANGUAGES
from recommender.catalog_finder import (
    LANGUAGE_MIN_IMDB_VOTES, FindCriteria, PERIOD_OPTIONS, RATING_OPTIONS, SORT_OPTIONS,
    find_unwatched_titles, next_classics_set,
)

def _events_loader_fallback() -> list:
    events = load_events(config.EVENT_DB_PATH)
    # An initialized event store is authoritative even when empty: setup
    # records zero-event imports. Only fall back to parsing exports when there
    # is no event store at all — the database file can exist without one,
    # since query history creates it for its own tables.
    if not events and not has_event_store(config.EVENT_DB_PATH):
        from recommender.setup import load_platform_events_from_exports
        return load_platform_events_from_exports(fail_on_error=False)
    return events

log = logging.getLogger("recommender.web")

app = Flask(__name__, template_folder="templates")
app.secret_key = os.environ.get("STREAMLINE_SECRET_KEY") or secrets.token_hex(32)
setup_logging()

# ── Shared context (read-only after build; rebuilt on config change) ──────────
_ctx: RecommendContext | None = None
_ctx_lock = threading.Lock()
_ctx_built_from: tuple | None = None
_config_reload_pending = False

# Only one release refresh runs at a time. Pages keep rendering cached data
# while this job works in the background.
_shows_job_id: str | None = None
_shows_job_lock = threading.Lock()

# The IMDb ratings refresh is checked at most this often, so a page load costs
# one timestamp comparison and a failed download is retried hourly, not per request.
IMDB_REFRESH_CHECK_SECONDS = 3600
_imdb_job_id: str | None = None
_imdb_next_check_at = 0.0
_imdb_job_lock = threading.Lock()

# Daily backups: a background thread checks hourly while the app runs, and the
# Settings button starts one at once. One backup job at a time.
BACKUP_CHECK_SECONDS = 3600
_backup_job_id: str | None = None
_backup_job_lock = threading.Lock()
_backup_timer_started = False

# One language-list build at a time, started when Find asks for a language
# whose saved list is missing or a day old. Same hourly check as IMDb ratings.
_language_job_id: str | None = None
_language_next_check_at = 0.0
_language_job_lock = threading.Lock()

# ── User store initialization ─────────────────────────────────────────────────
# Run once per process. ensure_user_store does IF-NOT-EXISTS DDL + migration
# checks — cheap but not free. A flag prevents the overhead on every request.
_user_store_ready = False
_user_store_lock = threading.Lock()


def _ensure_user_store_once() -> None:
    global _user_store_ready
    if _user_store_ready:
        return
    with _user_store_lock:
        if _user_store_ready:
            return
        user_store.ensure_user_store(config.EVENT_DB_PATH, config.FEEDBACK_PATH)
        _user_store_ready = True


def _setup_outputs_mtime() -> tuple | None:
    """When setup last wrote the files the shared context is built from."""
    try:
        times = [Path(config.WATCH_INDEX_PATH).stat().st_mtime, Path(config.TASTE_PROFILE_PATH).stat().st_mtime]
    except OSError:
        return None
    structured = Path(config.STRUCTURED_TASTE_PROFILE_PATH)
    # Written after the prose profile, so a request in between must not keep the old one.
    times.append(structured.stat().st_mtime if structured.exists() else None)
    return tuple(times)


def _get_context() -> RecommendContext:
    """The shared context, rebuilt when a setup run (anywhere) has rewritten its files."""
    global _ctx, _ctx_built_from
    with _ctx_lock:
        built_from = _setup_outputs_mtime()
        if _ctx is None or built_from != _ctx_built_from:
            _ctx = _build_context()
            _ctx_built_from = built_from
    return _ctx


def _build_context() -> RecommendContext:
    index_path = Path(config.WATCH_INDEX_PATH)
    profile_path = Path(config.TASTE_PROFILE_PATH)
    if not index_path.exists() or not profile_path.exists():
        raise RuntimeError("Run ./recommend setup before starting the web UI.")

    structured_profile = load_structured_profile(config.STRUCTURED_TASTE_PROFILE_PATH)
    return RecommendContext(
        taste_profile=profile_path.read_text(),
        watch_index=wi.load(config.WATCH_INDEX_PATH),
        tmdb_client=TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR),
        llm=create_client(),
        cache_dir=config.ENRICHMENT_CACHE_DIR,
        _events_loader=_events_loader_fallback,
        providers_cache_dir=config.PROVIDERS_CACHE_DIR,
        watch_region=config.WATCH_REGION,
        streaming_platforms=list(config.STREAMING_PLATFORMS),
        structured_profile=structured_profile,
    )


def _get_job_context() -> RecommendContext:
    """Shallow-copy the shared context with a fresh LLM client per job.

    This gives each background job its own UsageStats without creating a new
    TMDB client or reloading the watch index.
    """
    ctx = copy(_get_context())
    ctx.llm = create_client()
    ctx.user_state = _load_user_state()
    return ctx


# ── Background job: recommendation query ─────────────────────────────────────

def _recent_search_titles(query: str) -> set[str]:
    """Titles from recent searches, to keep out of this one. Never blocks a search."""
    try:
        return query_history.recent_titles(query)
    except Exception as exc:
        log.warning("Could not read recent searches: %s", exc)
        return set()


def _run_recommend_job(query: str) -> dict:
    ctx = _get_job_context()
    results = ask(query, ctx, exclude_titles=_recent_search_titles(query))
    items = _build_result_items(results, ctx)
    try:
        query_history.record(query, items, ctx.llm.provider, ctx.llm.usage.summary())
    except Exception as exc:
        # A finished recommendation is never lost to a history write. The store
        # is SQLite on a file two processes share, so a busy database or a
        # failed legacy import must not turn results into an error page.
        log.warning("Failed to persist query history for %r: %s", query, exc)
    return {"items": items, "query": query}


def _run_wizard_recommend_job(intent_dict: dict, context_note: str, summary: str,
                              exclude: list[str] | None = None) -> dict:
    from recommender.query_engine import QueryIntent
    ctx = _get_job_context()
    intent = QueryIntent(**intent_dict)
    # Use the human-readable recap as the query so semantic suggestions and the
    # ranker stay tied to the wizard answers rather than an empty string.
    results = ask(summary, ctx, intent_override=intent, context_note=context_note,
                  exclude_titles=set(exclude or ()) | _recent_search_titles(summary))
    items = _build_result_items(results, ctx)
    label = _wizard_label(summary)
    try:
        query_history.record(
            label, items, ctx.llm.provider, ctx.llm.usage.summary(),
            metadata={
                "source": "wizard",
                "label": label,
                "summary": summary,
                "intent_dict": intent_dict,
                "context_note": context_note,
            },
        )
    except Exception as exc:
        log.warning("Failed to persist wizard history: %s", exc)
    return {"items": items, "query": summary, "summary": summary,
            "intent_dict": intent_dict, "context_note": context_note}


def _wizard_label(summary: str, max_len: int = 60) -> str:
    """Build a compact ASCII history label from a wizard recap summary."""
    text = " ".join((summary or "").split()) or "guided pick"
    label = f"Mood Match - {text}"
    if len(label) > max_len:
        label = label[: max_len - 3].rstrip() + "..."
    return label


def _safe_intent_dict(raw) -> dict:
    """Parse posted intent into a normalized full intent dict.

    Accepts a JSON string or an already-parsed dict. Routes untrusted form data
    through ``_safe_query_intent`` so missing/extra fields are corrected and a
    full, valid intent dict is returned. Raises ``ValueError`` when the payload
    is absent or not a JSON object.
    """
    if isinstance(raw, dict):
        data = raw
    else:
        if not raw or not str(raw).strip():
            raise ValueError("missing intent payload")
        data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("intent payload must be an object")
    return asdict(_safe_query_intent(data))


def _build_result_items(results: list, ctx: RecommendContext) -> list[dict]:
    items = []
    us = _load_user_state()
    for r in results:
        # A ranked pick carries its own TMDB ID; searching by title could land
        # on another title with the same name. Picks without one (title
        # verdicts, "why not") still fall back to the title search.
        tmdb_id_val = getattr(r, "tmdb_id", None)
        if not tmdb_id_val:
            meta = ctx.tmdb_client.get_metadata(r.title, r.content_type)
            tmdb_id_val = meta.tmdb_id if meta else None
        poster = _get_poster_url(tmdb_id_val, r.content_type) if tmdb_id_val else None
        tmdb_url = ""
        imdb_url = ""
        if tmdb_id_val:
            tmdb_type = "tv" if r.content_type == "tv" else "movie"
            tmdb_url = f"https://www.themoviedb.org/{tmdb_type}/{tmdb_id_val}"
            cache_path = Path(config.CACHE_DIR) / r.content_type / f"{tmdb_id_val}.json"
            if cache_path.exists():
                raw = json.loads(cache_path.read_text())
                imdb_id = raw.get("imdb_id")
                if imdb_id:
                    imdb_url = f"https://www.imdb.com/title/{imdb_id}/"
            if not imdb_url:
                from urllib.parse import quote
                imdb_url = f"https://www.imdb.com/find/?q={quote(r.title)}"
        state = _title_state(r.title, r.content_type, us, tmdb_id_val)
        items.append({
            "title": r.title,
            "content_type": r.content_type,
            "score": r.score,
            "vote_average": r.vote_average,
            "rating_source": r.rating_source,
            "genres": r.genres[:3],
            "explanation": r.explanation,
            "streaming_providers": _with_plex(
                _consolidate_providers(r.streaming_providers)[:4], tmdb_id_val, r.content_type),
            "poster": poster,
            "tmdb_url": tmdb_url,
            "imdb_url": imdb_url,
            "tmdb_id": tmdb_id_val,
            "user_state": state,
            "not_on_platforms": list(getattr(r, "not_on_platforms", []) or []),
        })
    return items


# ── Helpers ───────────────────────────────────────────────────────────────────

def _norm_title(title: str) -> str:
    """Normalize a title for dedup (same rule as user_store._normalize)."""
    title = title.lower()
    title = re.sub(r'\s*\([^)]*\)', '', title)
    return title.strip()


def _title_matches_legacy_entry(entry_title: str, meta_title: str) -> bool:
    """Return True when alternate-type metadata is title-compatible with an old index entry."""
    entry_norm = _norm_title(entry_title)
    meta_norm = _norm_title(meta_title)
    if not entry_norm or not meta_norm:
        return False
    if entry_norm == meta_norm:
        return True
    if len(meta_norm) < 4:
        return False
    return meta_norm in entry_norm


def _can_use_alternate_title_cache(watch_index, tmdb_id: int, alt_ct: str, alt_title: str) -> bool:
    """Allow alternate-type title details only for typed or title-compatible legacy entries."""
    if (alt_ct, tmdb_id) in getattr(watch_index, "tmdb_keys", set()):
        return True
    return any(
        e.get("tmdb_id") == tmdb_id and _title_matches_legacy_entry(e.get("title", ""), alt_title)
        for e in getattr(watch_index, "entries", [])
    )


def _load_enrichments() -> dict[str, str]:
    index_path = Path(config.ENRICHMENT_CACHE_DIR) / "index.json"
    if index_path.exists():
        return json.loads(index_path.read_text())
    return {}


def _md_to_html(text: str) -> str:
    html = str(escape(text))
    html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', html)
    html = re.sub(r'\*(.+?)\*', r'<em>\1</em>', html)
    paragraphs = re.split(r'\n\s*\n', html)
    html = ''.join(f'<p>{p.strip()}</p>' for p in paragraphs if p.strip())
    return Markup(html)


def _get_tmdb_overview(tmdb_id: int, content_type: str) -> str | None:
    cache_path = Path(config.CACHE_DIR) / content_type / f"{tmdb_id}.json"
    if cache_path.exists():
        return json.loads(cache_path.read_text()).get("overview") or None
    return None


def _get_poster_url(tmdb_id: int, content_type: str, size: str = "w300") -> str | None:
    cache_path = Path(config.CACHE_DIR) / content_type / f"{tmdb_id}.json"
    if cache_path.exists():
        data = json.loads(cache_path.read_text())
        poster = data.get("poster_path")
        if poster:
            return f"https://image.tmdb.org/t/p/{size}{poster}"
    return None


def _get_recent_posters(entries: list[dict], limit: int = 24) -> list[dict]:
    posters = []
    for e in entries:
        tmdb_id = e.get("tmdb_id")
        ct = e.get("content_type", "movie")
        if not tmdb_id:
            continue
        url = _get_poster_url(tmdb_id, ct, "w185")
        if url:
            posters.append({"title": e["title"], "poster": url, "tmdb_id": tmdb_id, "content_type": ct})
        if len(posters) >= limit:
            break
    return posters


def _show_page_data() -> tuple[list[dict], list[dict], dict[str, list[dict]]]:
    """Build the On Deck view model entirely from local state."""
    ctx = _get_context()
    _ensure_user_store_once()
    archive_entries = show_tracker.merge_archive_entries(
        list(ctx.watch_index.entries),
        user_store.list_manual_archive(config.EVENT_DB_PATH),
    )
    tracking_rows = user_store.list_show_tracking(config.EVENT_DB_PATH)
    sections = show_tracker.build_sections(
        archive_entries,
        tracking_rows,
        show_tracker.load_snapshots(config.RELEASE_CACHE_DIR),
        today=datetime.now(ZoneInfo("America/Chicago")).date(),
        lookback_days=config.RETURNING_SHOWS_LOOKBACK_DAYS,
        now=datetime.now(timezone.utc),
    )
    return archive_entries, tracking_rows, sections


def _run_show_refresh(
    archive_entries: list[dict],
    tracking_rows: list[dict],
    job=None,
) -> dict:
    client = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)

    def report(completed: int, total: int) -> None:
        if job is not None:
            job.progress = (completed, total)

    return show_tracker.refresh_release_cache(
        archive_entries,
        tracking_rows,
        client,
        config.RELEASE_CACHE_DIR,
        progress=report,
        lookback_days=config.RETURNING_SHOWS_LOOKBACK_DAYS,
        tvdb=TvdbClient(config.TVDB_CACHE_DIR, config.TVDB_API_KEY) if config.TVDB_API_KEY else None,
    )


def _ensure_imdb_refresh() -> None:
    """Start a background IMDb ratings refresh when the local copy is a day old.

    Pages keep using the current copy, or TMDB ratings when there is none,
    until the new copy is complete and swapped in.
    """
    global _imdb_job_id, _imdb_next_check_at
    now = time.time()
    with _imdb_job_lock:
        if now < _imdb_next_check_at:
            return
        if _imdb_job_id:
            current = job_registry.get(_imdb_job_id)
            if current and current.status in ("pending", "running"):
                return
        _imdb_next_check_at = now + IMDB_REFRESH_CHECK_SECONDS
        if not imdb_ratings.refresh_is_due(config.IMDB_RATINGS_DB_PATH):
            return
        _imdb_job_id = job_registry.submit(
            imdb_ratings.refresh, config.IMDB_RATINGS_DB_PATH,
            label=imdb_ratings.REFRESH_JOB_LABEL,
        )


def _start_backup(force: bool = False) -> str | None:
    """Start a backup job when one is due (or forced); returns the running job's id."""
    global _backup_job_id
    with _backup_job_lock:
        if _backup_job_id:
            current = job_registry.get(_backup_job_id)
            if current and current.status in ("pending", "running"):
                return _backup_job_id
        if not force and not backup.is_due():
            return None
        _backup_job_id = job_registry.submit(backup.make_backup, label=backup.JOB_LABEL)
        return _backup_job_id


def _backup_timer() -> None:
    while True:
        try:
            _start_backup()
        except Exception:
            log.exception("Failed to start the daily backup")
        time.sleep(BACKUP_CHECK_SECONDS)


def _backup_running() -> bool:
    current = job_registry.get(_backup_job_id) if _backup_job_id else None
    return bool(current and current.status in ("pending", "running"))


def _run_language_build(language: str, job=None) -> int:
    client = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)

    def report(completed: int, total: int) -> None:
        if job is not None:
            job.progress = (completed, total)

    return language_catalog.build(
        client, language, config.IMDB_RATINGS_DB_PATH, config.FIND_CACHE_DIR, progress=report)


def _ensure_language_list_build(language: str):
    """Start or return the background build of a language list when one is due.

    Returns the running Job; the failed Job until its hourly retry, so Find
    can say the build failed rather than that it is still running; or None.
    Waits for IMDb ratings to exist first, and checks again on the next
    request rather than an hour later, since the IMDb refresh that unblocks
    it takes seconds.
    """
    global _language_job_id, _language_next_check_at
    now = time.time()
    with _language_job_lock:
        current = job_registry.get(_language_job_id) if _language_job_id else None
        if current and current.status in ("pending", "running"):
            return current
        if now < _language_next_check_at:
            return current if current and current.status == "error" else None
        if not config.TMDB_API_KEY:
            return None
        if imdb_ratings.refreshed_at(config.IMDB_RATINGS_DB_PATH) is None:
            return None
        _language_next_check_at = now + IMDB_REFRESH_CHECK_SECONDS
        if not language_catalog.build_is_due(config.FIND_CACHE_DIR, language):
            return None
        _language_job_id = job_registry.submit(
            _run_language_build, language,
            label=language_catalog.BUILD_JOB_LABEL, pass_job=True,
        )
        return job_registry.get(_language_job_id)


def _ensure_show_refresh(archive_entries: list[dict], tracking_rows: list[dict]) -> str | None:
    """Start or reuse the single background release-refresh job."""
    global _shows_job_id
    if not config.TMDB_API_KEY:
        return None
    if not show_tracker.refresh_is_due(
        archive_entries,
        tracking_rows,
        config.RELEASE_CACHE_DIR,
    ):
        return None

    with _shows_job_lock:
        if _shows_job_id:
            current = job_registry.get(_shows_job_id)
            if current and current.status in ("pending", "running"):
                return _shows_job_id
            if not show_tracker.refresh_is_due(
                archive_entries,
                tracking_rows,
                config.RELEASE_CACHE_DIR,
            ):
                _shows_job_id = None
                return None
        _shows_job_id = job_registry.submit(
            _run_show_refresh,
            archive_entries,
            tracking_rows,
            label="refreshing show releases",
            pass_job=True,
        )
        return _shows_job_id


def _show_sections_with_refresh() -> tuple[dict[str, list[dict]], str | None]:
    """Load On Deck and start a release refresh if one is due.

    /shows and the /api/ endpoints both go through here, so a dashboard that
    only polls the API keeps the release cache exactly as fresh as the page.
    """
    archive_entries, tracking_rows, sections = _show_page_data()
    job_id = _ensure_show_refresh(archive_entries, tracking_rows)
    return sections, job_id


@app.template_filter("rating_label")
def _rating_label(value: float | None, source: str | None = None) -> str:
    """Name the rating's source, since IMDb and TMDB scores are not interchangeable."""
    if not value:
        return ""
    return f"{'IMDb' if source == 'imdb' else 'TMDB'} {value:.1f}"


@app.template_filter("human_date")
def _human_date(value: str | None) -> str:
    """Render an ISO date as "14 Jan 2026" for use in running text."""
    if not value:
        return ""
    try:
        parsed = datetime.strptime(value[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return value
    return f"{parsed.day} {parsed.strftime('%b %Y')}"


@app.template_filter("release_time")
def _release_time(value: str | None) -> str:
    """Render an ISO datetime's clock time as "8 PM" or "8:30 PM"."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    hour = parsed.hour % 12 or 12
    minutes = f":{parsed.minute:02d}" if parsed.minute else ""
    return f"{hour}{minutes} {'AM' if parsed.hour < 12 else 'PM'}"


@app.template_filter("run_time")
def _run_time(epoch: float | None) -> str:
    """A setup run's start or end in Central time, as "Sun Oct 18, 4:05 AM"."""
    if not epoch:
        return ""
    moment = datetime.fromtimestamp(epoch, ZoneInfo("America/Chicago"))
    return f"{moment:%a %b} {moment.day}, {moment.hour % 12 or 12}:{moment:%M} {moment:%p}"


@app.template_filter("run_length")
def _run_length(status: dict | None) -> str:
    """How long a run took, or has taken so far, as "42 sec" or "1 hr 5 min"."""
    if not status or not status.get("started_at"):
        return ""
    seconds = int((status.get("finished_at") or time.time()) - status["started_at"])
    if seconds < 60:
        return f"{seconds} sec"
    minutes = seconds // 60
    return f"{minutes // 60} hr {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def _length_of(content_type: str, raw: dict) -> tuple[str, int]:
    """How much of an evening a title asks for, as a label and a sort key.

    A film is a single sitting, so its runtime is both. A series is a
    commitment, so the label counts seasons and episodes -- the terms a
    decision is actually made in -- while the sort key approximates the whole
    thing in minutes so films and series can be ranked against each other.
    """
    if content_type == "tv":
        seasons = raw.get("number_of_seasons") or 0
        episodes = raw.get("number_of_episodes") or 0
        if not (seasons or episodes):
            return "", 0
        parts = []
        if seasons:
            parts.append(f"{seasons} season" + ("s" if seasons != 1 else ""))
        if episodes:
            parts.append(f"{episodes} episode" + ("s" if episodes != 1 else ""))
        runs = raw.get("episode_run_time") or []
        per_episode = runs[0] if runs else 45
        return " · ".join(parts), episodes * per_episode
    runtime = raw.get("runtime") or 0
    if not runtime:
        return "", 0
    return f"{runtime} min", runtime


def _waiting_label(saved_at: str | None) -> tuple[str, int]:
    """How long a title has sat unwatched, as a label and a day count.

    Most visits to the watchlist end in "nothing tonight", so the page has to
    make rejection easy. Age is the fact that does it: a title that has waited
    eight months is usually a title to let go of.
    """
    if not saved_at:
        return "", 0
    try:
        parsed = datetime.strptime(saved_at[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return "", 0
    days = max(0, (datetime.now() - parsed).days)
    if days < 1:
        return "saved today", 0
    if days == 1:
        return "saved yesterday", 1
    if days < 7:
        return f"saved {days} days ago", days
    if days < 60:
        weeks = days // 7
        return f"saved {weeks} week" + ("s" if weeks != 1 else "") + " ago", days
    months = days // 30
    if months < 24:
        return f"saved {months} month" + ("s" if months != 1 else "") + " ago", days
    years = days // 365
    return f"saved {years} year" + ("s" if years != 1 else "") + " ago", days


def _shows_checked_label() -> str | None:
    """Human phrasing for when the release cache was last fully refreshed."""
    checked_at = show_tracker.last_refresh_at(config.RELEASE_CACHE_DIR)
    if not checked_at:
        return None
    minutes = int((datetime.now(timezone.utc) - checked_at).total_seconds() // 60)
    if minutes < 1:
        return "checked just now"
    if minutes < 60:
        return f"checked {minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"checked {hours}h ago"
    days = hours // 24
    return "checked yesterday" if days == 1 else f"checked {days}d ago"


def _normalize_progress(progress) -> tuple[int, int] | None:
    """Accept only a usable (completed, total) pair so templates can trust it."""
    if not isinstance(progress, (tuple, list)) or len(progress) != 2:
        return None
    completed, total = progress
    if not isinstance(completed, int) or not isinstance(total, int) or total <= 0:
        return None
    return min(completed, total), total


_SOON_SORTS = ("soonest", "latest")


def _soon_sort() -> str:
    """Which direction Coming soon is sorted. Whitelisted; soonest by default."""
    requested = request.args.get("soon", "soonest")
    return requested if requested in _SOON_SORTS else "soonest"


def _split_coming_soon(coming_soon: list[dict], sort: str) -> tuple[list[dict], list[dict]]:
    """Separate dated from undated shows, sorting only the dated ones.

    An undated show carries no schedule to sort by, so it is grouped
    separately rather than sorted into the calendar under a blank date.
    Dated shows sort by their release moment in Central time when known (an
    Apple show comes out the evening before its listed date), else by date.
    """
    dated = [show for show in coming_soon if show.get("next_air_date")]
    undated = [show for show in coming_soon if not show.get("next_air_date")]
    dated.sort(
        key=lambda show: (show.get("next_released_at") or "")[:16] or f"{show['next_air_date']}T00:00",
        reverse=(sort == "latest"),
    )
    undated.sort(key=lambda show: (show.get("title") or "").lower())
    return dated, undated


def _render_shows_content(
    sections: dict[str, list[dict]],
    job_id: str | None,
    refreshing: bool,
    refresh_error: str | None,
    progress=None,
    template: str = "_shows_content.html",
) -> str:
    _attach_show_providers(sections)
    soon_sort = _soon_sort()
    soon_dated, soon_undated = _split_coming_soon(sections["coming_soon"], soon_sort)
    return render_template(
        template,
        sections=sections,
        job_id=job_id,
        refreshing=refreshing,
        refresh_error=refresh_error,
        progress=_normalize_progress(progress),
        checked_label=_shows_checked_label(),
        soon_sort=soon_sort,
        soon_dated=soon_dated,
        soon_undated=soon_undated,
    )


def _row_removed(sections: dict[str, list[dict]]) -> str:
    """Drop the acted-on row and let the list close up over it.

    The response carries no replacement row, so HTMX removes the target. Only
    the out-of-band counters come back, rendered from freshly read state.
    """
    return render_template(
        "_show_counts_oob.html",
        sections=sections,
        checked_label=_shows_checked_label(),
    )


def _is_htmx() -> bool:
    return request.headers.get("HX-Request") == "true"


def _find_show_card(sections: dict[str, list[dict]], section: str, tmdb_id: int) -> dict | None:
    return next((card for card in sections[section] if card["tmdb_id"] == tmdb_id), None)


def _show_action_id() -> int:
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not tmdb_id or tmdb_id <= 0:
        raise ValueError("Missing TMDB show ID")
    return tmdb_id


def _profile_built_at() -> str | None:
    path = Path(config.TASTE_PROFILE_PATH)
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


# ── CSRF ──────────────────────────────────────────────────────────────────────

def _get_csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return session["csrf_token"]


def _csrf_valid() -> bool:
    expected = session.get("csrf_token")
    if not expected:
        return False
    submitted = (
        request.form.get("_csrf_token")
        or request.headers.get("X-CSRF-Token")
    )
    return submitted == expected


@app.context_processor
def _inject_csrf() -> dict:
    return {"csrf_token": _get_csrf_token()}


@functools.cache
def _app_version() -> str:
    """The running version: set by the Docker build, else from git, else "unknown"."""
    version = os.environ.get("STREAMLINE_VERSION", "").strip()
    if not version:
        try:
            version = subprocess.run(
                # The git checkout holding the code, which is not the app home.
                ["git", "describe", "--tags", "--always"], cwd=Path(config.__file__).parent,
                capture_output=True, text=True, timeout=5, check=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            version = ""
    # The Docker build passes the full commit; seven characters are enough to tell builds apart.
    return re.sub(r"\b([0-9a-f]{7})[0-9a-f]{33}\b", r"\1", version) or "unknown"


@app.context_processor
def _inject_footer() -> dict:
    provider = config.LLM_PROVIDER
    models = config.LLM_MODELS.get(provider, {})
    reason_model = models.get("reason", "")
    return {
        "footer_provider": provider,
        "footer_model": reason_model,
        "footer_profile_built_at": _profile_built_at(),
        "footer_version": _app_version(),
    }


@app.context_processor
def _inject_watchlist_count() -> dict:
    try:
        _ensure_user_store_once()
        items = user_store.list_saved_titles(config.EVENT_DB_PATH, status="watchlist")
        return {"watchlist_count": len(items)}
    except Exception:
        return {"watchlist_count": 0}


# ── Auth ──────────────────────────────────────────────────────────────────────

def _api_token_valid() -> bool:
    """Accept STREAMLINE_API_TOKEN as a bearer token, for reads of /api/ only.

    The token lets a dashboard hold a credential that cannot change settings
    or delete data, which the password can.
    """
    token = os.environ.get("STREAMLINE_API_TOKEN", "").strip()
    if not token or request.method != "GET" or not request.path.startswith("/api/"):
        return False
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not supplied:
        return False
    return hmac.compare_digest(supplied.strip().encode(), token.encode())


PLEX_WEBHOOK_PATH = "/plex/webhook"


def _plex_webhook_token_valid() -> bool:
    """Accept PLEX_WEBHOOK_TOKEN from the query string, the only place Plex can put it."""
    token = config.PLEX_WEBHOOK_TOKEN.strip()
    supplied = request.args.get("token", "")
    if not token or not supplied:
        return False
    return hmac.compare_digest(supplied.encode(), token.encode())


@app.before_request
def _start_backup_timer() -> None:
    """Start the daily backup thread with the first request (gunicorn and the dev server alike)."""
    global _backup_timer_started
    if _backup_timer_started or app.testing:
        return
    _backup_timer_started = True
    threading.Thread(target=_backup_timer, daemon=True, name="backup-timer").start()


@app.before_request
def _check_auth() -> Response | None:
    password = os.environ.get("STREAMLINE_PASSWORD", "").strip()
    if not password:
        return None
    if request.path == "/healthz":
        return None
    if request.path == PLEX_WEBHOOK_PATH:
        # Plex cannot log in; the route checks its own token.
        return None
    if _api_token_valid():
        return None
    auth = request.authorization
    if auth and auth.password == password:
        return None
    return Response(
        "Authentication required",
        401,
        {"WWW-Authenticate": 'Basic realm="Streamline"'},
    )


# ── CSRF guard ────────────────────────────────────────────────────────────────

@app.before_request
def _check_csrf() -> tuple | None:
    if request.method not in ("POST", "DELETE", "PUT", "PATCH"):
        return None
    if request.path == PLEX_WEBHOOK_PATH:
        # Plex has no session to carry a CSRF token; the route checks its own token.
        return None
    if not _csrf_valid():
        log.warning("CSRF validation failed for %s %s", request.method, request.path)
        return "Invalid or missing CSRF token", 403
    return None


# ── First run ─────────────────────────────────────────────────────────────────

# Pages that work before the library is built; everything else needs it.
_PRE_SETUP_PATHS = ("/settings", "/setup/", "/static/", "/healthz", PLEX_WEBHOOK_PATH,
                    "/api/", "/logs", "/help", "/status")


def _is_set_up() -> bool:
    return Path(config.WATCH_INDEX_PATH).exists() and Path(config.TASTE_PROFILE_PATH).exists()


@app.before_request
def _send_to_first_run() -> Response | None:
    if _is_set_up() or request.path.startswith(_PRE_SETUP_PATHS):
        return None
    target = url_for("settings_page") + "#get-started"
    if request.headers.get("HX-Request"):
        # A swapped-in fragment can't redirect the page; HTMX does it on this header.
        return Response(status=204, headers={"HX-Redirect": target})
    return redirect(target)


# ── Plex webhook ──────────────────────────────────────────────────────────────

_plex_client: plex.PlexClient | None = None
_plex_client_lock = threading.Lock()


def _get_plex_client() -> plex.PlexClient | None:
    """One client per process, so its show-ID cache lasts across webhooks."""
    global _plex_client
    with _plex_client_lock:
        if _plex_client is None:
            _plex_client = plex.client_from_config()
        return _plex_client


PLEX_LIBRARY_MAX_AGE_SECONDS = 600
PLEX_LIBRARY_RETRY_SECONDS = 60

# The TMDB IDs in the Plex library and the server's name, kept in memory. One
# gunicorn worker serves every page and the webhook, so this one copy is shared.
# "ids" is None until a fetch works; "failed_at" holds the time of the last
# failed fetch.
_plex_library: dict = {"ids": None, "name": "Plex", "fetched_at": 0.0, "failed_at": None}
_plex_library_lock = threading.Lock()


def _plex_library_ids() -> dict[str, set[int]] | None:
    """TMDB IDs in the Plex library by content type, or None when unknown.

    Fetches again once the copy is 10 minutes old, and waits 1 minute after a
    failed fetch. A failed refetch keeps the last good copy.
    """
    client = _get_plex_client()
    if client is None:
        return None
    with _plex_library_lock:
        now = time.monotonic()
        state = _plex_library
        if state["ids"] is not None and now - state["fetched_at"] < PLEX_LIBRARY_MAX_AGE_SECONDS:
            return state["ids"]
        if state["failed_at"] is not None and now - state["failed_at"] < PLEX_LIBRARY_RETRY_SECONDS:
            return state["ids"]
        try:
            name = client.server_name()
            state["ids"] = client.library_tmdb_ids()
            state["name"] = name
            state["fetched_at"] = now
            state["failed_at"] = None
        except plex.PlexError as exc:
            log.warning("Failed to read the Plex library: %s", exc)
            state["failed_at"] = now
        return state["ids"]


def _clear_plex_library() -> None:
    with _plex_library_lock:
        _plex_library.update(ids=None, name="Plex", fetched_at=0.0, failed_at=None)


def _with_plex(providers: list[str], tmdb_id: int | None, content_type: str | None) -> list[str]:
    """Put the Plex server's name first when the title is in its library, within the four slots.

    The name is the server's own, so it never collides with TMDB's separate
    "Plex" streaming service, which stays in the list as its own entry.
    """
    if not (tmdb_id and content_type):
        return providers
    ids = _plex_library_ids()
    if ids is None or tmdb_id not in ids.get(content_type, ()):
        return providers
    label = _plex_library["name"]
    return [label] + [name for name in providers if name != label][:3]


@app.route(PLEX_WEBHOOK_PATH, methods=["POST"])
def plex_webhook() -> Response | tuple:
    if not _plex_webhook_token_valid():
        return "Forbidden", 403
    try:
        payload = json.loads(request.form.get("payload", ""))
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return "Missing or malformed payload", 400
    try:
        result = plex.handle_webhook(payload, config.EVENT_DB_PATH, _get_plex_client())
    except plex.PayloadError as exc:
        return f"Malformed payload: {exc}", 400
    except sqlite3.Error:
        log.exception("Failed to save a Plex play")
        return "Failed to save the play", 500
    if payload.get("event") == plex.LIBRARY_NEW_EVENT:
        _clear_plex_library()
    return jsonify(result)


# ── Routes ────────────────────────────────────────────────────────────────────

# Calm strength labels for a cluster's weight, strongest first: (floor, dots, label).
_TASTE_STRENGTHS = [
    (0.9, 5, "Your biggest love"),
    (0.45, 4, "A big favourite"),
    (0.3, 3, "Regular habit"),
    (0.22, 2, "A soft spot"),
    (0.0, 1, "Now and then"),
]


def _taste_strength(weight) -> dict | None:
    if not isinstance(weight, (int, float)):
        return None
    for floor, dots, label in _TASTE_STRENGTHS:
        if weight >= floor:
            return {"dots": dots, "label": label}
    return {"dots": 1, "label": _TASTE_STRENGTHS[-1][2]}


def _cluster_posters(titles: list[str], by_title: dict[str, dict], limit: int) -> list[dict]:
    """Posters for the first titles that are in the watch index and have cached art."""
    posters = []
    for title in titles:
        e = by_title.get(_norm_title(title))
        if not e or not e.get("tmdb_id"):
            continue
        ct = e.get("content_type", "movie")
        url = _get_poster_url(e["tmdb_id"], ct, "w185")
        if url:
            posters.append({"title": e["title"], "poster": url, "tmdb_id": e["tmdb_id"], "content_type": ct})
        if len(posters) >= limit:
            break
    return posters


_PROFILE_NOTE_HEADING = re.compile(
    r"^(?:clusters?|cluster overview|count check|summary|overview)\s*(?:\(.*\))?\s*:?$", re.IGNORECASE)


def _dashboard_clusters(taste_profile: str, structured_profile: dict | None,
                        entries: list[dict] | None = None, poster_limit: int = 5) -> list[dict]:
    """Home page clusters: the structured profile search uses, in its computed order.

    Structured clusters also carry a strength meter and a few posters from the
    watch index entries. Falls back to the prose profile's sections when no
    structured profile exists.
    """
    if structured_profile and structured_profile.get("clusters"):
        by_title: dict[str, dict] = {}
        for e in entries or []:
            by_title.setdefault(_norm_title(e.get("title", "")), e)
        clusters = []
        for c in structured_profile["clusters"]:
            titles = list(dict.fromkeys(list(c.get("representative_titles") or []) + list(c.get("members") or [])))
            posters = _cluster_posters(titles, by_title, poster_limit)
            body = ""
            if c.get("description"):
                body += "<p>" + str(escape(c["description"])) + "</p>"
            elif c.get("positive_traits"):
                body += "<p>" + str(escape("; ".join(c["positive_traits"]).capitalize())) + ".</p>"
            if c.get("representative_titles"):
                body += ("<p><em>For example:</em> "
                         + str(escape(", ".join(c["representative_titles"][:6]))) + "</p>")
            clusters.append({
                "heading": c.get("name") or c["label"],
                "body_html": Markup(body),
                "description": c.get("description") or "",
                "strength": _taste_strength(c.get("weight")),
                "posters": posters,
                "more": max(len(titles) - len(posters), 0),
            })
        return clusters

    clusters = []
    current_cluster = None
    for line in taste_profile.split("\n"):
        if line.startswith("## "):
            if current_cluster:
                clusters.append(current_cluster)
            heading = line[3:].strip()
            heading = re.sub(r'^CLUSTER\s+[A-Z0-9]+:\s*', '', heading)
            # The AI's working notes ("Count check", "Clusters (largest first)") are not tastes.
            current_cluster = None if _PROFILE_NOTE_HEADING.match(heading) else {"heading": heading, "body": ""}
        elif current_cluster is not None:
            stripped = line.strip()
            if stripped == '---' or stripped.startswith('**Strength:'):
                continue
            current_cluster["body"] += line + "\n"
    if current_cluster:
        clusters.append(current_cluster)

    for c in clusters:
        c["body_html"] = _md_to_html(c["body"].strip())
    return clusters


def _not_for_you(titles: list[str], shown: int = 8) -> str:
    """One line naming the titles rated Less like this."""
    if not titles:
        return ""
    line = ", ".join(titles[:shown])
    if len(titles) > shown:
        line += f" and {len(titles) - shown} more"
    return line


@app.route("/")
def dashboard() -> str:
    ctx = _get_context()
    enrichments = _load_enrichments()
    entries = ctx.watch_index.entries
    tv_count = sum(1 for e in entries if e.get("content_type") == "tv")
    movie_count = sum(1 for e in entries if e.get("content_type") == "movie")

    clusters = _dashboard_clusters(ctx.taste_profile, ctx.structured_profile, entries)
    _ensure_user_store_once()
    not_for_you = _not_for_you(user_store.get_disliked_titles(config.EVENT_DB_PATH))

    posters = _get_recent_posters(entries, limit=30)
    recent_queries = query_history.load(limit=5)

    return render_template(
        "index.html",
        taste_profile=ctx.taste_profile,
        clusters=clusters,
        not_for_you=not_for_you,
        total=len(entries),
        tv_count=tv_count,
        movie_count=movie_count,
        enrichment_count=len(enrichments),
        posters=posters,
        recent_queries=recent_queries,
    )


# Exports whose watches carry real dates; Max has none, so its age can't be told.
_DATED_EXPORTS = ("netflix", "prime", "apple_tv", "disney")
EXPORT_AGING_DAYS = 14
EXPORT_STALE_DAYS = 60


def _export_ages(today: date | None = None) -> list[dict]:
    """How old each dated export is, judged by the newest watch in it, oldest first."""
    today = today or date.today()
    newest = event_store.newest_watch_by_provider(config.EVENT_DB_PATH, list(_DATED_EXPORTS))
    ages = []
    for provider, stamp in newest.items():
        newest_date = date.fromisoformat(stamp[:10])
        days_old = max((today - newest_date).days, 0)
        level = ("stale" if days_old > EXPORT_STALE_DAYS
                 else "aging" if days_old >= EXPORT_AGING_DAYS else "fresh")
        ages.append({"provider": provider, "label": PLATFORM_LABELS.get(provider, provider),
                     "newest": newest_date.isoformat(), "days_old": days_old, "level": level})
    ages.sort(key=lambda age: -age["days_old"])
    return ages


@app.route("/history")
def history() -> str:
    ctx = _get_context()
    enrichments = _load_enrichments()
    q = request.args.get("q", "").lower()
    ct_filter = request.args.get("type", "")
    sort = request.args.get("sort", "az")
    platform_filter = request.args.get("platform", "")
    rating_filter = request.args.get("rating", "")

    entries = list(ctx.watch_index.entries)

    # Union manual archive entries that aren't already in the watch index
    _ensure_user_store_once()
    manual = user_store.list_manual_archive(config.EVENT_DB_PATH)

    # Match a manual row to an existing entry by typed TMDB identity when it has
    # one (the schema's unique key), so same-title remakes/editions with distinct
    # ids stay distinct; fall back to (title, type) only for rows without an id.
    by_tmdb: dict[tuple[str, int], int] = {}
    by_title: dict[tuple[str, str], int] = {}
    for i, e in enumerate(entries):
        ct = e.get("content_type", "tv")
        tid = e.get("tmdb_id")
        if tid:
            by_tmdb.setdefault((ct, tid), i)
        by_title.setdefault((_norm_title(e.get("title", "")), ct), i)

    for m in manual:
        ct = m["content_type"]
        tid = m.get("tmdb_id")
        title_key = (_norm_title(m["title"]), ct)
        watched_at = m.get("watched_at", "")

        if tid and (ct, tid) in by_tmdb:
            target = by_tmdb[(ct, tid)]
        elif tid:
            target = None              # distinct id not present yet → new row
        elif title_key in by_title:
            target = by_title[title_key]
        else:
            target = None

        if target is None:
            entries.append({
                "title": m["title"],
                "content_type": ct,
                "tmdb_id": tid,
                "source": m["source"],
                # Manual additions are their own provider category (issue #37).
                "platforms": ["manual"],
                "last_watched": watched_at,
                "archive_watched_at": watched_at,
            })
            new_i = len(entries) - 1
            if tid:
                by_tmdb.setdefault((ct, tid), new_i)
            by_title.setdefault(title_key, new_i)
        else:
            # Fold the manual watch into the existing row rather than dropping it,
            # so the 'manual' source filter and recency sort both see it. Copy
            # first — the entry dict is shared with the cached watch index and
            # must not be mutated in place.
            merged = dict(entries[target])
            # The recency sort must see the index's real dates, not this mark's date.
            merged.setdefault("index_platforms", merged.get("platforms") or [])
            merged.setdefault("index_last_watched", merged.get("last_watched") or "")
            merged["archive_watched_at"] = max(merged.get("archive_watched_at") or "", watched_at)
            merged["platforms"] = sorted(set(merged.get("platforms") or []) | {"manual"})
            if watched_at > (merged.get("last_watched") or ""):
                merged["last_watched"] = watched_at
            entries[target] = merged

    # Source-provider options for the filter dropdown, computed over the full
    # set before filtering so every provider stays selectable.
    providers = sorted({p for e in entries for p in (e.get("platforms") or [])})

    if q:
        entries = [e for e in entries if q in e["title"].lower()]
    if ct_filter in ("tv", "movie"):
        entries = [e for e in entries if e.get("content_type") == ct_filter]
    if platform_filter:
        entries = [e for e in entries if platform_filter in (e.get("platforms") or [])]

    # Real watch dates only: downloads-list, Max and Seen It titles carry the
    # time setup ran, so without a real play they show no date and sort last.
    played = event_store.last_played(config.EVENT_DB_PATH)

    # Plex's index date may be a pre-cutoff test scrobble; its real plays come from last_played.
    undated = LIST_PLATFORMS | event_store.UNDATED_PROVIDERS | {"plex"}

    def _watched_on(e: dict) -> str:
        ct = e.get("content_type", "tv")
        other = "movie" if ct == "tv" else "tv"
        # Real plays, plus the date a watch was marked in the app ("" for Seen It).
        real = max(played.get((e["title"], ct)) or played.get((e["title"], other)) or "",
                   e.get("archive_watched_at") or "")
        platforms = e.get("index_platforms", e.get("platforms") or [])
        # With only dated sources, the index date is real and covers merged aliases.
        if platforms and not any(p in undated for p in platforms):
            return max(real, e.get("index_last_watched", e.get("last_watched")) or "")
        return real

    if sort == "recent":
        entries.sort(key=_watched_on, reverse=True)
    elif sort == "za":
        entries.sort(key=lambda e: e["title"].lower(), reverse=True)
    else:
        entries.sort(key=lambda e: e["title"].lower())
    us = _load_user_state()
    items = []
    for e in entries:
        class _M:
            pass
        m = _M()
        m.title = e["title"]
        m.content_type = e.get("content_type", "tv")
        m.tmdb_id = e.get("tmdb_id")
        items.append({
            "title": e["title"],
            "content_type": e.get("content_type", ""),
            "tmdb_id": e.get("tmdb_id"),
            "description": (
                enrichments.get(
                    enrichment_key_from_parts(e.get("content_type", "movie"), e.get("tmdb_id"), e["title"]),
                )
                or enrichments.get(e["title"], "")
                or (
                    _get_tmdb_overview(e["tmdb_id"], e.get("content_type", "movie"))
                    if e.get("tmdb_id") else None
                )
                or ""
            ),
            "poster": _get_poster_url(e.get("tmdb_id", 0), e.get("content_type", "movie"), "w185")
                      if e.get("tmdb_id") else None,
            "rating": us.get_rating(m),
            "platforms": e.get("platforms") or [],
            "last_watched": _watched_on(e),
        })

    # A followed show counts as loved, as on Rate It, unless it has a rating of its own.
    followed = {t["tmdb_id"] for t in user_store.list_show_tracking(config.EVENT_DB_PATH)
                if t["state"] == "following"}
    for it in items:
        it["loved"] = it["rating"] == user_store.RATING_MORE or (
            not it["rating"] and it["content_type"] == "tv" and it["tmdb_id"] in followed)
    if rating_filter in ("liked", "disliked"):
        # Old bookmarks and links keep working after the vocabulary change.
        rating_filter = user_store.normalize_rating(rating_filter)
    if rating_filter == user_store.RATING_MORE:
        items = [it for it in items if it["loved"]]
    elif rating_filter in user_store.RATINGS:
        items = [it for it in items if it["rating"] == rating_filter]
    elif rating_filter == "unrated":
        items = [it for it in items if not it["rating"] and not it["loved"]]

    total = len(items)
    ALLOWED_PAGE_SIZES = (30, 60, 120)
    # The archive opens as a poster wall, and 60 covers about a screen and a
    # half of it. Browsing a shelf wants to keep going, so the default page is
    # the largest of the three; the selector still offers the smaller ones.
    DEFAULT_PAGE_SIZE = 120
    try:
        per_page = int(request.args.get("per_page", str(DEFAULT_PAGE_SIZE)))
    except (ValueError, TypeError):
        per_page = DEFAULT_PAGE_SIZE
    if per_page not in ALLOWED_PAGE_SIZES:
        per_page = DEFAULT_PAGE_SIZE
    try:
        page = max(1, int(request.args.get("page", "1")))
    except (ValueError, TypeError):
        page = 1
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    start = (page - 1) * per_page
    paged_items = items[start : start + per_page]
    return render_template(
        "history.html",
        items=paged_items,
        q=q,
        ct_filter=ct_filter,
        sort=sort,
        platform_filter=platform_filter,
        rating_filter=rating_filter,
        providers=providers,
        platform_labels=PLATFORM_LABELS,
        total=total,
        page=page,
        total_pages=total_pages,
        per_page=per_page,
        export_ages=_export_ages(),
    )


@app.route("/shows")
def shows_page() -> str:
    sections, job_id = _show_sections_with_refresh()
    job = job_registry.get(job_id) if job_id else None
    return _render_shows_content(
        sections,
        job_id=job_id,
        refreshing=bool(job_id),
        refresh_error=None,
        progress=job.progress if job else None,
        template="shows.html",
    )


@app.route("/shows/coming-soon")
def coming_soon_section() -> str:
    """Re-render just the Coming soon section, for the sort control."""
    _, _, sections = _show_page_data()
    _attach_show_providers(sections)
    soon_sort = _soon_sort()
    soon_dated, soon_undated = _split_coming_soon(sections["coming_soon"], soon_sort)
    return render_template(
        "_shows_coming_soon.html",
        sections=sections,
        soon_sort=soon_sort,
        soon_dated=soon_dated,
        soon_undated=soon_undated,
    )


@app.route("/shows/jobs/<job_id>/poll")
def poll_shows_job(job_id: str) -> str:
    job = job_registry.get(job_id)
    _, _, sections = _show_page_data()
    if job and job.status in ("pending", "running"):
        return _render_shows_content(
            sections,
            job_id=job_id,
            refreshing=True,
            refresh_error=None,
            progress=job.progress,
        )

    refresh_error = None
    if job is None:
        refresh_error = "That refresh job is no longer available. Cached results are shown."
    elif job.status == "error":
        refresh_error = "The refresh failed. Cached results are still available."
    elif job.result and job.result.get("aborted"):
        refresh_error = "TMDB asked us to slow down. Cached results are shown."
    return _render_shows_content(
        sections,
        job_id=None,
        refreshing=False,
        refresh_error=refresh_error,
    )


@app.route("/shows/follow", methods=["POST"])
def follow_show() -> Response:
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    _, _, sections = _show_page_data()
    card = _find_show_card(sections, "might_be_back", tmdb_id)
    if card is None:
        return Response("Show is not available to follow", status=404)
    user_store.follow_show(
        config.EVENT_DB_PATH,
        card["title"],
        tmdb_id,
        tracking_from_season=card["season_number"],
    )
    if _is_htmx():
        return _row_removed(_show_page_data()[2])
    return redirect(url_for("shows_page"), code=303)


@app.route("/shows/follow-title", methods=["POST"])
def follow_show_from_title() -> Response:
    """Follow a watched show directly, without waiting for a release signal.

    Discovery only surfaces shows TMDB has already announced something for, so
    it cannot be the only way to say "tell me when this comes back."
    """
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    archive_entries, tracking_rows, _ = _show_page_data()
    entry = next(
        (
            candidate
            for candidate in archive_entries
            if candidate.get("tmdb_id") == tmdb_id
            and candidate.get("content_type") == "tv"
        ),
        None,
    )
    if entry is None:
        return Response("Show is not a watched TV title", status=404)
    if any(row["tmdb_id"] == tmdb_id for row in tracking_rows):
        return Response("Show is already tracked", status=409)

    snapshot = show_tracker.load_snapshot(config.RELEASE_CACHE_DIR, tmdb_id)
    season_number = show_tracker.next_unstarted_season(snapshot)
    if season_number is None:
        return Response("Show has no cached season to track from", status=404)

    user_store.follow_show(
        config.EVENT_DB_PATH,
        snapshot.get("title") or entry["title"],
        tmdb_id,
        tracking_from_season=season_number,
    )
    if _is_htmx():
        return render_template(
            "_track_state.html",
            tmdb_id=tmdb_id,
            tracking=_title_tracking_state(tmdb_id, "tv"),
        )
    return redirect(url_for("title_detail", tmdb_id=tmdb_id, type="tv"), code=303)


@app.route("/shows/ignore", methods=["POST"])
def ignore_show() -> Response:
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    _, _, sections = _show_page_data()
    card = _find_show_card(sections, "might_be_back", tmdb_id)
    if card is None:
        return Response("Show is not available to ignore", status=404)
    user_store.ignore_show(
        config.EVENT_DB_PATH,
        card["title"],
        tmdb_id,
        tracking_from_season=card["season_number"],
    )
    if _is_htmx():
        return _row_removed(_show_page_data()[2])
    return redirect(url_for("shows_page"), code=303)


@app.route("/shows/refollow", methods=["POST"])
def refollow_show() -> Response:
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    _, _, sections = _show_page_data()
    card = _find_show_card(sections, "ignored", tmdb_id)
    if card is None or not card.get("season_number"):
        return Response("Show has no cached regular season to follow", status=404)
    user_store.follow_show(
        config.EVENT_DB_PATH,
        card["title"],
        tmdb_id,
        tracking_from_season=card["season_number"],
    )
    if _is_htmx():
        return _row_removed(_show_page_data()[2])
    return redirect(url_for("shows_page"), code=303)


@app.route("/shows/caught-up", methods=["POST"])
def catch_up_show() -> Response:
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    _, _, sections = _show_page_data()
    card = _find_show_card(sections, "ready_now", tmdb_id)
    if card is None:
        return Response("Show has no aired episodes to mark caught up", status=404)
    user_store.mark_show_caught_up(
        config.EVENT_DB_PATH,
        tmdb_id,
        card["season_number"],
        card["latest_aired_episode"],
    )
    if _is_htmx():
        return _row_removed(_show_page_data()[2])
    return redirect(url_for("shows_page"), code=303)


@app.route("/shows/unfollow", methods=["POST"])
def unfollow_show() -> Response:
    try:
        tmdb_id = _show_action_id()
    except ValueError as exc:
        return Response(str(exc), status=400)
    _, tracking_rows, _ = _show_page_data()
    row = next(
        (
            tracked
            for tracked in tracking_rows
            if tracked["tmdb_id"] == tmdb_id and tracked.get("state") == "following"
        ),
        None,
    )
    if row is None:
        return Response("Show is not followed", status=404)
    user_store.ignore_show(config.EVENT_DB_PATH, row["title"], tmdb_id)
    if _is_htmx():
        return _row_removed(_show_page_data()[2])
    return redirect(url_for("shows_page"), code=303)


@app.route("/searches")
def searches() -> str:
    entries = query_history.load()
    us = _load_user_state()
    for e in entries:
        ts = e.get("timestamp", "")
        try:
            dt = datetime.fromisoformat(ts)
            now = datetime.now(timezone.utc)
            delta = now - dt
            if delta.days == 0:
                hours = delta.seconds // 3600
                if hours == 0:
                    minutes = delta.seconds // 60
                    e["timestamp_display"] = f"{minutes}m ago" if minutes > 0 else "just now"
                else:
                    e["timestamp_display"] = f"{hours}h ago"
            elif delta.days == 1:
                e["timestamp_display"] = "yesterday"
            elif delta.days < 7:
                e["timestamp_display"] = f"{delta.days}d ago"
            else:
                e["timestamp_display"] = dt.strftime("%b %d, %Y")
        except (ValueError, TypeError):
            e["timestamp_display"] = ts[:19]
        for r in e.get("results", []):
            r["user_state"] = _title_state(r["title"], r["content_type"], us, r.get("tmdb_id"))
    return render_template("searches.html", entries=entries)


@app.route("/searches/delete", methods=["DELETE"])
def delete_search():
    ts = request.args.get("ts", "")
    if not ts:
        return "", 400
    deleted = query_history.delete(ts)
    if not deleted:
        return "", 404
    return "", 200, {"HX-Redirect": "/searches"}


@app.route("/searches/clear", methods=["DELETE"])
def clear_searches():
    query_history.clear()
    return "", 200, {"HX-Redirect": "/searches"}


@app.route("/recommend", methods=["GET"])
def recommend_page() -> str:
    return render_template("recommend.html", query="")


@app.route("/recommend", methods=["POST"])
def recommend_post() -> str:
    _ensure_imdb_refresh()
    query = (request.form.get("query") or "").strip()
    is_htmx = request.headers.get("HX-Request") == "true"

    if not query:
        if is_htmx:
            return render_template("_results.html", results=None, query="", error=None)
        return render_template("recommend.html", query="")

    if is_htmx:
        job_id = job_registry.submit(_run_recommend_job, query, label="recommend")
        return render_template("_polling.html", job_id=job_id)

    # Non-HTMX: run synchronously and return full page
    try:
        ctx = _get_job_context()
        results = ask(query, ctx, exclude_titles=_recent_search_titles(query))
        items = _build_result_items(results, ctx)
        try:
            query_history.record(query, items, ctx.llm.provider, ctx.llm.usage.summary())
        except Exception as exc:
            log.warning("Failed to persist query history for %r: %s", query, exc)
        return render_template("recommend.html", query=query, results=items)
    except Exception as exc:
        log.exception("Error during recommendation")
        return render_template("recommend.html", query=query, results=None, error=str(exc))


@app.route("/jobs/<job_id>/poll")
def poll_job(job_id: str) -> str:
    """HTMX polling endpoint for recommendation jobs."""
    job = job_registry.get(job_id)
    if job is None:
        return render_template("_results.html", results=None, query="", error="Job not found.")

    if job.status in ("pending", "running"):
        return render_template("_polling.html", job_id=job_id, elapsed=job.elapsed_seconds)

    if job.status == "error":
        return render_template("_results.html", results=None, query="", error=job.error)

    result = job.result
    return render_template("_results.html", results=result["items"], query=result["query"], error=None)


# ── Find (deterministic unwatched catalogue) ─────────────────────────────────

FIND_KEYWORD_MAX_CHARS = 80
_FIND_PERIOD_KEYS = {key for key, _label in PERIOD_OPTIONS}
_FIND_RATINGS = {key: value for key, _label, value in RATING_OPTIONS}
_FIND_RATING_KEYS = {value: key for key, _label, value in RATING_OPTIONS}
_FIND_SORT_KEYS = {key for key, _label in SORT_OPTIONS}


# A language list is ordered by IMDb numbers; everything else by TMDB Discover.
_FIND_IMDB_SORT_LABELS = {"rating": "IMDb rating", "votes": "Most IMDb votes"}


def _find_sort_options(language: str | None) -> tuple[tuple[str, str], ...]:
    """Sort labels name the source the order comes from: TMDB Discover, or IMDb for a language list."""
    if not language:
        return SORT_OPTIONS
    return tuple((key, _FIND_IMDB_SORT_LABELS.get(key, label)) for key, label in SORT_OPTIONS)


def _find_sort_label_pairs() -> tuple[tuple[str, str, str], ...]:
    """(key, TMDB-mode label, language-mode label), so the page can relabel
    the sort options the moment the language changes, before Show results."""
    return tuple((key, label, _FIND_IMDB_SORT_LABELS.get(key, label)) for key, label in SORT_OPTIONS)


def _find_genres(content_type: str) -> list[str]:
    genre_map = TV_GENRE_IDS if content_type == "tv" else MOVIE_GENRE_IDS
    return sorted(genre_map)


def _find_criteria(args) -> FindCriteria:
    """Validate the Find query string. Unknown values revert to their defaults
    so nothing unexpected ever reaches TMDB."""
    content_type = args.get("type", "movie")
    if content_type not in ("movie", "tv"):
        content_type = "movie"

    period = args.get("period", "6m")
    if period not in _FIND_PERIOD_KEYS:
        period = "6m"

    genre = (args.get("genre") or "").strip().lower() or None
    if genre is not None and genre not in _find_genres(content_type):
        genre = None

    keyword = (args.get("keyword") or "").strip()[:FIND_KEYWORD_MAX_CHARS] or None

    min_rating = _FIND_RATINGS.get(args.get("rating", "any"))

    sort = args.get("sort", "rating")
    if sort not in _FIND_SORT_KEYS:
        sort = "rating"

    language = args.get("language") or None
    if language not in LANGUAGES:
        language = None

    return FindCriteria(content_type=content_type, period=period, genre=genre,
                        keyword=keyword, min_rating=min_rating, sort=sort, language=language)


def _find_start(args) -> int:
    """Rows already shown before this batch; drives the running numbers."""
    try:
        return max(0, int(args.get("start", 0)))
    except (TypeError, ValueError):
        return 0


# Ids already shown are carried in the Show more URL so a TMDB reorder between
# clicks does not serve a title twice. Only the most recent FIND_SHOWN_MAX are
# kept so the URL stays bounded, which makes the guarantee explicit: no repeat
# of anything within the last 300 titles shown. A title older than that can in
# principle come back if TMDB moves it hundreds of places between clicks. That
# is rare, harmless (a duplicate, never a watched title), and preferred over
# holding paging state in the process for a single-user app.
FIND_SHOWN_MAX = 300


def _find_shown(args) -> list[int]:
    """Ordered, de-duplicated TMDB ids from the shown= query field."""
    out: list[int] = []
    seen: set[int] = set()
    for raw in (args.get("shown") or "").split(","):
        raw = raw.strip()
        # ASCII digits only: str.isdigit() also accepts characters int() rejects.
        if not raw or not all("0" <= ch <= "9" for ch in raw):
            continue
        tmdb_id = int(raw)
        if tmdb_id not in seen:
            seen.add(tmdb_id)
            out.append(tmdb_id)
    return out[-FIND_SHOWN_MAX:]


def _find_url(criteria: FindCriteria, cursor: str, start: int, shown: list[int]) -> str:
    params = {
        "type": criteria.content_type,
        "period": criteria.period,
        "genre": criteria.genre or "",
        "keyword": criteria.keyword or "",
        "rating": _FIND_RATING_KEYS.get(criteria.min_rating, "any"),
        "sort": criteria.sort,
        "language": criteria.language or "",
        "cursor": cursor,
        "start": start,
        "shown": ",".join(str(i) for i in shown[-FIND_SHOWN_MAX:]),
    }
    return url_for("find_page", **params)


@app.route("/find")
def find_page() -> str:
    """Highest-rated unwatched titles for a few explicit criteria, one batch at a time.

    Titles saved or marked not interested are left out too. Reads the watch index
    and user state directly and talks only to TMDB.
    No LLM, no taste profile, no shared recommendation context. A cursor
    continues the list; with HTMX only the next batch is returned and appended,
    without it the same URL renders a full page.
    """
    _ensure_imdb_refresh()
    criteria = _find_criteria(request.args)
    cursor = request.args.get("cursor") or None
    start = _find_start(request.args)
    shown = _find_shown(request.args)
    page = {
        "criteria": criteria,
        "genres": _find_genres(criteria.content_type),
        "period_options": PERIOD_OPTIONS,
        "rating_options": RATING_OPTIONS,
        "sort_options": _find_sort_options(criteria.language),
        "sort_label_pairs": _find_sort_label_pairs(),
        "language_options": LANGUAGE_OPTIONS,
        "language_min_votes": LANGUAGE_MIN_IMDB_VOTES,
        "local_tz": ZoneInfo("America/Chicago"),
        "language_job": None,
        "language_retry_at": None,
        "results": None,
        "error": None,
        "start": start,
        "more_url": None,
        # Plain-form fallback for the save buttons: come back to this exact list.
        "return_to": request.full_path.rstrip("?"),
    }

    # Every outcome, including the preconditions, leaves through _find_response
    # so an HTMX continuation always gets a fragment and never the whole page.
    if not config.TMDB_API_KEY:
        page["error"] = "TMDB_API_KEY is not set. Add it under Keys on the Settings page."
        return _find_response(cursor, page)

    try:
        watch_index = wi.load(config.WATCH_INDEX_PATH)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("Find: watch index unavailable at %s: %s", config.WATCH_INDEX_PATH, exc)
        page["error"] = "Watch index is missing or unreadable. Run ./recommend setup, then reload this page."
        return _find_response(cursor, page)
    user_state = _load_user_state()
    if criteria.language:
        page["language_job"] = _ensure_language_list_build(criteria.language)
        page["language_retry_at"] = datetime.fromtimestamp(
            _language_next_check_at, ZoneInfo("America/Chicago"))

    tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
    try:
        results = find_unwatched_titles(
            tmdb, watch_index, user_state, criteria, config.FIND_CACHE_DIR,
            cursor=cursor, exclude=frozenset(shown),
            imdb_db_path=config.IMDB_RATINGS_DB_PATH,
        )
        page["results"] = results
        if results.next_cursor:
            page["more_url"] = _find_url(
                criteria, results.next_cursor, start + len(results.rows),
                shown + [r.title.tmdb_id for r in results.rows],
            )
    except TmdbRateLimitError as exc:
        wait = f" Try again in about {int(exc.retry_after_seconds)} seconds." if exc.retry_after_seconds else ""
        page["error"] = f"TMDB rate limit reached while reading the catalogue.{wait}"
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "error"
        log.warning("Find: TMDB returned HTTP %s", status)
        page["error"] = f"TMDB request failed with HTTP {status}. Try again in a moment."
    except (requests.RequestException, ValueError, KeyError) as exc:
        # Never echo the exception text: request errors can carry the full URL.
        log.warning("Find: TMDB request failed: %s", type(exc).__name__)
        page["error"] = f"TMDB request failed ({type(exc).__name__}). Check the network and try again."

    return _find_response(cursor, page)


_CLASSICS_CURRENT_KEY = "classics_current"
_CLASSICS_SHOWN_KEY = "classics_shown"


def _meta_json(key: str) -> list:
    try:
        value = json.loads(user_store.get_meta(config.EVENT_DB_PATH, key) or "[]")
    except json.JSONDecodeError:
        return []
    return value if isinstance(value, list) else []


def _retire_classics_set() -> None:
    """Record the current set as shown, so none of it is offered again, and clear it."""
    shown = _meta_json(_CLASSICS_SHOWN_KEY)
    shown += [f"{row['content_type']}:{row['tmdb_id']}" for row in _meta_json(_CLASSICS_CURRENT_KEY)]
    user_store.set_meta(config.EVENT_DB_PATH, _CLASSICS_SHOWN_KEY, json.dumps(sorted(set(shown))))
    user_store.set_meta(config.EVENT_DB_PATH, _CLASSICS_CURRENT_KEY, "[]")


def _classics_shown() -> set[tuple[str, int]]:
    return {(ct, int(tid)) for ct, _, tid in (k.partition(":") for k in _meta_json(_CLASSICS_SHOWN_KEY))}


@app.route("/classics")
def classics_page() -> str:
    """"Seen It": a set of famous titles to mark as seen or not interested.

    The current set is saved, so reloading shows the same titles. Titles answered
    here drop out of it; once none are left, or after "New set", a fresh random
    set is drawn from famous titles that are unanswered and never shown before.
    Talks only to TMDB.
    """
    page = {"titles": [], "error": None}

    if not config.TMDB_API_KEY:
        page["error"] = "TMDB_API_KEY is not set. Add it under Keys on the Settings page."
        return render_template("classics.html", **page)
    try:
        watch_index = wi.load(config.WATCH_INDEX_PATH)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("Classics: watch index unavailable at %s: %s", config.WATCH_INDEX_PATH, exc)
        page["error"] = "Watch index is missing or unreadable. Run ./recommend setup, then reload this page."
        return render_template("classics.html", **page)

    _ensure_user_store_once()
    user_state = _load_user_state()
    try:
        current = [CatalogTitle(**row) for row in _meta_json(_CLASSICS_CURRENT_KEY)]
    except TypeError:
        current = []
    titles = [t for t in current
              if not (watch_index.is_watched(t) or user_state.is_manually_watched(t)
                      or user_state.is_dismissed(t))]
    if not titles:
        _retire_classics_set()
        tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
        try:
            titles = next_classics_set(tmdb, watch_index, user_state, config.FIND_CACHE_DIR,
                                       _classics_shown())
            user_store.set_meta(config.EVENT_DB_PATH, _CLASSICS_CURRENT_KEY,
                                json.dumps([asdict(t) for t in titles]))
        except TmdbRateLimitError:
            page["error"] = "TMDB rate limit reached while reading the catalogue. Try again in a moment."
        except (requests.RequestException, ValueError, KeyError) as exc:
            # Never echo the exception text: request errors can carry the full URL.
            log.warning("Classics: TMDB request failed: %s", type(exc).__name__)
            page["error"] = f"TMDB request failed ({type(exc).__name__}). Check the network and try again."
    page["titles"] = titles
    return render_template("classics.html", **page)


_LOVED_CURRENT_KEY = "loved_current"
# Titles shown and left unrated in the current round. A round goes through every
# unrated title once; when none are left to show, the next round starts.
_LOVED_SHOWN_KEY = "loved_round_shown"
# Titles taken out of Rate It for good, unrated (kids' and teen titles).
_LOVED_EXCLUDED_KEY = "loved_excluded"
LOVED_SOURCES = [
    ("netflix", "Netflix"), ("prime", "Prime Video"), ("apple_tv", "Apple TV"), ("disney", "Disney+"),
    ("hbo", "Max"), ("plex", "Plex"), ("manual", "Downloads list"), ("archive", "Seen It"),
]
_loved_archive_cache: tuple[float, list] | None = None


def _loved_archive() -> list:
    """Every archive title Loved It can show, reloaded when the watch index changes."""
    global _loved_archive_cache
    mtime = Path(config.WATCH_INDEX_PATH).stat().st_mtime
    if _loved_archive_cache is None or _loved_archive_cache[0] != mtime:
        entries = wi.load(config.WATCH_INDEX_PATH).entries
        _loved_archive_cache = (mtime, loved_it.load_archive(entries, Path(config.CACHE_DIR)))
    return _loved_archive_cache[1]


def _loved_ratings() -> dict[str, str]:
    """Ratings keyed "type:id", read fresh. A followed show counts as loved already.

    Older ratings saved without a TMDB ID are matched to archive titles by name,
    so Loved It never asks about them again or overwrites them.
    """
    ratings = {
        f"tv:{t['tmdb_id']}": user_store.RATING_MORE
        for t in user_store.list_show_tracking(config.EVENT_DB_PATH) if t["state"] == "following"
    }
    by_name = {}
    for r in user_store.load_ratings(config.EVENT_DB_PATH):
        rating = user_store.normalize_rating(r["rating"])
        if r.get("tmdb_id"):
            ratings[f"{r['content_type']}:{r['tmdb_id']}"] = rating
        else:
            by_name[(r["content_type"], r["normalized_title"])] = rating
    if by_name:
        for t in _loved_archive():
            rating = by_name.get((t.content_type, user_store._normalize(t.title)))
            if rating:
                ratings.setdefault(t.key, rating)
    return ratings


def _loved_history(archive: list, ratings: dict[str, str], shown: set[str]) -> dict[str, tuple[int, int]]:
    history: dict[str, tuple[int, int]] = {}
    for t in archive:
        if t.key in ratings or t.key in shown:
            count, loved = history.get(t.group, (0, 0))
            history[t.group] = (count + 1, loved + (ratings.get(t.key) == user_store.RATING_MORE))
    return history


def _loved_current_key(source: str, show_kids: bool = False) -> str:
    key = f"{_LOVED_CURRENT_KEY}:{source}" if source else _LOVED_CURRENT_KEY
    return key + ":kids" if show_kids else key


def _loved_source(value: str | None) -> str:
    return value if value in dict(LOVED_SOURCES) else ""


def _loved_scope(archive: list, source: str, excluded: set[str], show_kids: bool) -> list:
    """Titles a source shows; kids' and family titles only when show_kids is on."""
    return [t for t in archive if (show_kids or t.key not in excluded)
            and (not source or source in t.sources)]


def _loved_show_kids(value: str | None) -> bool:
    """Kids' and family titles are hidden unless ?kids=show."""
    return value == "show"


def _loved_page_url(source: str, show_kids: bool) -> str:
    return url_for("loved_it_page", source=source or None, kids="show" if show_kids else None)


@app.route("/loved-it")
def loved_it_page() -> str:
    """Rate It: sets of unrated archive titles; tap the ones you loved or don't want.

    Each round shows every unrated title once; when the round runs out, the
    next one starts over what is still unrated. The current set is saved, so
    reloading shows the same titles, minus any rated since. ?source= limits the
    sets to one source.
    """
    source = _loved_source(request.args.get("source"))
    show_kids = _loved_show_kids(request.args.get("kids"))
    page = {"titles": [], "judged": 0, "total": 0, "seen": 0, "rated": 0, "unrated": 0, "error": None,
            "second_pass": False, "source": source, "sources": [], "show_kids": show_kids,
            "kids_count": 0}
    try:
        archive = _loved_archive()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("Rate It: watch index unavailable at %s: %s", config.WATCH_INDEX_PATH, exc)
        page["error"] = "Watch index is missing or unreadable. Run ./recommend setup, then reload this page."
        return render_template("loved_it.html", **page)

    _ensure_user_store_once()
    ratings = _loved_ratings()
    excluded = set(_meta_json(_LOVED_EXCLUDED_KEY))
    shown = set(_meta_json(_LOVED_SHOWN_KEY))
    unrated_all = [t for t in _loved_scope(archive, "", excluded, show_kids) if t.key not in ratings]
    page["sources"] = [
        {"value": value, "label": label, "open": sum(1 for t in unrated_all if value in t.sources)}
        for value, label in LOVED_SOURCES if any(value in t.sources for t in unrated_all)
    ]
    page["kids_count"] = sum(1 for t in archive if t.key in excluded)
    scope = _loved_scope(archive, source, excluded, show_kids)
    unrated = [t for t in scope if t.key not in ratings]
    to_show = [t for t in unrated if t.key not in shown]
    if not to_show and unrated:
        # The round is done for this scope: it comes back around.
        shown -= {t.key for t in unrated}
        user_store.set_meta(config.EVENT_DB_PATH, _LOVED_SHOWN_KEY, json.dumps(sorted(shown)))
        to_show = unrated

    current_key = _loved_current_key(source, show_kids)
    by_key = {t.key: t for t in to_show}
    titles = [by_key[k] for k in _meta_json(current_key) if k in by_key]
    # Titles rated since (here or under another source) drop out; top the set back up.
    if len(titles) < loved_it.SET_SIZE and len(to_show) > len(titles):
        in_set = {t.key for t in titles}
        pool = [t for t in to_show if t.key not in in_set]
        titles += loved_it.next_set(pool, _loved_history(scope, ratings, shown),
                                    size=loved_it.SET_SIZE - len(titles))
        user_store.set_meta(config.EVENT_DB_PATH, current_key, json.dumps([t.key for t in titles]))

    page["total"] = len(scope)
    page["rated"] = len(scope) - len(unrated)
    page["unrated"] = len(unrated)
    # Progress through this round: rated titles plus unrated ones already shown.
    page["seen"] = page["judged"] = len(scope) - len(to_show)
    page["titles"] = titles
    return render_template("loved_it.html", **page)


@app.route("/loved-it/save", methods=["POST"])
def loved_it_save():
    """Loved becomes More like this, Not for me becomes Less like this; the rest
    count as shown this round.

    Only titles still in the open set count, so a repeated submit of the same set
    (double tap, retry) changes nothing the second time. Ratings are re-read, so
    a title rated elsewhere while the set was open keeps that rating.
    """
    _ensure_user_store_once()
    source = _loved_source(request.form.get("source"))
    show_kids = _loved_show_kids(request.form.get("kids"))
    current_key = _loved_current_key(source, show_kids)
    current = set(_meta_json(current_key))
    loved = set(request.form.getlist("loved"))
    not_for_me = set(request.form.getlist("notforme")) - loved
    by_key = {t.key: t for t in _loved_archive()}
    ratings = _loved_ratings()
    shown = set(_meta_json(_LOVED_SHOWN_KEY))
    for key in request.form.getlist("shown"):
        title = by_key.get(key)
        if key not in current or title is None or key in ratings:
            continue
        if key in loved or key in not_for_me:
            rating = user_store.RATING_MORE if key in loved else user_store.RATING_LESS
            user_store.rate_title(config.EVENT_DB_PATH, title.title, title.content_type,
                                  rating, tmdb_id=title.tmdb_id)
        else:
            shown.add(key)
    user_store.set_meta(config.EVENT_DB_PATH, _LOVED_SHOWN_KEY, json.dumps(sorted(shown)))
    user_store.set_meta(config.EVENT_DB_PATH, current_key, "[]")
    Path(config.PROFILE_STALE_FLAG).touch()
    return redirect(_loved_page_url(source, show_kids))


@app.route("/loved-it/restart", methods=["POST"])
def loved_it_restart():
    """Start over: every unrated title in this scope can be shown again."""
    _ensure_user_store_once()
    source = _loved_source(request.form.get("source"))
    show_kids = _loved_show_kids(request.form.get("kids"))
    excluded = set(_meta_json(_LOVED_EXCLUDED_KEY))
    scope = {t.key for t in _loved_scope(_loved_archive(), source, excluded, show_kids)}
    shown = set(_meta_json(_LOVED_SHOWN_KEY)) - scope
    user_store.set_meta(config.EVENT_DB_PATH, _LOVED_SHOWN_KEY, json.dumps(sorted(shown)))
    user_store.set_meta(config.EVENT_DB_PATH, _loved_current_key(source, show_kids), "[]")
    return redirect(_loved_page_url(source, show_kids))


@app.route("/classics/new", methods=["POST"])
def classics_new_set():
    """Retire the current set (it is never shown again, but not dismissed) and draw a new one."""
    _ensure_user_store_once()
    _retire_classics_set()
    return redirect(url_for("classics_page"))


@app.route("/classics/save", methods=["POST"])
def classics_save():
    """Save every title marked on the Seen It page at once.

    Seen it does what /classics/seen does, Not interested what /watchlist/dismiss
    does; Seen it wins when both are ticked. Only titles in the open set count, and
    their details come from the saved set, not the form. Untouched titles stay in
    the set: only "New set" retires them.
    """
    _ensure_user_store_once()
    by_key = {f"{row['content_type']}:{row['tmdb_id']}": row for row in _meta_json(_CLASSICS_CURRENT_KEY)}
    seen = [k for k in dict.fromkeys(request.form.getlist("seen")) if k in by_key]
    skip = [k for k in dict.fromkeys(request.form.getlist("notinterested")) if k in by_key and k not in seen]
    user_state = _load_user_state()
    for key in seen:
        row = by_key[key]
        title, ct, tmdb_id = row["title"], row["content_type"], row["tmdb_id"]
        if _title_state(title, ct, user_state, tmdb_id)["in_watchlist"]:
            user_store.mark_watched_from_watchlist(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id,
                                                   watched_at="")
        else:
            # Seen It records a past watch with no known date.
            user_store.add_to_archive(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id, source="web",
                                      watched_at="")
    for key in skip:
        row = by_key[key]
        user_store.dismiss_title(config.EVENT_DB_PATH, row["title"], row["content_type"],
                                 tmdb_id=row["tmdb_id"])
    if seen:
        Path(config.PROFILE_STALE_FLAG).touch()
    return redirect(url_for("classics_page"))


def _find_response(cursor: str | None, page: dict) -> str:
    """Fragment for an HTMX continuation, full page otherwise."""
    if cursor and _is_htmx():
        return render_template("_find_rows.html", **page)
    return render_template("find.html", **page)


@app.route("/wizard")
def wizard_page() -> str:
    return render_template("wizard.html", max_questions=config.WIZARD_MAX_QUESTIONS)


def _wizard_question_number(state: wizard.WizardState) -> int:
    """Position used for the progress display.

    Content type is question 1; each adaptive question counts up from there.
    """
    if state.step == "content_type":
        return 1
    # Content type already counted in turn_count, so the next adaptive question
    # is turn_count + 1 (e.g. after content type, turn_count=1 → question 2).
    if state.step == "adaptive":
        return state.turn_count + 1
    return state.turn_count + 1


def _render_wizard_turn(turn: dict, state: wizard.WizardState) -> str:
    """Render a deterministic or adaptive ask turn."""
    return render_template(
        "_wizard_step.html", turn=turn, state_json=state.to_json(),
        question_number=_wizard_question_number(state),
        max_questions=config.WIZARD_MAX_QUESTIONS)


def _render_wizard_state(state: wizard.WizardState) -> str:
    """Render whatever the current deterministic step / review surface is."""
    turn = wizard_flow.current_turn(state)
    if turn["action"] == "review":
        state.review_seen = True
        return render_template("_wizard_review.html", review=turn,
                               state_json=state.to_json())
    return _render_wizard_turn(turn, state)


def _wizard_polling(job_id: str) -> str:
    return render_template("_polling.html", job_id=job_id,
                           poll_url=f"/wizard/jobs/{job_id}/poll",
                           poll_target="#wizard-stage")


def _start_wizard_seed_job(state: wizard.WizardState) -> str:
    """Build a recommendation from structured answers alone — no LLM turn."""
    intent_dict, context_note, summary = wizard_flow.build_recommendation_seed(state)
    job_id = job_registry.submit(
        _run_wizard_recommend_job, intent_dict, context_note, summary, label="wizard")
    return _wizard_polling(job_id)


def _combine_notes(*notes: str) -> str:
    return "\n".join(n.strip() for n in notes if n and n.strip()).strip()


def _finish_with_adaptive(state: wizard.WizardState, intent, context_note: str,
                          summary: str) -> str:
    """Merge an adaptive LLM turn over the deterministic seed and submit."""
    seed, seed_note, seed_summary = wizard_flow.build_recommendation_seed(state)
    merged = wizard_flow.merge_intent_with_seed(intent, seed)
    note = _combine_notes(seed_note, context_note)
    job_id = job_registry.submit(
        _run_wizard_recommend_job, asdict(merged), note,
        summary or seed_summary, label="wizard")
    return _wizard_polling(job_id)


def _wizard_adaptive_turn(state: wizard.WizardState, *, answering: bool) -> str:
    """Drive one turn of the LLM-led adaptive loop.

    ``answering=True`` forces the model to finalize and submits; otherwise it
    asks the next profile-grounded question (or recommends if it has enough
    signal, or the question cap was hit).
    """
    state.step = "adaptive"
    ctx = _get_job_context()
    turn = wizard.next_turn(state, ctx, force_finish=answering)
    if turn["action"] == "recommend":
        return _finish_with_adaptive(state, turn["intent"], turn["context_note"],
                                     turn["summary"])
    turn["step"] = "adaptive"
    turn["can_go_back"] = False
    return _render_wizard_turn(turn, state)


@app.route("/wizard/next", methods=["POST"])
def wizard_next() -> str:
    form = request.form
    state = wizard.WizardState.from_json(form.get("state", ""))
    finish = form.get("finish") == "1"
    posted_step = (form.get("step") or "").strip()

    try:
        # 1. Instant deterministic first step: content type (never an LLM call).
        #    It counts as question 1 toward the cap.
        if posted_step == "content_type":
            wizard_flow.apply_answer(state, "content_type", form.getlist("selected"), "")
            state.step = "adaptive"
            state.turn_count += 1
            if finish:
                return _start_wizard_seed_job(state)
            return _wizard_adaptive_turn(state, answering=False)

        # 2. Start, or no content type yet → render the content-type tap, no LLM.
        if not state.answers.get("content_type"):
            state.step = "content_type"
            return _render_wizard_state(state)

        # 3. Record the current adaptive answer FIRST, so finishing never drops it.
        prompt = (form.get("prompt") or "").strip()
        if prompt:
            state.turns.append({
                "prompt": prompt,
                "selected": form.getlist("selected"),
                "free_text": (form.get("free_text") or "").strip(),
            })
            state.turn_count += 1

        # 4. Early exit → finalize from the conversation, or from content type alone.
        if finish:
            if state.turns:
                return _wizard_adaptive_turn(state, answering=True)
            return _start_wizard_seed_job(state)

        # 5. Continue the LLM-led loop.
        return _wizard_adaptive_turn(state, answering=False)
    except Exception as exc:   # network / provider failure
        log.exception("Wizard turn failed")
        return render_template("_wizard_step.html", error=str(exc),
                               state_json=state.to_json())


@app.route("/wizard/jobs/<job_id>/poll")
def wizard_poll(job_id: str) -> str:
    job = job_registry.get(job_id)
    if job is None:
        return render_template("_wizard_results.html", results=None,
                               error="Session expired. Start again.", query="")
    if job.status in ("pending", "running"):
        return render_template("_polling.html", job_id=job_id,
                               poll_url=f"/wizard/jobs/{job_id}/poll",
                               poll_target="#wizard-stage",
                               elapsed=job.elapsed_seconds)
    if job.status == "error":
        return render_template("_wizard_results.html", results=None, error=job.error, query="")
    result = job.result
    shown = [
        {"title": i["title"], "content_type": i["content_type"], "tmdb_id": i.get("tmdb_id")}
        for i in result["items"]
    ]
    return render_template("_wizard_results.html", results=result["items"],
                           summary=result["summary"], error=None,
                           query=result["summary"],
                           intent_json=json.dumps(result["intent_dict"]),
                           context_note=result["context_note"],
                           shown=json.dumps(shown))


# Default runtime ceiling a "shorter" refine applies when none is set yet,
# and the step it shaves off an existing ceiling (with a floor).
_SHORTER_DEFAULT_RUNTIME = {"movie": 100, "tv": 45}
_SHORTER_STEP_MINUTES = 30
_SHORTER_FLOOR_MINUTES = 30


def _apply_refinement(intent_dict: dict, context_note: str, directive: str) -> tuple[dict, str]:
    """Translate a refine directive into structured intent + context changes.

    Constraints (runtime) are updated on the intent where a clean mapping exists;
    softer directives append a ranker hint to the context note. Deterministic so
    refinement behaves like a command rather than a vague prose nudge.
    """
    intent = dict(intent_dict)
    note = context_note or ""
    d = (directive or "").strip().lower()

    if d == "shorter":
        current = intent.get("max_runtime_minutes")
        if current:
            intent["max_runtime_minutes"] = max(_SHORTER_FLOOR_MINUTES,
                                                 current - _SHORTER_STEP_MINUTES)
        else:
            ct = intent.get("content_type", "both")
            intent["max_runtime_minutes"] = _SHORTER_DEFAULT_RUNTIME.get(ct, 90)
        note = f"{note}\nRefinement: keep it shorter than {intent['max_runtime_minutes']} minutes.".strip()
    elif d == "lighter":
        note = f"{note}\nRefinement: prefer lighter, easier-going picks.".strip()
    elif d == "more obscure":
        note = f"{note}\nRefinement: prefer more obscure, lesser-known picks over obvious ones.".strip()
    elif d == "surprise me":
        note = f"{note}\nRefinement: surprise me — keep the same constraints but add variety and novelty.".strip()
    elif d:
        note = f"{note}\nRefinement: {directive}.".strip()

    return intent, note


def _parse_shown(raw: str) -> list[str]:
    """Extract shown titles to hard-exclude. Accepts a JSON list of items
    (``{"title", "content_type", "tmdb_id"}``) or a legacy comma-joined string."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            titles = []
            for item in data:
                if isinstance(item, dict) and item.get("title"):
                    titles.append(str(item["title"]).strip())
                elif isinstance(item, str) and item.strip():
                    titles.append(item.strip())
            return titles
    except (json.JSONDecodeError, ValueError):
        pass
    return [t.strip() for t in raw.split(",") if t.strip()]


@app.route("/wizard/refine", methods=["POST"])
def wizard_refine():
    try:
        intent_dict = _safe_intent_dict(request.form.get("intent", ""))
    except (ValueError, json.JSONDecodeError):
        return "Invalid or missing refine payload.", 400
    base_note = request.form.get("context_note", "")
    directive = request.form.get("directive", "")     # e.g. "lighter"
    intent_dict, note = _apply_refinement(intent_dict, base_note, directive)
    # Hard-exclude the titles already shown so a refine never repeats them.
    exclude = _parse_shown(request.form.get("shown", ""))
    summary = request.form.get("summary", "your picks")
    job_id = job_registry.submit(
        _run_wizard_recommend_job, intent_dict, note, summary, exclude, label="wizard")
    return render_template("_polling.html", job_id=job_id,
                           poll_url=f"/wizard/jobs/{job_id}/poll",
                           poll_target="#wizard-stage")


@app.route("/wizard/replay", methods=["POST"])
def wizard_replay():
    """Replay a stored wizard run from its structured intent, not its recap text."""
    try:
        intent_dict = _safe_intent_dict(request.form.get("intent", ""))
    except (ValueError, json.JSONDecodeError):
        return "Invalid or missing replay payload.", 400
    context_note = request.form.get("context_note", "")
    summary = request.form.get("summary", "your picks")
    job_id = job_registry.submit(
        _run_wizard_recommend_job, intent_dict, context_note, summary, label="wizard")
    # Full-page navigation from the Searches page: render the wizard shell with
    # the polling stage already active so results land in #wizard-stage.
    return render_template("wizard.html", max_questions=config.WIZARD_MAX_QUESTIONS,
                           replay_job_id=job_id)


@app.route("/title/<int:tmdb_id>")
def title_detail(tmdb_id: int) -> str:
    _ensure_imdb_refresh()
    ct = request.args.get("type", "tv")
    ctx = _get_context()
    enrichments = _load_enrichments()
    meta = None
    try:
        meta = ctx.tmdb_client.get_cached_by_id(tmdb_id, ct)
    except Exception:
        pass

    # Fallback: if the requested type has no cache, check if the watch index
    # has this tmdb_id under the alternate type (content-type mismatch fix).
    if meta is None:
        alt_ct = "movie" if ct == "tv" else "tv"
        try:
            alt_meta = ctx.tmdb_client.get_cached_by_id(tmdb_id, alt_ct)
        except Exception:
            alt_meta = None
        if alt_meta:
            if _can_use_alternate_title_cache(ctx.watch_index, tmdb_id, alt_ct, alt_meta.title):
                meta = alt_meta
                ct = alt_ct

    # Never downloaded: fetch from TMDB by ID and cache it like any other fetch.
    # ct comes from the query string and becomes a cache path, so only the two
    # real types may fetch. Any failure keeps the "not found" page.
    if meta is None and ct in ("movie", "tv") and config.TMDB_API_KEY:
        try:
            data = ctx.tmdb_client._fetch_details(tmdb_id, ct)
            if data:
                ctx.tmdb_client._save_cache(ct, tmdb_id, data)
                meta = ctx.tmdb_client.get_cached_by_id(tmdb_id, ct)
        except Exception as exc:
            log.warning("Could not fetch TMDB details for %s/%s: %s", ct, tmdb_id, exc)
            meta = None

    description = ""
    enrichment_path = Path(config.ENRICHMENT_CACHE_DIR) / ct / f"{tmdb_id}.txt"
    if enrichment_path.exists():
        description = enrichment_path.read_text()
    elif meta:
        key = enrichment_key_from_parts(ct, tmdb_id, meta.title)
        description = enrichments.get(key) or enrichments.get(meta.title, "")
    poster = _get_poster_url(tmdb_id, ct, "w500") if meta else None
    if meta:
        attach_imdb_ratings([meta], ctx.tmdb_client)
    overview = ""
    if meta:
        cache_path = Path(config.CACHE_DIR) / ct / f"{tmdb_id}.json"
        if cache_path.exists():
            raw = json.loads(cache_path.read_text())
            overview = raw.get("overview", "")
    us = _load_user_state()
    state = _title_state(meta.title if meta else "", ct, us, tmdb_id if meta else None)
    # Also count watch-index entries (imported from Netflix/Prime/etc.) as archived
    if not state["in_archive"] and meta:
        if (ct, tmdb_id) in ctx.watch_index.tmdb_keys:
            state["in_archive"] = True
    # ?panel=1 returns just the details, for opening over the Archive without leaving it.
    return render_template(
        "_title_panel.html" if request.args.get("panel") else "title.html",
        meta=meta, description=description, overview=overview,
        tmdb_id=tmdb_id, ct=ct, poster=poster, user_state=state,
        tracking=_title_tracking_state(tmdb_id, ct),
        streaming_providers=_with_plex(
            _streaming_providers(tmdb_id, ct, ctx.tmdb_client), tmdb_id, ct) if meta else [],
    )


def _title_tracking_state(tmdb_id: int, content_type: str) -> dict:
    """Follow state for a TV title: how it is tracked, or whether it could be.

    from_season is what following would start from, so the button can say it
    out loud. can_follow is false without a cached snapshot, because then the
    starting season would be a guess.
    """
    if content_type != "tv":
        return {"state": None, "from_season": None, "can_follow": False}
    _ensure_user_store_once()
    row = next(
        (
            tracked
            for tracked in user_store.list_show_tracking(config.EVENT_DB_PATH)
            if tracked["tmdb_id"] == tmdb_id
        ),
        None,
    )
    if row:
        return {
            "state": row.get("state"),
            "from_season": row.get("tracking_from_season"),
            "can_follow": False,
        }
    snapshot = show_tracker.load_snapshot(config.RELEASE_CACHE_DIR, tmdb_id)
    from_season = show_tracker.next_unstarted_season(snapshot)
    return {
        "state": None,
        "from_season": from_season,
        "can_follow": from_season is not None,
    }


def _load_user_state():
    """Load fresh user state snapshot for the current request."""
    _ensure_user_store_once()
    from recommender.user_state import UserStateIndex
    return UserStateIndex.load(config.EVENT_DB_PATH)


def _title_state(title: str, content_type: str, us: "UserStateIndex",
                 tmdb_id: int | None = None) -> dict:
    """Return user state for a title, used across templates."""
    class _Meta:
        pass
    meta = _Meta()
    meta.title = title
    meta.content_type = content_type
    meta.tmdb_id = tmdb_id
    return {
        "in_archive": us.is_manually_watched(meta),
        "in_watchlist": us.is_in_watchlist(meta),
        "is_dismissed": us.is_dismissed(meta),
        "rating": us.get_rating(meta),
    }


def _watchlist_saved_fragment(title: str, ct: str, tmdb_id: int | None, target_id: str,
                              source_query: str = "") -> str:
    """HTML fragment: 'Saved ×' toggle, used when saving from searches history."""
    csrf = _get_csrf_token()
    t = escape(title)
    tid = escape(target_id)
    tmdb_val = tmdb_id if tmdb_id is not None else ""
    return Markup(
        f'<span id="{tid}" style="display:inline-flex; align-items:center; gap:0.3rem;">'
        f'<span class="mono" style="font-size:0.58rem; color:var(--yours);">Saved</span>'
        f'<form hx-post="/watchlist/unsave" hx-target="#{tid}" hx-swap="outerHTML" style="margin:0; display:inline;">'
        f'<input type="hidden" name="_csrf_token" value="{csrf}">'
        f'<input type="hidden" name="title" value="{t}">'
        f'<input type="hidden" name="content_type" value="{escape(ct)}">'
        f'<input type="hidden" name="tmdb_id" value="{tmdb_val}">'
        f'<input type="hidden" name="target_id" value="{tid}">'
        f'<input type="hidden" name="source_query" value="{escape(source_query)}">'
        f'<button type="submit" class="mono" style="font-size:0.55rem; background:none; border:none; cursor:pointer; color:var(--muted); padding:0 2px;" title="Remove from watchlist">&times;</button>'
        f'</form></span>'
    )


def _watchlist_save_fragment(title: str, ct: str, tmdb_id: int | None, target_id: str,
                             source_query: str = "") -> str:
    """HTML fragment: '+ Save' toggle, returned after unsaving from searches history."""
    csrf = _get_csrf_token()
    t = escape(title)
    tid = escape(target_id)
    tmdb_val = tmdb_id if tmdb_id is not None else ""
    return Markup(
        f'<span id="{tid}" style="display:inline-flex; align-items:center;">'
        f'<form hx-post="/watchlist/save" hx-target="#{tid}" hx-swap="outerHTML" style="margin:0; display:inline;">'
        f'<input type="hidden" name="_csrf_token" value="{csrf}">'
        f'<input type="hidden" name="title" value="{t}">'
        f'<input type="hidden" name="content_type" value="{escape(ct)}">'
        f'<input type="hidden" name="tmdb_id" value="{tmdb_val}">'
        f'<input type="hidden" name="mode" value="toggle">'
        f'<input type="hidden" name="target_id" value="{tid}">'
        f'<input type="hidden" name="source_query" value="{escape(source_query)}">'
        f'<button type="submit" class="mono result-link" style="background:none; border:none; cursor:pointer; padding:0;">+ Save</button>'
        f'</form></span>'
    )


# ── Watchlist routes ──────────────────────────────────────────────────────────

# Display names for internal ingestion source codes (archive "source" filter).
# Plain title-casing mangles these (Hbo, Apple Tv), so map them explicitly.
PLATFORM_LABELS = {
    "netflix": "Netflix",
    "prime": "Prime Video",
    "apple_tv": "Apple TV",
    "disney": "Disney+",
    "hbo": "HBO Max",
    "manual": "Manual",
}


def _consolidate_providers(names: list[str]) -> list[str]:
    """Collapse TMDB provider variants to one entry per brand, preserving order."""
    out: list[str] = []
    seen: set[str] = set()
    for name in names or []:
        label = _canonical_provider(name)
        if label and label not in seen:
            seen.add(label)
            out.append(label)
    return out


def _streaming_providers(tmdb_id: int | None, content_type: str | None, tmdb=None) -> list[str]:
    """Where a title streams in the watch region, as clean brand names.

    Reads the providers cache; only a title never looked up costs a TMDB call,
    the same as search results. Without an API key only cached titles show.
    """
    if not (tmdb_id and content_type and config.TMDB_API_KEY):
        return []
    tmdb = tmdb or TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
    try:
        return _consolidate_providers(tmdb.get_watch_providers(
            tmdb_id, content_type, config.WATCH_REGION, config.PROVIDERS_CACHE_DIR))[:4]
    except Exception as exc:
        log.debug("Watch providers lookup failed for %s/%s: %s", content_type, tmdb_id, exc)
        return []


def _attach_show_providers(sections: dict[str, list[dict]]) -> None:
    """Add streaming services to the On Deck cards the page shows."""
    tmdb = None
    for name in ("ready_now", "might_be_back", "coming_soon"):
        for card in sections.get(name, []):
            if "streaming_providers" in card:
                continue
            if tmdb is None and config.TMDB_API_KEY:
                tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
            card["streaming_providers"] = _streaming_providers(card.get("tmdb_id"), "tv", tmdb)


def _decorate_saved_item(item: dict, ctx) -> None:
    """Attach cached poster, rating, genres, providers, and links to a saved title.

    Cache-first so the page stays instant. A title saved on another machine may
    have no cached metadata yet; when it has a tmdb_id we fetch and cache its
    detail JSON once so the card fills in. All network work is best-effort and
    never breaks the page render.
    """
    item.setdefault("vote_average", 0.0)
    item.setdefault("rating_source", "tmdb")
    item.setdefault("genres", [])
    item.setdefault("streaming_providers", [])
    item.setdefault("poster", None)
    item.setdefault("tmdb_url", "")
    item.setdefault("imdb_url", "")
    item.setdefault("length_label", "")
    item.setdefault("length_minutes", 0)
    waiting_label, waiting_days = _waiting_label(item.get("saved_at"))
    item["waiting_label"] = waiting_label
    item["waiting_days"] = waiting_days
    tmdb_id = item.get("tmdb_id")
    ct = item.get("content_type")
    if not (ctx and tmdb_id and ct):
        return
    tmdb = ctx.tmdb_client
    meta = tmdb.get_cached_by_id(tmdb_id, ct)
    if meta is None and config.TMDB_API_KEY:
        # One-time backfill for titles saved elsewhere with no cached metadata.
        try:
            data = tmdb._fetch_details(tmdb_id, ct)
            tmdb._save_cache(ct, tmdb_id, data)
            meta = tmdb.get_cached_by_id(tmdb_id, ct)
        except Exception:
            meta = None
    if meta is None:
        item["streaming_providers"] = _with_plex([], tmdb_id, ct)
        return
    attach_imdb_ratings([meta], tmdb)
    item["vote_average"] = meta.rating or 0.0
    item["rating_source"] = meta.rating_source
    item["genres"] = meta.genres[:3]
    item["poster"] = _get_poster_url(tmdb_id, ct)
    tmdb_type = "tv" if ct == "tv" else "movie"
    item["tmdb_url"] = f"https://www.themoviedb.org/{tmdb_type}/{tmdb_id}"
    raw = tmdb._load_cache(ct, tmdb_id) or {}
    item["length_label"], item["length_minutes"] = _length_of(ct, raw)
    imdb_id = raw.get("imdb_id")
    if imdb_id:
        item["imdb_url"] = f"https://www.imdb.com/title/{imdb_id}/"
    else:
        from urllib.parse import quote
        item["imdb_url"] = f"https://www.imdb.com/find/?q={quote(item['title'])}"
    try:
        item["streaming_providers"] = _consolidate_providers(
            tmdb.get_watch_providers(
                tmdb_id, ct, config.WATCH_REGION, config.PROVIDERS_CACHE_DIR))[:4]
    except Exception:
        item["streaming_providers"] = []
    item["streaming_providers"] = _with_plex(item["streaming_providers"], tmdb_id, ct)


@app.route("/watchlist")
def watchlist_page() -> str:
    _ensure_imdb_refresh()
    _ensure_user_store_once()
    items = user_store.list_saved_titles(config.EVENT_DB_PATH, status="watchlist")
    try:
        ctx = _get_context()
    except Exception:
        ctx = None
    sends = user_store.load_arr_sends(config.EVENT_DB_PATH)
    for item in items:
        _decorate_saved_item(item, ctx)
        record = sends.get((item["content_type"], item["tmdb_id"]))
        item["send"] = _recorded_send(record) if record else None
    return render_template("watchlist.html", items=items, arr_enabled=_arr_enabled())


@app.route("/watchlist/export")
def watchlist_export():
    _ensure_user_store_once()
    items = user_store.list_saved_titles(config.EVENT_DB_PATH, status="watchlist")
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["title", "content_type", "tmdb_id", "saved_at"])
    for item in items:
        writer.writerow([item["title"], item["content_type"],
                         item.get("tmdb_id") or "", item.get("saved_at") or ""])
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=watchlist.csv"},
    )


def _local_redirect_target() -> str | None:
    """A same-site path from the form's redirect field, or None.

    Plain (non-HTMX) forms use it to land back where they were submitted.
    Only absolute local paths are accepted so this can never leave the site.
    """
    if _is_htmx():
        return None
    target = (request.form.get("redirect") or "").strip()
    # Browsers treat a backslash like a slash, so "/\\evil" would resolve as
    # "//evil". Reject it and any control characters outright.
    if not target.startswith("/") or target.startswith("//"):
        return None
    if "\\" in target or any(ord(ch) < 32 for ch in target):
        return None
    return target


@app.route("/watchlist/save", methods=["POST"])
def watchlist_save():
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    mode = request.form.get("mode", "")
    target_id = (request.form.get("target_id") or "").strip()
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    # The search the title came from, kept to remind you why you saved it (#73).
    source_query = (request.form.get("source_query") or "").strip()[:300]
    user_store.save_title(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id, source_query=source_query)
    back = _local_redirect_target()
    if back:
        return redirect(back)
    if mode == "toggle" and target_id:
        return _watchlist_saved_fragment(title, ct, tmdb_id, target_id, source_query)
    return '<span class="mono" style="font-size:0.58rem; color:var(--yours);">Saved</span>'


@app.route("/watchlist/unsave", methods=["POST"])
def watchlist_unsave():
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    target_id = (request.form.get("target_id") or "").strip()
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    user_store.remove_saved_title(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id)
    back = _local_redirect_target()
    if back:
        return redirect(back)
    # Carried through so saving again from the same search keeps it.
    source_query = (request.form.get("source_query") or "").strip()[:300]
    return _watchlist_save_fragment(title, ct, tmdb_id, target_id, source_query)


@app.route("/watchlist/dismiss", methods=["POST"])
def watchlist_dismiss() -> str:
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    user_store.dismiss_title(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id)
    return ""


@app.route("/watchlist/remove", methods=["POST"])
def watchlist_remove() -> str:
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    user_store.remove_saved_title(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id)
    return ""


def _widget_uid(prefix: str, title: str, content_type: str, tmdb_id: int | None) -> str:
    """Element id for a title's rating widget. Two cards can share a title
    (Fargo the show and the film), so the type and TMDB ID are part of it;
    a shared id would let a click under one card swap in, and later save,
    the other title."""
    return f"{prefix}-{hash((title, content_type, tmdb_id)) & 0xFFFFFF:06x}"


@app.route("/watchlist/watched", methods=["POST"])
def watchlist_watched() -> str:
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    user_store.mark_watched_from_watchlist(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id)
    uid = _widget_uid("wl", title, ct, tmdb_id)
    return render_template("_rating_prompt.html", title=title, content_type=ct,
                           tmdb_id=tmdb_id, uid=uid, context="watchlist")


# ── Send to Radarr / Sonarr ───────────────────────────────────────────────────

def _arr_client(content_type: str) -> arr.ArrClient | None:
    """Radarr for a film, Sonarr for a show; None when that service has no URL and key saved."""
    if content_type == "movie":
        return arr.radarr_client(config.RADARR_URL, config.RADARR_API_KEY)
    return arr.sonarr_client(config.SONARR_URL, config.SONARR_API_KEY)


def _arr_enabled() -> dict[str, bool]:
    return {"movie": _arr_client("movie") is not None, "tv": _arr_client("tv") is not None}


def _arr_destination(content_type: str) -> tuple[str, str]:
    """The saved root folder and quality profile for a service; blank means the service's first."""
    saved = config.ARR_SETTINGS.get("radarr" if content_type == "movie" else "sonarr") or {}
    return saved.get("root_folder") or "", saved.get("quality_profile") or ""


def _recorded_send(record: dict) -> dict:
    """A saved send as the card shows it after a reload: what happened and on which day."""
    try:
        sent_on = datetime.fromisoformat(record["sent_at"]).astimezone().strftime("%b %-d")
    except (TypeError, ValueError):
        sent_on = ""
    return {"kind": record["result"], "message": "", "open_url": record["open_url"], "sent_on": sent_on}


@app.route("/watchlist/send", methods=["POST"])
def watchlist_send() -> str:
    """Add a watchlist title to Radarr or Sonarr and redraw its card with what happened."""
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    card_id = request.form.get("card_id", "")
    if not title or not tmdb_id or not card_id:
        return "Missing title", 400
    _ensure_user_store_once()
    item = next((i for i in user_store.list_saved_titles(config.EVENT_DB_PATH, status="watchlist")
                 if i["content_type"] == ct and i["tmdb_id"] == tmdb_id), None)
    if item is None:
        return "Not on the watchlist", 404
    try:
        ctx = _get_context()
    except Exception:
        ctx = None
    _decorate_saved_item(item, ctx)

    client = _arr_client(ct)
    if client is None:
        send = {"kind": "error", "message": "Add the URL and API key in Settings first.", "open_url": ""}
    else:
        root_folder, quality_profile = _arr_destination(ct)
        try:
            if ct == "movie":
                result = client.add_movie(item["title"], tmdb_id, root_folder, quality_profile)
            else:
                if ctx is None:
                    raise arr.ArrError("TMDB lookup is unavailable. Check your TMDB settings and try again.")
                try:
                    external_ids = ctx.tmdb_client.fetch_tv_external_ids(tmdb_id)
                except requests.RequestException as exc:
                    raise arr.ArrError("TMDB lookup failed. Try again in a moment.") from exc
                tvdb_id = (external_ids or {}).get("tvdb_id")
                if not tvdb_id:
                    raise arr.ArrError(f"TMDB has no TheTVDB ID for {item['title']}, which Sonarr needs.")
                result = client.add_series(item["title"], tvdb_id, root_folder, quality_profile)
            kind = "exists" if result.already_there else "sent"
            user_store.record_arr_send(config.EVENT_DB_PATH, ct, tmdb_id, client.name.lower(),
                                       kind, result.open_url)
            log.info("Send to %s for %s (%s %s): %s", client.name, item["title"], ct, tmdb_id, kind)
            send = {"kind": kind, "message": "", "open_url": result.open_url}
        except arr.ArrError as exc:
            log.warning("Send to %s failed for %s: %s", client.name, item["title"], exc)
            send = {"kind": "error", "message": str(exc), "open_url": ""}
    return render_template("_watchlist_card.html", item=item, card_id=card_id, send=send,
                           arr_enabled=_arr_enabled())


# ── Archive routes ────────────────────────────────────────────────────────────

@app.route("/archive/add", methods=["POST"])
def archive_add() -> str:
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()
    if not tmdb_id and config.TMDB_API_KEY:
        try:
            from recommender.tmdb_client import TmdbClient
            tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
            resolved_id, resolved_ct = tmdb.resolve_title_confident(title, ct)
            if resolved_id:
                tmdb_id = resolved_id
                ct = resolved_ct
                # Fetch and cache detail JSON so overview/poster are available immediately.
                if not tmdb._load_cache(ct, resolved_id):
                    try:
                        data = tmdb._fetch_details(resolved_id, ct)
                        tmdb._save_cache(ct, resolved_id, data)
                    except Exception:
                        pass
        except Exception:
            pass
    user_store.add_to_archive(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id, source="web")
    Path(config.PROFILE_STALE_FLAG).touch()
    uid = _widget_uid("aa", title, ct, tmdb_id)
    return render_template("_rating_prompt.html", title=title, content_type=ct,
                           tmdb_id=tmdb_id, uid=uid)


@app.route("/classics/seen", methods=["POST"])
def classics_seen() -> str:
    """Seen it on the Seen It page: same archive add, no rating prompt.

    Returns nothing, so the card is removed from the page. A saved title also
    leaves the watchlist, like the other Seen it controls.
    """
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if title and _title_state(title, ct, _load_user_state(), tmdb_id)["in_watchlist"]:
        user_store.mark_watched_from_watchlist(config.EVENT_DB_PATH, title, ct, tmdb_id=tmdb_id)
        Path(config.PROFILE_STALE_FLAG).touch()
    else:
        archive_add()
    return ""


@app.route("/archive/resolve", methods=["POST"])
def archive_resolve() -> str:
    return _resolve_title("archive")


@app.route("/watchlist/resolve", methods=["POST"])
def watchlist_resolve() -> str:
    """Add title on the Watchlist: the Archive's TMDB match picker, saving to the Watchlist."""
    return _resolve_title("watchlist")


def _resolve_title(target: str) -> str:
    """Render the TMDB match picker for a typed title; `target` is "archive" or "watchlist"."""
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()

    if not config.TMDB_API_KEY:
        return render_template(
            "_archive_disambiguate.html", title=title, content_type=ct, target=target,
            api_key_missing=True, both_failed=False,
            hinted_type_failed=False, alternate_type_failed=False, candidates=[],
        )

    from recommender.tmdb_client import TmdbClient
    tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
    result = tmdb.get_disambiguation_candidates(title, ct)

    watched_index: dict[tuple[str, int], str] = {}
    try:
        ctx = _get_context()
        for e in ctx.watch_index.entries:
            tid = e.get("tmdb_id")
            if tid:
                watched_index.setdefault((e.get("content_type", "tv"), tid), e.get("title", ""))
    except Exception:
        pass

    candidates = []
    for cand in result.candidates:
        key = (cand.content_type, cand.tmdb_id)
        conflict = user_store.find_conflict(config.EVENT_DB_PATH, cand.content_type, cand.tmdb_id)
        if conflict is None and key in watched_index:
            conflict = {"source": "watched", "title": watched_index[key]}
        # The original title only earns its place when it differs from the
        # display title -- otherwise it is the same string twice.
        original = cand.original_title if cand.original_title != cand.title else ""
        candidates.append({
            "tmdb_id": cand.tmdb_id,
            "content_type": cand.content_type,
            "title": cand.title,
            "year": cand.year,
            "poster_path": cand.poster_path,
            "conflict": conflict,
            "overview": cand.overview,
            "original_title": original,
            "original_language": (cand.original_language or "").upper(),
            "vote_average": cand.vote_average,
            "vote_count": cand.vote_count,
            "tmdb_url": f"https://www.themoviedb.org/{'tv' if cand.content_type == 'tv' else 'movie'}/{cand.tmdb_id}",
        })

    return render_template(
        "_archive_disambiguate.html", title=title, content_type=ct, target=target,
        api_key_missing=False,
        both_failed=result.hinted_type_failed and result.alternate_type_failed,
        hinted_type_failed=result.hinted_type_failed,
        alternate_type_failed=result.alternate_type_failed,
        candidates=candidates,
    )


@app.route("/archive/confirm", methods=["POST"])
def archive_confirm() -> str:
    resolution = request.form.get("resolution")
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()

    if resolution == "unmatched":
        user_store.add_to_archive(config.EVENT_DB_PATH, title, ct, tmdb_id=None, source="web")
        final_title = title
    elif resolution in ("add", "mark_watched"):
        if tmdb_id is None:
            return "Missing tmdb_id", 400
        final_title = _tmdb_canonical_title(title, ct, tmdb_id)
        if resolution == "mark_watched":
            user_store.mark_watched_from_watchlist(config.EVENT_DB_PATH, final_title, ct, tmdb_id=tmdb_id)
        else:
            user_store.add_to_archive(config.EVENT_DB_PATH, final_title, ct, tmdb_id=tmdb_id, source="web")
    else:
        return "Invalid resolution", 400

    Path(config.PROFILE_STALE_FLAG).touch()
    uid = _widget_uid("aa", final_title, ct, tmdb_id)
    return render_template("_rating_prompt.html", title=final_title, content_type=ct,
                           tmdb_id=tmdb_id, uid=uid)


@app.route("/watchlist/confirm", methods=["POST"])
def watchlist_confirm() -> Response | tuple[str, int]:
    """Save the match picked in the Watchlist's Add title picker, then reload the Watchlist."""
    resolution = request.form.get("resolution")
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    tmdb_id = request.form.get("tmdb_id", type=int)
    if not title:
        return "Missing title", 400
    _ensure_user_store_once()

    if resolution == "unmatched":
        tmdb_id = None
        final_title = title
    elif resolution == "add":
        if tmdb_id is None:
            return "Missing tmdb_id", 400
        final_title = _tmdb_canonical_title(title, ct, tmdb_id)
    else:
        return "Invalid resolution", 400

    user_store.save_title(config.EVENT_DB_PATH, final_title, ct, tmdb_id=tmdb_id)
    resp = Response("")
    resp.headers["HX-Refresh"] = "true"
    return resp


def _tmdb_canonical_title(title: str, ct: str, tmdb_id: int) -> str:
    """TMDB's own name for the picked match, caching its details so the poster shows at once."""
    if not config.TMDB_API_KEY:
        return title
    from recommender.tmdb_client import TmdbClient
    tmdb = TmdbClient(api_key=config.TMDB_API_KEY, cache_dir=config.CACHE_DIR)
    data = tmdb._load_cache(ct, tmdb_id)
    if not data:
        try:
            data = tmdb._fetch_details(tmdb_id, ct)
            tmdb._save_cache(ct, tmdb_id, data)
        except Exception:
            data = None
    if data:
        return data.get("name") or data.get("title") or title
    return title


@app.route("/archive/rate", methods=["POST"])
def archive_rate() -> str:
    title = (request.form.get("title") or "").strip()
    ct = request.form.get("content_type", "tv")
    rating = request.form.get("rating", "")
    tmdb_id = request.form.get("tmdb_id", type=int)
    context = request.form.get("context", "")
    if not title:
        return "Missing title", 400
    if rating == "skip":
        return "" if context == "watchlist" else '<span class="mono" style="font-size:0.58rem; color:var(--yours);">added</span>'
    _ensure_user_store_once()
    user_store.rate_title(config.EVENT_DB_PATH, title, ct, rating, tmdb_id=tmdb_id)
    if context == "watchlist":
        return ""
    current = None if rating == "clear" else rating
    uid = _widget_uid("rt", title, ct, tmdb_id)
    return render_template("_rating_state.html", title=title, content_type=ct,
                           tmdb_id=tmdb_id, current_rating=current, uid=uid)


@app.route("/help")
def help_page() -> str:
    return render_template("help.html")


@app.route("/healthz")
def healthz():
    index_path = Path(config.WATCH_INDEX_PATH)
    profile_path = Path(config.TASTE_PROFILE_PATH)
    if not index_path.exists() or not profile_path.exists():
        return jsonify({"status": "not ready", "reason": "setup not run", "version": _app_version()}), 503
    running = job_registry.running_jobs()
    if running:
        return jsonify({"status": "busy", "running_jobs": len(running), "version": _app_version()}), 200
    return jsonify({"status": "ok", "version": _app_version()}), 200


def _resolve_log_path(log_name: str | None) -> tuple[str, Path]:
    requested_name = (log_name or "app").strip().lower()
    if requested_name == "web":
        return "web", Path(config.APP_LOG_PATH).with_name("web.log")
    return "app", Path(config.APP_LOG_PATH)


def _read_log_lines(log_name: str, n: int) -> list[str]:
    _, log_path = _resolve_log_path(log_name)
    if not log_path.exists():
        return []
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
        return raw.splitlines()[-n:]
    except OSError:
        return []


def _parse_n_value(raw_value: str | None) -> int:
    try:
        return min(int(raw_value or 200), 1000)
    except (ValueError, TypeError):
        return 200


def _parse_n() -> int:
    return _parse_n_value(request.args.get("n", 200))


@app.route("/logs")
def logs_page() -> str:
    n = _parse_n()
    log_name, log_path = _resolve_log_path(request.args.get("file"))
    lines = _read_log_lines(log_name, n)
    return render_template(
        "logs.html",
        lines=lines,
        log_name=log_name,
        log_path=str(log_path),
        n=n,
    )


@app.route("/logs/lines")
def logs_lines() -> str:
    """Partial used by HTMX refresh — returns only the log line fragment."""
    n = _parse_n()
    log_name, _ = _resolve_log_path(request.args.get("file"))
    lines = _read_log_lines(log_name, n)
    return render_template("_log_lines.html", lines=lines)


@app.route("/logs/clear", methods=["POST"])
def logs_clear() -> Response:
    log_name, log_path = _resolve_log_path(request.form.get("file") or request.args.get("file"))
    n = _parse_n_value(request.form.get("n") or request.args.get("n"))
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("", encoding="utf-8")
    except OSError as exc:
        return Response(f"Failed to clear {log_name} log: {exc}", status=500)
    return redirect(url_for("logs_page", file=log_name, n=n))


@app.route("/status")
def status():
    index_entries = 0
    try:
        ctx = _get_context()
        index_entries = len(ctx.watch_index.entries)
    except Exception:
        pass

    enrichment_count = 0
    enrichment_index = Path(config.ENRICHMENT_CACHE_DIR) / "index.json"
    if enrichment_index.exists():
        try:
            enrichment_count = len(json.loads(enrichment_index.read_text()))
        except Exception:
            pass

    # Event store info
    try:
        import_info = event_store.get_import_info(config.EVENT_DB_PATH)
    except Exception:
        import_info = {}

    running = job_registry.running_jobs()
    return jsonify({
        "status": "ok",
        "provider": config.LLM_PROVIDER,
        "models": config.LLM_MODELS.get(config.LLM_PROVIDER, {}),
        "watch_index_entries": index_entries,
        "enrichment_count": enrichment_count,
        "taste_profile_built_at": _profile_built_at(),
        "imdb_ratings_refreshed_at": (
            built.isoformat() if (built := imdb_ratings.refreshed_at(config.IMDB_RATINGS_DB_PATH)) else None
        ),
        "event_store_ready": len(import_info) > 0,
        "event_store_import_count": len(import_info),
        "event_store_path": config.EVENT_DB_PATH,
        "running_jobs": len(running),
        "jobs": [
            {
                "id": j.id,
                "label": j.label,
                "status": j.status,
                "elapsed_seconds": round(j.elapsed_seconds, 1),
                "error": j.error,
            }
            for j in job_registry.recent_jobs(5)
        ],
    })


# ── Settings ──────────────────────────────────────────────────────────────────

_CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"
_DEFAULT_LLM_API_KEY_ENVS = dict(config.LLM_DEFAULT_API_KEY_ENVS)
_SETTINGS_DEFAULTS = {
    "provider": "anthropic",
    "models": {
        "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-5-5"},
        "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
        "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
        "tollfree": {"fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5"},
    },
    "llm": {
        "timeout_fast": 30, "timeout_reason": 60,
        "timeout_profile_batch": 60, "timeout_profile_merge": 300,
        "tokens_fast": 200, "tokens_intent": 650, "tokens_ranking": 2000,
        "tokens_suggestions": 1000, "tokens_profile_batch": 13000,
        "tokens_profile_merge": 26000, "tokens_abandoned": 500,
        "profile_batch_size": 200, "rate_limit_wait": 65,
    },
    "scoring": {
        "use_viewing_signals": False,
        "weight_completion": 0.5, "weight_rewatch": 0.3, "weight_recency": 0.2,
        "default_tv_runtime": 45, "default_movie_runtime": 90, "rewatch_saturation": 5,
    },
    "default_top_n": 3, "min_vote_count": 20, "min_rating": 0, "min_year": 0,
    "recency_half_life_days": 90, "watch_region": "US", "streaming_platforms": [],
    "returning_shows_lookback_days": 730,
    "wizard": {"max_questions": 4, "min_questions": 4, "max_tokens": 2000},
    "manual": {"timestamp": "now", "tv_duration_minutes": 45, "movie_duration_minutes": 120},
    "log_level": "WARNING",
}

_PROFILE_REBUILD_LLM_KEYS = (
    "timeout_profile_batch", "timeout_profile_merge",
    "tokens_profile_batch", "tokens_profile_merge",
    "profile_batch_size", "rate_limit_wait",
)
_PROFILE_REBUILD_SCORING_KEYS = (
    "use_viewing_signals",
    "weight_completion", "weight_rewatch", "weight_recency",
    "default_tv_runtime", "default_movie_runtime", "rewatch_saturation",
)


def _read_yaml(path: Path) -> dict:
    # A folder here is Docker's doing; the save below says how to fix it.
    if not path.is_file():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _local_config_path() -> Path:
    # Under the app home (STREAMLINE_HOME), not next to the shipped config.yaml.
    return Path(config.LOCAL_CONFIG_PATH)


def _load_config_yaml() -> dict:
    """The settings in effect: config.yaml with config.local.yaml on top."""
    return _merge_settings_defaults(_read_yaml(_CONFIG_PATH), _read_yaml(_local_config_path()))


def _local_overrides(local: dict, base: dict, cfg: dict) -> dict:
    """Update local so that base plus local gives cfg, keeping only real differences.

    Keys cfg doesn't mention (watch-history paths, profiles) are left alone.
    """
    for key, value in cfg.items():
        base_value = base.get(key)
        if isinstance(value, dict) and isinstance(base_value, dict):
            existing = local.get(key)
            nested = _local_overrides(existing if isinstance(existing, dict) else {}, base_value, value)
            if nested:
                local[key] = nested
            else:
                local.pop(key, None)
        elif value != base_value:
            local[key] = value
        else:
            local.pop(key, None)
    return local


def _save_config_yaml(cfg: dict) -> None:
    """Save settings into config.local.yaml, never config.yaml.

    config.yaml is tracked in git; writing it would make the next git pull
    fail for anyone who saved a setting. Only values that differ from
    config.yaml are written, so later changes to its defaults still apply.
    """
    path = _local_config_path()
    local = _local_overrides(_read_yaml(path), _read_yaml(_CONFIG_PATH), cfg)
    with open(path, "w") as f:
        f.write("# Local Streamline settings, loaded after config.yaml. Gitignored.\n")
        f.write("# The Settings page writes here; watch-history paths live here too.\n\n")
        yaml.dump(local, f, default_flow_style=False, sort_keys=False, allow_unicode=True)


def _merge_settings_defaults(target: dict, source: dict) -> dict:
    for key, value in source.items():
        if isinstance(value, dict):
            existing = target.get(key)
            if not isinstance(existing, dict):
                existing = {}
            target[key] = _merge_settings_defaults(existing, value)
            continue
        target[key] = value
    return target


def _resolve_settings_config(raw_cfg: dict | None = None) -> dict:
    cfg = deepcopy(_SETTINGS_DEFAULTS)
    return _merge_settings_defaults(cfg, raw_cfg or {})


_KEY_LABELS = {
    "TMDB_API_KEY": "TMDB",
    "ANTHROPIC_API_KEY": "Anthropic (Claude)",
    "GEMINI_API_KEY": "Google Gemini",
    "OPENAI_API_KEY": "OpenAI",
    "TVDB_API_KEY": "TheTVDB",
    "PLEX_URL": "Plex server URL",
    "PLEX_TOKEN": "Plex token",
    "PLEX_WEBHOOK_TOKEN": "Plex webhook token",
    "RADARR_URL": "Radarr address",
    "RADARR_API_KEY": "Radarr API key",
    "SONARR_URL": "Sonarr address",
    "SONARR_API_KEY": "Sonarr API key",
}
# Not secret, so the page shows it in full.
_PLAIN_KEYS = {"PLEX_URL", "RADARR_URL", "SONARR_URL"}


def _settings_keys() -> list[dict]:
    """Each key's state for the page. Secret values never leave the server."""
    saved = config.read_keys_file(config.KEYS_PATH)
    rows = []
    for name in config.SETTINGS_KEY_NAMES:
        value = saved.get(name) or os.environ.get(name, "")
        if saved.get(name):
            source = "settings"
        elif value:
            source = "environment"
        else:
            source = None
        if name in _PLAIN_KEYS:
            shown = value
        else:
            shown = value[-4:] if len(value) > 8 else ""
        rows.append({
            "name": name, "label": _KEY_LABELS[name], "source": source,
            "shown": shown, "secret": name not in _PLAIN_KEYS,
        })
    return rows


def _save_keys_file(keys: dict[str, str]) -> None:
    """Write data/keys.env readable by the owner only, replacing it in one step."""
    path = config.KEYS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Keys saved on the Settings page. They win over the environment.\n")
        for name in config.SETTINGS_KEY_NAMES:
            if keys.get(name):
                f.write(f"{name}={keys[name]}\n")
    os.replace(tmp, path)


_WATCH_EXPORTS = (
    ("netflix", "Netflix"), ("prime", "Prime Video"), ("apple_tv", "Apple TV"),
    ("disney", "Disney+"), ("hbo", "Max (HBO)"),
)
# The checkout by default, or the STREAMLINE_HOME folder when one is selected.
_APP_HOME = Path(config.APP_HOME)


def _app_relative(path: str) -> str:
    try:
        return str(Path(path).relative_to(_APP_HOME))
    except ValueError:
        return path


def _settings_exports() -> list[dict]:
    """Each watch-history export as setup will read it, with its saved event count."""
    counts = event_store.get_import_info(config.EVENT_DB_PATH)
    rows = []
    for provider, label in _WATCH_EXPORTS:
        paths = config.PLATFORM_PATHS.get(provider) or []
        rows.append({
            "provider": provider, "label": label,
            "paths": [_app_relative(path) for path in paths],
            "missing": [_app_relative(path) for path in paths if not Path(path).exists()],
            "event_count": counts.get(provider, {}).get("event_count", 0),
        })
    return rows


def _parse_exports(form, exports: list[dict]) -> dict[str, list[str] | None]:
    """New platform_paths from the form; providers the form leaves out keep theirs.

    Refuses an export path outside data/ or that does not exist, and turning
    off a provider whose events are saved: the next rebuild would delete them.
    """
    data_dir = os.path.join(os.path.realpath(_APP_HOME), "data")
    platform_paths = {}
    for row in exports:
        raw = form.get(f"export_{row['provider']}")
        if raw is None:
            continue
        paths = [line.strip() for line in raw.splitlines() if line.strip()]
        if [str(_APP_HOME / path) for path in paths] == (config.PLATFORM_PATHS.get(row["provider"]) or []):
            # Unchanged: a path that has gone missing must not block other settings.
            continue
        if not paths and row["event_count"]:
            raise ValueError(
                f"{row['label']} has {row['event_count']} saved watch events, and the next rebuild "
                f"would delete them without an export path. Keep its path to keep them."
            )
        for path in paths:
            # Only data/ is checked, so the page can't be used to probe other files.
            target = os.path.realpath(os.path.join(data_dir, os.pardir, path))
            if not target.startswith(data_dir + os.sep):
                raise ValueError(f"{row['label']} export must be inside the data folder: {path}")
            if not os.path.exists(target):
                raise ValueError(f"{row['label']} export not found on the server: {path}")
        platform_paths[row["provider"]] = paths or None
    return platform_paths


# The terminal command Settings asks for -> the button that runs it.
_REBUILD_ACTIONS = {
    "./recommend setup --refresh-data": "refresh_data",
    "./recommend setup --refresh-profile": "refresh_profile",
}


def _first_run_checklist() -> dict:
    """What a fresh install still needs before its first build."""
    provider = config.LLM_PROVIDER
    llm_key_name = config.get_llm_api_key_env(provider)
    # Read saved keys directly: a background job can hold off applying them to config.
    saved_keys = config.read_keys_file(config.KEYS_PATH)

    def key_set(name: str) -> bool:
        return bool(saved_keys.get(name) or getattr(config, name, "") or os.environ.get(name))

    exports = _settings_exports()
    manual = [path for path in (config.MANUAL_TV_PATH, config.MANUAL_MOVIES_PATH) if path and Path(path).exists()]
    return {
        "tmdb_key": key_set("TMDB_API_KEY"),
        "provider": provider,
        "llm_key_name": llm_key_name,
        "llm_key": provider == "local" or key_set(llm_key_name),
        "exports_found": [row["label"] for row in exports if row["paths"] and not row["missing"]],
        # Only paths someone set: a built-in default that isn't there is just unused.
        "exports_missing": [
            {"label": row["label"], "paths": row["missing"]}
            for row in exports if row["missing"] and row["provider"] in config.CONFIGURED_PLATFORMS
        ],
        "manual_lists": len(manual),
        "password_set": bool(os.environ.get("STREAMLINE_PASSWORD", "").strip()),
    }


def _render_settings_page(
    cfg: dict | None = None,
    *,
    saved: str | bool | None = None,
    error: str | None = None,
    rebuild_command: str | None = None,
    reload_deferred: bool = False,
    keys_saved: bool = False,
    backup_saved: bool = False,
    arr_saved: bool = False,
) -> str:
    resolved_cfg = _resolve_settings_config(cfg if cfg is not None else _load_config_yaml())
    return render_template(
        "settings.html", cfg=resolved_cfg, saved=saved, error=error,
        rebuild_command=rebuild_command,
        reload_deferred=reload_deferred,
        keys=_settings_keys(), keys_saved=keys_saved,
        exports=_settings_exports(), disney_profiles=", ".join(config.DISNEY_PROFILES),
        netflix_profiles=", ".join(config.NETFLIX_PROFILES),
        is_set_up=_is_set_up(), checklist=_first_run_checklist(), setup_run=setup_runs.current(),
        rebuild_action=_REBUILD_ACTIONS.get(rebuild_command or ""),
        backup_saved=backup_saved, backup_running=_backup_running(),
        backup_status=backup.last_status(), backups=backup.list_backups(),
        backup_settings={"keep": config.BACKUP_KEEP, "folder": config.BACKUP_FOLDER or "",
                         "rclone_remote": config.BACKUP_RCLONE_REMOTE or ""},
        rclone_installed=backup.rclone_installed(),
        arr_saved=arr_saved, arr_services=_arr_services(),
    )


def _apply_runtime_config_reload_locked() -> None:
    global _ctx, _config_reload_pending
    importlib.reload(config)
    _ctx = None  # next request will rebuild context
    _config_reload_pending = False


def _reload_app_config() -> bool:
    global _config_reload_pending
    with _ctx_lock:
        running = job_registry.running_jobs()
        if running:
            _config_reload_pending = True
            log.warning(
                "Deferring config reload — %d job(s) still running: %s",
                len(running),
                ", ".join(j.label for j in running),
            )
            return False
        _apply_runtime_config_reload_locked()
    log.info("Config reloaded from config.yaml with config.local.yaml overrides if present")
    return True


def _maybe_apply_deferred_reload(_job=None) -> None:
    with _ctx_lock:
        if not _config_reload_pending:
            return
        if job_registry.running_jobs():
            return
        _apply_runtime_config_reload_locked()
    log.info("Applied deferred config reload after background jobs finished")


job_registry.add_completion_callback(_maybe_apply_deferred_reload)


def _parse_int_field(form, key: str, default: int) -> int:
    value = (form.get(key) or "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer.") from exc


def _parse_float_field(form, key: str, default: float) -> float:
    value = (form.get(key) or "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be a number.") from exc


def _parse_manual_timestamp(form, current_cfg: dict) -> str:
    mode = (form.get("manual_timestamp_mode") or "").strip() or (
        "now" if current_cfg["manual"]["timestamp"] == "now" else "fixed"
    )
    if mode == "now":
        return "now"
    date_value = (form.get("manual_timestamp_date") or "").strip()
    if not date_value:
        fallback = current_cfg["manual"]["timestamp"]
        date_value = fallback if fallback != "now" else "2022-01-01"
    try:
        datetime.strptime(date_value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("manual_timestamp_date must use YYYY-MM-DD.") from exc
    return date_value


def _settings_refresh_flags(previous_cfg: dict, updated_cfg: dict) -> tuple[bool, bool]:
    refresh_data = any(
        previous_cfg["manual"][key] != updated_cfg["manual"][key]
        for key in ("timestamp", "tv_duration_minutes", "movie_duration_minutes")
    )
    refresh_profile = refresh_data or any(
        previous_cfg["scoring"][key] != updated_cfg["scoring"][key]
        for key in _PROFILE_REBUILD_SCORING_KEYS
    )
    refresh_profile = refresh_profile or (
        previous_cfg["recency_half_life_days"] != updated_cfg["recency_half_life_days"]
    )
    refresh_profile = refresh_profile or any(
        previous_cfg["llm"][key] != updated_cfg["llm"][key]
        for key in _PROFILE_REBUILD_LLM_KEYS
    )
    return refresh_profile, refresh_data


@app.route("/settings", methods=["GET"])
def settings_page() -> str:
    saved = request.args.get("saved")
    rebuild_command = request.args.get("rebuild_command")
    reload_deferred = request.args.get("reload_deferred") == "1"
    return _render_settings_page(
        saved=saved, rebuild_command=rebuild_command,
        reload_deferred=reload_deferred,
        keys_saved=request.args.get("keys_saved") == "1",
        backup_saved=request.args.get("backup_saved") == "1",
        arr_saved=request.args.get("arr_saved") == "1",
    )


@app.route("/settings/keys", methods=["POST"])
def settings_keys_save() -> Response:
    """Save keys from the Settings page. A blank field leaves that key as it is."""
    keys = config.read_keys_file(config.KEYS_PATH)
    for name in config.SETTINGS_KEY_NAMES:
        # Keys never contain whitespace; dropping it also keeps one key per line.
        value = "".join((request.form.get(f"key_{name}") or "").split())
        if request.form.get(f"clear_{name}"):
            keys.pop(name, None)
        elif value:
            keys[name] = value
    _save_keys_file(keys)
    reload_applied = _reload_app_config()
    return redirect(url_for(
        "settings_page", keys_saved="1",
        reload_deferred="0" if reload_applied else "1",
    ) + "#keys")


# ── Settings: Radarr and Sonarr ───────────────────────────────────────────────

_ARR_SERVICES = (("radarr", "Radarr", "movie"), ("sonarr", "Sonarr", "tv"))


def _arr_choices(service: str, root_folders: list[str] | None = None,
                 profiles: list[str] | None = None, message: str = "", ok: bool = False) -> dict:
    """What the root folder and quality profile pickers show. Until the service has been
    asked, the saved choice is the only option; it is kept in the list when the service no longer has it."""
    content_type = "movie" if service == "radarr" else "tv"
    label = "Radarr" if service == "radarr" else "Sonarr"
    folder, profile = _arr_destination(content_type)
    folders = list(root_folders if root_folders is not None else ([folder] if folder else []))
    names = list(profiles if profiles is not None else ([profile] if profile else []))
    if folder and folder not in folders:
        folders.append(folder)
    if profile and profile not in names:
        names.append(profile)
    return {"service": service, "label": label, "root_folders": folders, "profiles": names,
            "selected_folder": folder, "selected_profile": profile, "message": message, "ok": ok}


def _arr_services() -> list[dict]:
    return [_arr_choices(service) for service, _label, _ct in _ARR_SERVICES]


@app.route("/settings/arr/test", methods=["POST"])
def settings_arr_test() -> str:
    """Ask a service with the saved address and key, and answer with the pickers filled in."""
    service = request.form.get("service", "")
    if service not in {name for name, _label, _ct in _ARR_SERVICES}:
        return "Unknown service", 400
    client = _arr_client("movie" if service == "radarr" else "tv")
    if client is None:
        choices = _arr_choices(service, message="Save the address and API key under Keys first.")
        return render_template("_arr_choices.html", **choices)
    try:
        version = client.status().get("version", "")
        folders = [f["path"] for f in client.root_folders()]
        profiles = [p["name"] for p in client.quality_profiles()]
    except arr.ArrError as exc:
        return render_template("_arr_choices.html", **_arr_choices(service, message=str(exc)))
    message = f"Connected. {client.name} {version}, {len(folders)} root folders, {len(profiles)} quality profiles."
    return render_template("_arr_choices.html", **_arr_choices(service, folders, profiles, message, ok=True))


@app.route("/settings/arr", methods=["POST"])
def settings_arr_save() -> Response:
    """Save where each service puts what the watchlist sends it. Blank means its first."""
    chosen = {
        service: {
            "root_folder": (request.form.get(f"{service}_root_folder") or "").strip(),
            "quality_profile": (request.form.get(f"{service}_quality_profile") or "").strip(),
        }
        for service, _label, _ct in _ARR_SERVICES
    }
    _save_config_yaml({"arr": chosen})
    reload_applied = _reload_app_config()
    return redirect(url_for(
        "settings_page", arr_saved="1",
        reload_deferred="0" if reload_applied else "1",
    ) + "#arr")


@app.route("/settings/backups", methods=["POST"])
def settings_backup_now() -> Response:
    _start_backup(force=True)
    return redirect(url_for("settings_page") + "#backups")


@app.route("/settings/backups/places", methods=["POST"])
def settings_backup_places() -> Response | str:
    """Save where backups go. Blank fields turn that place off."""
    folder = (request.form.get("backup_folder") or "").strip()
    remote = (request.form.get("backup_rclone_remote") or "").strip()
    try:
        keep = _parse_int_field(request.form, "backup_keep", config.BACKUP_KEEP)
        if not 1 <= keep <= 100:
            raise ValueError("Keep must be between 1 and 100 backups.")
        if folder and not (Path(folder).is_absolute() and Path(folder).is_dir()):
            raise ValueError(f"{folder} is not a folder the server can see. Use its full path, "
                             "and check the drive is mounted.")
        if remote and ":" not in remote:
            raise ValueError("The rclone remote needs its name and a colon, like gdrive:Streamline.")
        if _local_config_path().is_dir():
            raise ValueError("config.local.yaml is a folder, so settings can't be saved.")
    except ValueError as exc:
        return _render_settings_page(saved=False, error=str(exc))
    _save_config_yaml({"backup": {"keep": keep, "folder": folder or None, "rclone_remote": remote or None}})
    _reload_app_config()
    return redirect(url_for("settings_page", backup_saved="1") + "#backups")


@app.route("/settings/backups/status")
def settings_backup_status() -> Response:
    """Polled while a backup runs; reloads the page once it has finished."""
    if _backup_running():
        return Response(status=204)
    return Response("", headers={"HX-Refresh": "true"})


@app.route("/settings/backups/<name>")
def settings_backup_download(name: str) -> Response:
    if not backup.NAME_RE.match(name):
        abort(404)
    return send_from_directory(backup.BACKUP_DIR, name, as_attachment=True)


@app.route("/settings", methods=["POST"])
def settings_save() -> str:
    cfg = _load_config_yaml()
    current_cfg = _resolve_settings_config(cfg)
    form = request.form

    try:
        if _local_config_path().is_dir():
            raise ValueError(
                "config.local.yaml is a folder, so settings can't be saved. Docker makes one when the file "
                "is missing. Stop the container, delete that folder, run touch config.local.yaml, and start again."
            )
        llm_values = {
            key: _parse_int_field(form, f"llm_{key}", current_cfg["llm"][key])
            for key in (
                "timeout_fast", "timeout_reason", "timeout_profile_batch", "timeout_profile_merge",
                "tokens_fast", "tokens_intent", "tokens_ranking", "tokens_suggestions",
                "tokens_profile_batch", "tokens_profile_merge", "tokens_abandoned",
                "profile_batch_size", "rate_limit_wait",
            )
        }
        scoring_values = {
            "use_viewing_signals": form.get("use_viewing_signals") == "on",
            "weight_completion": _parse_float_field(form, "weight_completion", current_cfg["scoring"]["weight_completion"]),
            "weight_rewatch": _parse_float_field(form, "weight_rewatch", current_cfg["scoring"]["weight_rewatch"]),
            "weight_recency": _parse_float_field(form, "weight_recency", current_cfg["scoring"]["weight_recency"]),
            "default_tv_runtime": _parse_int_field(form, "default_tv_runtime", current_cfg["scoring"]["default_tv_runtime"]),
            "default_movie_runtime": _parse_int_field(form, "default_movie_runtime", current_cfg["scoring"]["default_movie_runtime"]),
            "rewatch_saturation": _parse_int_field(form, "rewatch_saturation", current_cfg["scoring"]["rewatch_saturation"]),
        }
        recommendation_values = {
            "default_top_n": _parse_int_field(form, "default_top_n", current_cfg["default_top_n"]),
            "min_vote_count": _parse_int_field(form, "min_vote_count", current_cfg["min_vote_count"]),
            "min_rating": _parse_float_field(form, "min_rating", current_cfg["min_rating"]),
            "min_year": _parse_int_field(form, "min_year", current_cfg["min_year"]),
            "recency_half_life_days": _parse_int_field(form, "recency_half_life_days", current_cfg["recency_half_life_days"]),
            "returning_shows_lookback_days": _parse_int_field(
                form, "returning_shows_lookback_days", current_cfg["returning_shows_lookback_days"]),
        }
        wizard_values = {
            key: _parse_int_field(form, f"wizard_{key}", current_cfg["wizard"][key])
            for key in ("max_questions", "min_questions", "max_tokens")
        }
        export_paths = _parse_exports(form, _settings_exports())
        manual_values = {
            "timestamp": _parse_manual_timestamp(form, current_cfg),
            "tv_duration_minutes": _parse_int_field(form, "manual_tv_duration", current_cfg["manual"]["tv_duration_minutes"]),
            "movie_duration_minutes": _parse_int_field(form, "manual_movie_duration", current_cfg["manual"]["movie_duration_minutes"]),
        }
    except ValueError as exc:
        return _render_settings_page(cfg=current_cfg, saved=False, error=str(exc))

    w_comp = scoring_values["weight_completion"]
    w_rew = scoring_values["weight_rewatch"]
    w_rec = scoring_values["weight_recency"]
    if abs((w_comp + w_rew + w_rec) - 1.0) > 0.01:
        return _render_settings_page(
            cfg=current_cfg, saved=False,
            error=f"Scoring weights must sum to 1.0 (got {w_comp + w_rew + w_rec:.2f})",
        )

    cfg["provider"] = form.get("provider", "anthropic")
    cfg.setdefault("models", {})
    for p in ["anthropic", "gemini", "openai", "tollfree"]:
        existing = cfg["models"].get(p, {})
        provider_cfg = {
            "fast": (form.get(f"{p}_fast") or existing.get("fast", "")).strip(),
            "reason": (form.get(f"{p}_reason") or existing.get("reason", "")).strip(),
        }
        submitted_api_key_env = form.get(f"{p}_api_key_env")
        api_key_env = (
            str(existing.get("api_key_env") or "").strip()
            if submitted_api_key_env is None
            else submitted_api_key_env.strip()
        )
        default_env = _DEFAULT_LLM_API_KEY_ENVS.get(p, "")
        if api_key_env and api_key_env != default_env:
            provider_cfg["api_key_env"] = api_key_env
        elif existing.get("api_key_env") not in (None, "", default_env):
            # Clearing a custom name: an overlay can't delete config.yaml's key, and
            # dropping the key here would leave config.local.yaml's one in place, so
            # name the default explicitly.
            provider_cfg["api_key_env"] = default_env
        cfg["models"][p] = provider_cfg
    base_url = (form.get("openai_base_url") or "").strip()
    cfg["models"]["openai"]["base_url"] = base_url if base_url else None

    llm = cfg.setdefault("llm", {})
    llm.update(llm_values)
    scoring = cfg.setdefault("scoring", {})
    scoring.update(scoring_values)
    cfg.update(recommendation_values)
    cfg["watch_region"] = form.get("watch_region", "US").strip().upper()
    platforms_str = form.get("streaming_platforms", "").strip()
    cfg["streaming_platforms"] = [p.strip() for p in platforms_str.split(",") if p.strip()] if platforms_str else []
    manual = cfg.setdefault("manual", {})
    manual.update(manual_values)
    wizard = cfg.setdefault("wizard", {})
    wizard.update(wizard_values)
    cfg["log_level"] = form.get("log_level", "WARNING")
    exports_changed = False
    if export_paths:
        platform_paths = cfg.setdefault("platform_paths", {})
        exports_changed = any(
            [str(_APP_HOME / path) for path in paths or []] != (config.PLATFORM_PATHS.get(provider) or [])
            for provider, paths in export_paths.items()
        )
        # One path stays a plain string, as people write it by hand.
        platform_paths.update({
            provider: paths[0] if paths and len(paths) == 1 else paths
            for provider, paths in export_paths.items()
        })
    if "disney_profiles" in form:
        profiles = [name.strip() for name in form["disney_profiles"].split(",") if name.strip()]
        exports_changed = exports_changed or profiles != list(config.DISNEY_PROFILES)
        cfg["disney_profiles"] = profiles
    if "netflix_profiles" in form:
        profiles = [name.strip() for name in form["netflix_profiles"].split(",") if name.strip()]
        exports_changed = exports_changed or profiles != list(config.NETFLIX_PROFILES)
        cfg["netflix_profiles"] = profiles

    updated_cfg = _resolve_settings_config(cfg)
    refresh_profile, refresh_data = _settings_refresh_flags(current_cfg, updated_cfg)
    if exports_changed:
        refresh_profile = refresh_data = True

    _save_config_yaml(cfg)
    reload_applied = _reload_app_config()

    rebuild_command = None
    if not _is_set_up():
        pass  # the first build does all of this, and Get started offers it
    elif refresh_data:
        rebuild_command = "./recommend setup --refresh-data"
    elif refresh_profile:
        rebuild_command = "./recommend setup --refresh-profile"

    return redirect(url_for(
        "settings_page",
        saved="1",
        rebuild_command=rebuild_command or "",
        reload_deferred="1" if not reload_applied else "0",
    ))


@app.route("/setup/run", methods=["POST"])
def setup_run() -> Response | str:
    """Start a setup run from Settings. Paid runs need the cost box ticked."""
    action = request.form.get("action", "")
    if action not in setup_runs.ACTIONS:
        return _render_settings_page(saved=False, error="Unknown rebuild."), 400
    if action in setup_runs.PAID_ACTIONS and request.form.get("confirm_cost") != "1":
        return _render_settings_page(
            saved=False, error="This makes paid AI calls. Tick the box to confirm, then start it again.")
    if not setup_runs.start(action):
        return _render_settings_page(saved=False, error="A rebuild is already running. Wait for it to finish.")
    return redirect(url_for("settings_page") + ("#rebuild" if _is_set_up() else "#get-started"))


@app.route("/setup/status")
def setup_status() -> Response | str:
    """The current or last run, for Settings to poll.

    A page with a run going polls with watching=1. An idle page polls slowly with
    since=<its last run's start> and only hears back once a new run has started,
    from here or a terminal.
    """
    run = setup_runs.current()
    since = request.args.get("since")
    if since is not None:
        started = str((run["status"] or {}).get("started_at") or 0)
        if run["running"] or started != since:
            return Response("", headers={"HX-Refresh": "true"})
        return Response(status=204)  # nothing new; htmx leaves the page alone
    html = render_template("_setup_status.html", setup_run=run, is_set_up=_is_set_up())
    if request.args.get("watching") and not run["running"]:
        # The run the page was watching ended; reload so the buttons and checklist catch up.
        return Response(html, headers={"HX-Refresh": "true"})
    return html


# ── Read-only API ─────────────────────────────────────────────────────────────
# Imported last: the blueprint calls back into the helpers defined above.
from recommender.api import api as _api_blueprint  # noqa: E402

app.register_blueprint(_api_blueprint)


# ── Startup validation ─────────────────────────────────────────────────────────

def validate_config() -> None:
    """Check required config. Called by run() and the systemd preflight check."""
    if not config.TMDB_API_KEY:
        raise RuntimeError("TMDB_API_KEY must be set.")
    try:
        create_client()
    except (RuntimeError, ValueError) as exc:
        raise RuntimeError(str(exc)) from exc


# ── Application entry point ───────────────────────────────────────────────────

def run() -> None:
    from recommender.log import setup_logging
    setup_logging()
    try:
        validate_config()
    except RuntimeError as exc:
        # Still start: Settings is where keys are added on a fresh install.
        print(f"Note: {exc} Open Settings in the web UI.", file=sys.stderr)
    _start_backup_timer()  # gunicorn starts it with the first request instead
    host = os.environ.get("STREAMLINE_HOST", "127.0.0.1")
    port = int(os.environ.get("STREAMLINE_PORT", "5051"))
    print(f"Starting Streamline web UI at http://{host}:{port}")
    app.run(debug=False, host=host, port=port)


if __name__ == "__main__":
    # Run as a script this file is __main__, and api.py's import of
    # recommender.web loads a second copy with its own app and refresh state.
    # Serve that copy, so the API and /shows share one refresh job.
    from recommender import web as _canonical_web
    _canonical_web.run()
