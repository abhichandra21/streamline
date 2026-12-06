import json
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

import requests

log = logging.getLogger("recommender.tmdb")

MAX_DISCOVER_PAGES = 20

# The Find page's US now-playing list changes daily at most; a short TTL keeps
# "In theaters" honest without a call per request.
NOW_PLAYING_TTL_SECONDS = 6 * 3600

# How long "TMDB has no IMDb ID for this title" is trusted before asking again.
IMDB_ID_RETRY_AGE_SECONDS = 7 * 86400

TMDB_BASE = "https://api.themoviedb.org/3"

MOVIE_GENRE_IDS: dict[str, int] = {
    'action': 28, 'adventure': 12, 'animation': 16, 'comedy': 35,
    'crime': 80, 'documentary': 99, 'drama': 18, 'family': 10751,
    'fantasy': 14, 'history': 36, 'horror': 27, 'music': 10402,
    'mystery': 9648, 'romance': 10749, 'sci-fi': 878, 'thriller': 53,
    'war': 10752, 'western': 37,
}

TV_GENRE_IDS: dict[str, int] = {
    'action': 10759, 'adventure': 10759, 'animation': 16, 'comedy': 35,
    'crime': 80, 'documentary': 99, 'drama': 18, 'family': 10751,
    'kids': 10762, 'mystery': 9648, 'sci-fi': 10765,   # no TV thriller genre
    'war': 10768, 'western': 37,
}


@dataclass
class TmdbMetadata:
    tmdb_id: int
    content_type: str       # "tv" or "movie"
    title: str
    genres: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    cast: list[str] = field(default_factory=list)
    creator_or_director: str | None = None
    original_language: str = ""
    vote_average: float = 0.0
    vote_count: int = 0
    runtime_minutes: int | None = None
    release_year: int | None = None
    imdb_id: str | None = None
    # Filled from the local IMDb ratings copy (recommender/imdb_ratings.py);
    # None when the title has no IMDb rating or no local copy exists.
    imdb_rating: float | None = None
    imdb_votes: int | None = None

    @property
    def rating_source(self) -> str:
        return "imdb" if self.imdb_rating is not None else "tmdb"

    @property
    def rating(self) -> float:
        """IMDb rating when known, TMDB's otherwise."""
        return self.imdb_rating if self.imdb_rating is not None else self.vote_average

    @property
    def rating_votes(self) -> int:
        return self.imdb_votes if self.imdb_rating is not None else self.vote_count


@dataclass(frozen=True)
class CatalogTitle:
    """One Discover row for the Find page. Built from the list response only;
    no per-title detail fetch."""
    tmdb_id: int
    content_type: str       # "tv" or "movie"
    title: str
    year: int | None
    poster_path: str | None
    overview: str
    vote_average: float
    vote_count: int


@dataclass(frozen=True)
class CatalogPage:
    rows: tuple[CatalogTitle, ...]
    page: int
    total_pages: int


@dataclass
class MatchHints:
    """Source hints for ranking TMDB search candidates."""
    release_year: int | None = None
    runtime_minutes: int | None = None
    runtime_is_exact: bool = False
    language: str | None = None  # TMDB original_language code, e.g. "hi"
    # Earliest real watch (manual entries have a synthetic timestamp and never
    # set this). A title cannot have been watched before it existed.
    first_watch_date: date | None = None


@dataclass
class DisambiguationCandidate:
    """A ranked TMDB search result offered to the user for manual-add disambiguation.

    Everything below `score` comes free with the search response the candidate
    was built from. A title and a year alone cannot separate a remake from its
    original, or two regional films sharing a transliterated name, so the
    fields that can are carried through rather than discarded here.
    """
    tmdb_id: int
    content_type: str       # "tv" or "movie"
    title: str
    year: int | None
    poster_path: str | None
    score: float
    overview: str = ""
    original_title: str = ""
    original_language: str = ""
    vote_average: float = 0.0
    vote_count: int = 0


@dataclass
class DisambiguationResult:
    """Result of searching both content types for a manual-add title."""
    candidates: list[DisambiguationCandidate] = field(default_factory=list)
    hinted_type_failed: bool = False
    alternate_type_failed: bool = False


def _imdb_id_from_details(data: dict) -> str | None:
    """IMDb ID from a TMDB details payload: top level for movies, external_ids for TV."""
    external = data.get("external_ids")
    imdb_id = data.get("imdb_id") or (external.get("imdb_id") if isinstance(external, dict) else None)
    return imdb_id if isinstance(imdb_id, str) and imdb_id.startswith("tt") else None


def _normalize_for_match(s: str) -> str:
    """Lowercase, strip articles and punctuation for title comparison."""
    s = s.lower().strip()
    s = re.sub(r'^(the|a|an)\s+', '', s)
    s = re.sub(r'[^\w\s]', '', s)
    return s.strip()


def _title_similarity(query: str, candidate: str) -> float:
    """Score 0.0-1.0 for how well the candidate title matches the query.

    Deliberately has no containment/substring bonus: "Up" is a substring of
    "Up in the Air" and "Avatar" is a substring of "Avatar: The Way of
    Water", but those are unrelated or distinct works, not the same title
    with cosmetic differences. Plain sequence similarity handles genuine
    cosmetic variants (punctuation, minor spelling) without rewarding a
    short title for merely appearing inside an unrelated longer one.
    """
    nq = _normalize_for_match(query)
    nc = _normalize_for_match(candidate)
    if nq == nc:
        return 1.0
    return SequenceMatcher(None, nq, nc).ratio()


# Below this similarity, a candidate is not a plausible match for the source
# title at all -- distinct from resolve_title_confident's much stricter 0.9
# "is this THE title" bar. Used to catch cases like "Don" -> "America's
# Sweethearts", where the top-ranked candidate isn't related to the query.
_PLAUSIBLE_TITLE_THRESHOLD = 0.5


# TMDB's date can be a later regional or theatrical release than the one the
# viewer actually saw, so a candidate is only impossible past this margin.
_RELEASE_AFTER_WATCH_MARGIN_DAYS = 90

# A runtime only counts as evidence when the candidate is this close to the
# watched length; a 78% ratio is as good as no data.
_RUNTIME_CLOSE_RATIO = 0.85


def _candidate_release_date(candidate: dict) -> date | None:
    date_str = candidate.get("first_air_date") or candidate.get("release_date") or ""
    try:
        return date.fromisoformat(date_str[:10])
    except ValueError:
        return None


def _released_after_first_watch(candidate: dict, hints: MatchHints | None) -> bool:
    if not hints or not hints.first_watch_date:
        return False
    released = _candidate_release_date(candidate)
    if released is None:
        return False
    return (released - hints.first_watch_date).days > _RELEASE_AFTER_WATCH_MARGIN_DAYS


class AllCandidatesReleasedAfterWatch(Exception):
    """Search found results, but every one was released after the first watch."""


class TmdbRateLimitError(requests.HTTPError):
    """TMDB rejected a request because its rate limit was reached."""

    def __init__(self, retry_after_seconds: float | None, response=None):
        super().__init__("TMDB rate limit exceeded", response=response)
        self.retry_after_seconds = retry_after_seconds


def _is_plausible_title_match(source_title: str, candidate: dict) -> bool:
    """Return True if candidate's title or original title plausibly matches
    the source title (checked separately, since the localized title and the
    original-language title can differ completely)."""
    cand_title = candidate.get("name") or candidate.get("title") or ""
    cand_original = candidate.get("original_name") or candidate.get("original_title") or ""
    for cand in (cand_title, cand_original):
        if cand and _title_similarity(source_title, cand) >= _PLAUSIBLE_TITLE_THRESHOLD:
            return True
    return False


class TmdbClient:
    def __init__(self, api_key: str, cache_dir: str = "recommender/cache/tmdb"):
        self.api_key = api_key
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _get(self, endpoint: str, params: dict | None = None) -> dict:
        p = {"api_key": self.api_key}
        if params:
            p.update(params)
        # requests and urllib3 put the full URL, api_key included, into their
        # exception messages. Re-raise with messages that name only the
        # endpoint so callers can log or display them safely.
        try:
            resp = requests.get(f"{TMDB_BASE}/{endpoint}", params=p, timeout=10)
        except requests.RequestException as exc:
            raise requests.ConnectionError(
                f"TMDB request failed for {endpoint}: {type(exc).__name__}"
            ) from None
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            try:
                retry_after_seconds = max(0.0, float(retry_after))
            except (TypeError, ValueError):
                retry_after_seconds = None
            raise TmdbRateLimitError(retry_after_seconds, response=resp)
        if not resp.ok:
            raise requests.HTTPError(f"TMDB HTTP {resp.status_code} for {endpoint}", response=resp)
        return resp.json()

    def _cache_path(self, content_type: str, tmdb_id: int) -> Path:
        return self.cache_dir / content_type / f"{tmdb_id}.json"

    def _load_cache(self, content_type: str, tmdb_id: int) -> dict | None:
        path = self._cache_path(content_type, tmdb_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Corrupt TMDB cache file %s, treating as a cache miss: %s", path, exc)
            return None

    def _save_cache(self, content_type: str, tmdb_id: int, data: dict) -> None:
        path = self._cache_path(content_type, tmdb_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def _search(self, title: str, content_type: str) -> int | None:
        endpoint = "search/tv" if content_type == "tv" else "search/movie"
        try:
            data = self._get(endpoint, {"query": title})
        except Exception as exc:
            log.debug("TMDB search error for %r (%s): %s", title, content_type, exc)
            return None
        results = data.get("results", [])
        return results[0]["id"] if results else None

    def _search_candidates_or_error(
        self, title: str, content_type: str, hints: MatchHints | None = None,
    ) -> tuple[list[dict], bool]:
        """Like _search_candidates, but reports whether the request itself
        succeeded (True, even with zero results) or failed due to a
        network/API error (False) - the two are otherwise indistinguishable.
        """
        endpoint = "search/tv" if content_type == "tv" else "search/movie"
        params: dict = {"query": title}

        # Try year-hinted search first
        if hints and hints.release_year:
            year_param = "first_air_date_year" if content_type == "tv" else "primary_release_year"
            hinted_params = {**params, year_param: hints.release_year}
            try:
                data = self._get(endpoint, hinted_params)
                results = data.get("results", [])[:5]
                if results:
                    return results, True
            except Exception as exc:
                log.debug("TMDB hinted search error for %r: %s", title, exc)

        # Fall back to unhinted search
        try:
            data = self._get(endpoint, params)
            return data.get("results", [])[:5], True
        except Exception as exc:
            log.debug("TMDB search error for %r (%s): %s", title, content_type, exc)
            return [], False

    def _search_candidates(
        self, title: str, content_type: str, hints: MatchHints | None = None,
    ) -> list[dict]:
        """Return up to 5 TMDB search results. Uses year hint when available."""
        results, _ = self._search_candidates_or_error(title, content_type, hints)
        return results

    def get_disambiguation_candidates(
        self, title: str, content_type_hint: str, hints: MatchHints | None = None,
        *, include_alternate: bool = True,
    ) -> DisambiguationResult:
        """Return ranked title matches and search-failure flags by content type.

        Candidates are deduped by (content_type, tmdb_id) - the same identity
        key the user store uses - since TMDB ids are a separate namespace per
        content type and a movie/tv pair can collide on the same integer id.
        """
        alt_type = "movie" if content_type_hint == "tv" else "tv"

        hinted_raw, hinted_ok = self._search_candidates_or_error(title, content_type_hint, hints)
        alt_raw, alt_ok = [], True
        if include_alternate:
            alt_raw, alt_ok = self._search_candidates_or_error(title, alt_type, hints)

        merged: dict[tuple[str, int], DisambiguationCandidate] = {}
        for ct, raw_list in ((content_type_hint, hinted_raw), (alt_type, alt_raw)):
            for raw in raw_list:
                key = (ct, raw["id"])
                if key in merged:
                    continue
                date_str = raw.get("first_air_date") or raw.get("release_date") or ""
                year = int(date_str[:4]) if date_str and len(date_str) >= 4 else None
                merged[key] = DisambiguationCandidate(
                    tmdb_id=raw["id"],
                    content_type=ct,
                    title=raw.get("name") or raw.get("title") or "",
                    year=year,
                    poster_path=raw.get("poster_path"),
                    score=self._score_candidate(raw, title, ct, hints),
                    overview=raw.get("overview") or "",
                    original_title=raw.get("original_name") or raw.get("original_title") or "",
                    original_language=raw.get("original_language") or "",
                    vote_average=raw.get("vote_average") or 0.0,
                    vote_count=raw.get("vote_count") or 0,
                )

        ranked = sorted(merged.values(), key=lambda c: c.score, reverse=True)[:5]
        return DisambiguationResult(
            candidates=ranked,
            hinted_type_failed=not hinted_ok,
            alternate_type_failed=not alt_ok,
        )

    def _score_candidate(
        self, candidate: dict, title: str, content_type: str,
        hints: MatchHints | None = None, details: dict | None = None,
    ) -> float:
        """Score a TMDB search result. Higher is better."""
        score = 0.0

        # Title similarity (0-40 points)
        cand_title = candidate.get("name") or candidate.get("title") or ""
        sim = _title_similarity(title, cand_title)
        score += sim * 40.0

        # Year match (0-25 points)
        if hints and hints.release_year:
            date_str = (candidate.get("first_air_date") or
                        candidate.get("release_date") or "")
            if date_str and len(date_str) >= 4:
                cand_year = int(date_str[:4])
                year_diff = abs(cand_year - hints.release_year)
                if year_diff == 0:
                    score += 25.0
                elif year_diff == 1:
                    score += 15.0
                elif year_diff <= 3:
                    score += 5.0
                # >3 years off: no bonus

        # Original-language match (0-10 points). TMDB's /search endpoint has
        # no with_original_language filter (that's discover-only and
        # discover has no free-text query), so this is applied as a
        # candidate-ranking bonus instead of a search-time filter.
        if hints and hints.language and candidate.get("original_language") == hints.language:
            score += 10.0

        # Runtime match (0-15 points) - needs details
        if hints and hints.runtime_minutes and details:
            if content_type == "tv":
                runtimes = details.get("episode_run_time", [])
                cand_runtime = runtimes[0] if runtimes else None
            else:
                cand_runtime = details.get("runtime")
            if cand_runtime and cand_runtime > 0:
                runtime_ratio = min(cand_runtime, hints.runtime_minutes) / max(cand_runtime, hints.runtime_minutes)
                if runtime_ratio >= _RUNTIME_CLOSE_RATIO:
                    if hints.runtime_is_exact:
                        score += runtime_ratio * 15.0
                    else:
                        score += runtime_ratio * 8.0

        # Poster present (0-3 points, weak signal)
        if candidate.get("poster_path"):
            score += 3.0

        # Popularity/votes as tiebreakers (0-7 points)
        vote_count = candidate.get("vote_count", 0)
        if vote_count >= 100:
            score += 4.0
        elif vote_count >= 10:
            score += 2.0
        popularity = candidate.get("popularity", 0)
        if popularity >= 20:
            score += 3.0
        elif popularity >= 5:
            score += 1.0

        return score

    def _ranked_search(
        self, title: str, content_type: str, hints: MatchHints | None = None,
    ) -> int | None:
        """Search TMDB and return the best-matching ID using candidate ranking."""
        candidates = self._search_candidates(title, content_type, hints)
        if not candidates:
            return None

        # A title released well after the first watch cannot be what was watched.
        possible = [c for c in candidates if not _released_after_first_watch(c, hints)]
        if len(possible) < len(candidates):
            log.debug("Dropped %d TMDB candidate(s) for %r released after the first watch",
                      len(candidates) - len(possible), title)
        if not possible:
            # Only a too-late candidate that is plausibly the same title ends
            # the lookup; unrelated future results are an ordinary miss, so
            # cleaned variants and the other content type still get searched.
            if any(_is_plausible_title_match(title, c) for c in candidates):
                raise AllCandidatesReleasedAfterWatch(title)
            return None
        candidates = possible

        if len(candidates) == 1 and not hints:
            cand = candidates[0]
            if not _is_plausible_title_match(title, cand):
                cand_title = cand.get("name") or cand.get("title") or ""
                log.warning(
                    "Rejecting sole TMDB candidate for %r: %r (id=%d) does not "
                    "plausibly match", title, cand_title, cand["id"],
                )
                return None
            return cand["id"]

        # Score candidates, fetching details for top 3 to get runtime
        scored: list[tuple[float, int, str]] = []
        for i, cand in enumerate(candidates[:3]):
            details = None
            if hints and (hints.runtime_minutes or hints.release_year):
                cand_id = cand["id"]
                cached = self._load_cache(content_type, cand_id)
                if cached:
                    details = cached
                else:
                    try:
                        details = self._fetch_details(cand_id, content_type)
                        self._save_cache(content_type, cand_id, details)
                    except Exception:
                        pass
            s = self._score_candidate(cand, title, content_type, hints, details)
            cand_title = cand.get("name") or cand.get("title") or ""
            scored.append((s, cand["id"], cand_title))

        # Score remaining candidates without details
        for cand in candidates[3:]:
            s = self._score_candidate(cand, title, content_type, hints)
            cand_title = cand.get("name") or cand.get("title") or ""
            scored.append((s, cand["id"], cand_title))

        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_id, best_title = scored[0]

        # Post-search validator: the highest-scoring candidate can still be
        # unrelated to the source title (e.g. a generic query like "Don"
        # ranking a popular unrelated film first on votes/popularity alone).
        # If the winner doesn't plausibly match by title at all, prefer the
        # first lower-ranked candidate that does. If NONE of the candidates
        # plausibly match, there is no good answer here -- return None
        # rather than silently keeping the best-scoring wrong match.
        by_id = {cand["id"]: cand for cand in candidates}
        if not _is_plausible_title_match(title, by_id[best_id]):
            replacement = next(
                (
                    (alt_score, alt_id, alt_title)
                    for alt_score, alt_id, alt_title in scored[1:]
                    if _is_plausible_title_match(title, by_id[alt_id])
                ),
                None,
            )
            if replacement is None:
                log.warning(
                    "Rejecting TMDB match for %r: no candidate plausibly matches "
                    "(top candidate was %r, id=%d, score=%.1f)",
                    title, best_title, best_id, best_score,
                )
                return None
            alt_score, alt_id, alt_title = replacement
            log.warning(
                "Rejecting implausible top TMDB match for %r: %r (id=%d, "
                "score=%.1f) -> using %r (id=%d, score=%.1f) instead",
                title, best_title, best_id, best_score, alt_title, alt_id, alt_score,
            )
            best_id, best_title, best_score = alt_id, alt_title, alt_score

        # Log low-confidence selections
        if best_score < 30.0:
            log.warning("Low-confidence TMDB match: %r -> %r (id=%d, score=%.1f)",
                        title, best_title, best_id, best_score)
        elif len(scored) > 1:
            second_score = scored[1][0]
            if best_score - second_score < 5.0:
                log.debug("Close TMDB match: %r -> %r (%.1f) vs %r (%.1f)",
                          title, best_title, best_score,
                          scored[1][2], second_score)

        return best_id

    def _fetch_details(self, tmdb_id: int, content_type: str) -> dict:
        endpoint = f"tv/{tmdb_id}" if content_type == "tv" else f"movie/{tmdb_id}"
        # external_ids carries the IMDb ID for TV; movie details have it at the top level.
        return self._get(endpoint, {"append_to_response": "keywords,credits,external_ids"})

    def fetch_tv_series_details(self, tmdb_id: int) -> dict:
        """Fetch raw TV-series release data without using the metadata cache."""
        return self._get(f"tv/{tmdb_id}")

    def fetch_tv_external_ids(self, tmdb_id: int) -> dict:
        """Fetch a TV show's raw external IDs (IMDb, TVDB) without caching."""
        return self._get(f"tv/{tmdb_id}/external_ids")

    def fetch_tv_season_details(self, tmdb_id: int, season_number: int) -> dict:
        """Fetch raw episode release data without using the metadata cache."""
        return self._get(f"tv/{tmdb_id}/season/{season_number}")

    def get_related_titles(
        self,
        tmdb_id: int,
        content_type: str,
        size: int = 30,
    ) -> list["TmdbMetadata"]:
        """Fetch TMDB recommendations and similar titles for one seed title."""
        prefix = "tv" if content_type == "tv" else "movie"
        endpoints = (
            f"{prefix}/{tmdb_id}/recommendations",
            f"{prefix}/{tmdb_id}/similar",
        )

        related: dict[int, "TmdbMetadata"] = {}
        for endpoint in endpoints:
            page = 1
            while len(related) < size and page <= MAX_DISCOVER_PAGES:
                data = self._get(endpoint, {"page": page})
                results = data.get("results", [])
                if not results:
                    break
                total_pages = min(int(data.get("total_pages", page)), MAX_DISCOVER_PAGES)
                for item in results:
                    related_id = item["id"]
                    if related_id in related:
                        continue
                    cached = self._load_cache(content_type, related_id)
                    if cached:
                        related[related_id] = self._parse_metadata(cached, content_type)
                    else:
                        try:
                            details = self._fetch_details(related_id, content_type)
                            self._save_cache(content_type, related_id, details)
                            related[related_id] = self._parse_metadata(details, content_type)
                            time.sleep(0.05)
                        except Exception as exc:
                            log.warning("TMDB related fetch failed for ID %d: %s", related_id, exc)
                            continue
                    if len(related) >= size:
                        break
                if page >= total_pages:
                    break
                page += 1
        log.debug(
            "Related titles returned %d candidates for %s/%d",
            len(related),
            content_type,
            tmdb_id,
        )
        return list(related.values())

    def _parse_metadata(self, data: dict, content_type: str) -> TmdbMetadata:
        title = data.get("name") or data.get("title", "")
        genres = [g["name"] for g in data.get("genres", [])]

        if content_type == "tv":
            kws = data.get("keywords", {}).get("results", [])
        else:
            kws = data.get("keywords", {}).get("keywords", [])
        keywords = [k["name"] for k in kws[:10]]

        credits = data.get("credits", {})
        cast = [c["name"] for c in credits.get("cast", [])[:5]]

        creator_or_director = None
        if content_type == "tv":
            created_by = data.get("created_by", [])
            if created_by:
                creator_or_director = created_by[0]["name"]
        else:
            crew = credits.get("crew", [])
            directors = [c["name"] for c in crew if c.get("job") == "Director"]
            if directors:
                creator_or_director = directors[0]

        if content_type == "tv":
            runtimes = data.get("episode_run_time", [])
            runtime_minutes = runtimes[0] if runtimes else None
        else:
            runtime_minutes = data.get("runtime")

        date_str = data.get("first_air_date") if content_type == "tv" else data.get("release_date")
        release_year = int(date_str[:4]) if date_str and len(date_str) >= 4 else None

        return TmdbMetadata(
            tmdb_id=data["id"],
            content_type=content_type,
            title=title,
            genres=genres,
            keywords=keywords,
            cast=cast,
            creator_or_director=creator_or_director,
            original_language=data.get("original_language", ""),
            vote_average=data.get("vote_average", 0.0),
            vote_count=data.get("vote_count", 0),
            runtime_minutes=runtime_minutes,
            release_year=release_year,
            imdb_id=_imdb_id_from_details(data),
        )

    def _imdb_id_cache_path(self, content_type: str, tmdb_id: int) -> Path:
        return self.cache_dir / "external_ids" / content_type / f"{tmdb_id}.json"

    def get_imdb_id(self, tmdb_id: int, content_type: str) -> str | None:
        """IMDb ID for a TMDB title, fetching TMDB's external IDs at most once.

        Cached details answer for most movies. TV details fetched before
        external_ids was appended do not, so those cost one call, cached
        permanently. A title TMDB has no IMDb ID for is re-checked after
        IMDB_ID_RETRY_AGE, since new releases often gain one later.
        """
        imdb_id = _imdb_id_from_details(self._load_cache(content_type, tmdb_id) or {})
        if imdb_id:
            return imdb_id
        path = self._imdb_id_cache_path(content_type, tmdb_id)
        try:
            cached = json.loads(path.read_text())
            if cached.get("imdb_id") or time.time() - path.stat().st_mtime < IMDB_ID_RETRY_AGE_SECONDS:
                return cached.get("imdb_id") or None
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            log.warning("Corrupt IMDb ID cache file %s, refetching: %s", path, exc)
        prefix = "tv" if content_type == "tv" else "movie"
        data = self._get(f"{prefix}/{tmdb_id}/external_ids")
        imdb_id = data.get("imdb_id") or None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"imdb_id": imdb_id}))
        return imdb_id

    def _clean_title_variants(self, title: str) -> list[str]:
        """Generate cleaned title variants for TMDB search fallback.

        Uses guessit for smart title extraction, plus custom patterns
        for streaming platform naming conventions.
        """
        from guessit import guessit as guess

        variants = [title]
        seen = {title}

        def _add(v: str) -> None:
            v = v.strip()
            if v and len(v) > 2 and v not in seen:
                variants.append(v)
                seen.add(v)

        # 1. guessit extraction — best for structured titles with episode/season markers
        try:
            info = guess(title)
            gi_title = info.get('title', '')
            if gi_title and gi_title != title:
                _add(gi_title)
        except Exception:
            pass

        # 2. Strip parenthetical suffixes (platform noise: UHD, Subtitled, etc.)
        stripped = re.sub(r'\s*\([^)]*(?:Subtitl|UHD|Hindi|English|Narrat|4K|Dubbed|Version|Edition|UNRATED|REPACK|Theatrical)[^)]*\)\s*$', '', title, flags=re.IGNORECASE).strip()
        _add(stripped)

        # 3. Strip non-parenthetical edition/version suffixes
        stripped_edition = re.sub(r'\s+(?:Theatrical|Directors?\s*Cut|Unrated|Repack|Extended|Special)\s*(?:Edition|Version)?\s*$', '', stripped, flags=re.IGNORECASE).strip()
        _add(stripped_edition)

        # 4. Strip year suffix like (2004)
        stripped_year = re.sub(r'\s*\(\d{4}\)\s*$', '', title).strip()
        _add(stripped_year)

        # 5. After last hyphen (Prime: "EpisodeName-SeriesName")
        if '-' in title:
            after_hyphen = title.rsplit('-', 1)[1].strip()
            after_hyphen = re.sub(r'\s+S\d+\s*$', '', after_hyphen).strip()
            _add(after_hyphen)

        # 6. Before first colon (Netflix: "Show: Season: Episode")
        if ':' in title:
            before_colon = title.split(':')[0].strip()
            if not re.match(r'^Episode\s+\d+$', before_colon, re.IGNORECASE):
                _add(before_colon)

        return variants

    @staticmethod
    def _is_leading_number_title(title: str) -> bool:
        """True when guessit reads a title's leading number as an episode with
        no season ("21 Jump Street", "24: Live Another Day"). Those are
        ambiguous: part of the title, or really a numbered TV show."""
        from guessit import guessit as guess

        try:
            info = guess(title)
        except Exception:
            return False
        episode = info.get('episode')
        return (
            info.get('type') == 'episode'
            and 'season' not in info
            and isinstance(episode, int)
            and re.match(rf'\s*0*{episode}\b', title) is not None
        )

    def _type_with_exact_title(self, title: str, content_type: str, hints: MatchHints | None) -> str:
        """For an ambiguous leading-number title, search both types for the full
        title. If exactly one type has an exact (normalized) title match among
        candidates that could have been watched, return it; otherwise keep the
        given type. A failed search is unknown, not "no match", so it also
        keeps the given type."""
        alt_type = "tv" if content_type == "movie" else "movie"
        wanted = _normalize_for_match(title)
        exact = []
        for ct in (content_type, alt_type):
            cands, ok = self._search_candidates_or_error(title, ct, hints)
            if not ok:
                return content_type
            if any(
                _normalize_for_match(c.get("name") or c.get("title") or "") == wanted
                and not _released_after_first_watch(c, hints)
                for c in cands
            ):
                exact.append(ct)
        return exact[0] if len(exact) == 1 else content_type

    def classify_title(self, title: str) -> tuple[str, str]:
        """Use guessit to detect if a title is a TV episode and extract the series name.

        Returns (content_type, clean_title). If guessit detects an episode,
        returns ('tv', series_name). Otherwise returns the original classification.
        """
        from guessit import guessit as guess

        try:
            info = guess(title)
            if info.get('type') == 'episode':
                # "21 Jump Street" reads as episode 21 of "Jump Street". With no
                # season, an episode number that is just the title's leading
                # number is part of the title, not an episode.
                if self._is_leading_number_title(title):
                    return '', title
                gi_title = info.get('title', '')
                if gi_title and len(gi_title) > 2:
                    return 'tv', gi_title
        except Exception:
            pass
        return '', title

    def resolve_title_confident(
        self, title: str, content_type: str,
    ) -> tuple[int | None, str]:
        """Try to resolve a title to a TMDB ID with high confidence.

        High-confidence requires: title similarity >= 0.9 for the top candidate,
        and a margin >= 5 points over the second candidate when multiple results exist.

        Returns (tmdb_id, resolved_content_type) on a strong match,
        or (None, content_type) when the match is weak, ambiguous, or absent.
        Does not call any LLM or trigger enrichment.
        """
        _TITLE_SIM_THRESHOLD = 0.9
        _MARGIN_THRESHOLD = 5.0

        candidates = self._search_candidates(title, content_type)
        if not candidates:
            return None, content_type

        scored: list[tuple[float, float, int, str]] = []
        for cand in candidates:
            cand_title = cand.get("name") or cand.get("title") or ""
            sim = _title_similarity(title, cand_title)
            total = self._score_candidate(cand, title, content_type)
            scored.append((sim, total, cand["id"], cand_title))

        scored.sort(key=lambda x: x[1], reverse=True)
        best_sim, best_total, best_id, best_cand_title = scored[0]

        if best_sim < _TITLE_SIM_THRESHOLD:
            log.debug(
                "resolve_title_confident: low similarity for %r -> %r (sim=%.2f)",
                title, best_cand_title, best_sim,
            )
            return None, content_type

        if len(scored) > 1:
            margin = best_total - scored[1][1]
            if margin < _MARGIN_THRESHOLD:
                log.debug(
                    "resolve_title_confident: ambiguous match for %r -> %r vs %r (margin=%.1f)",
                    title, best_cand_title, scored[1][3], margin,
                )
                return None, content_type

        log.debug(
            "resolve_title_confident: strong match for %r -> %r (id=%d, sim=%.2f)",
            title, best_cand_title, best_id, best_sim,
        )
        return best_id, content_type

    def get_cached_by_id(self, tmdb_id: int, content_type: str) -> TmdbMetadata | None:
        """Return metadata from local cache by TMDB ID, without making any API calls.

        Returns None if the title is not in the cache.
        """
        cached = self._load_cache(content_type, tmdb_id)
        if cached:
            return self._parse_metadata(cached, content_type)
        return None

    def get_metadata(
        self, title: str, content_type: str, hints: MatchHints | None = None,
    ) -> TmdbMetadata | None:
        """Fetch and cache metadata for a single title. Returns None if not found.

        Uses guessit to detect misclassified episodes and tries cleaned
        title variants if the original search fails. When hints are provided,
        ranks candidates by title similarity, year, and runtime instead of
        blindly taking the first result.
        """
        # Let guessit override content_type if it detects an episode
        detected_type, detected_title = self.classify_title(title)
        if detected_type and detected_type != content_type:
            log.debug("guessit reclassified %r: %s -> %s (title: %r)",
                       title, content_type, detected_type, detected_title)
            content_type = detected_type
        elif not detected_type and self._is_leading_number_title(title):
            content_type = self._type_with_exact_title(title, content_type, hints)

        alt_type = "tv" if content_type == "movie" else "movie"
        for variant in self._clean_title_variants(title):
            # Try the requested content type first, with ranked search
            try:
                tmdb_id = self._ranked_search(variant, content_type, hints)
            except AllCandidatesReleasedAfterWatch:
                # Every same-type result post-dates the watch. Trying another
                # type or variant would pick an unrelated older same-name title.
                log.warning("No TMDB match for %r (%s): every candidate was released "
                            "after the first watch", title, content_type)
                return None
            if tmdb_id is not None:
                if variant != title:
                    log.debug("TMDB search hit via variant: %r -> %r -> ID %d", title, variant, tmdb_id)
                else:
                    log.debug("TMDB search hit: %r -> ID %d", title, tmdb_id)
                break
            # Try the alternate content type (misclassified episodes, etc.)
            try:
                tmdb_id = self._ranked_search(variant, alt_type, hints)
            except AllCandidatesReleasedAfterWatch:
                tmdb_id = None
            if tmdb_id is not None:
                content_type = alt_type
                log.debug("TMDB search hit via alt type: %r -> %r (%s) -> ID %d", title, variant, alt_type, tmdb_id)
                break
        else:
            log.debug("TMDB search miss (all variants): %r (%s)", title, content_type)
            return None
        cached = self._load_cache(content_type, tmdb_id)
        if cached:
            return self._parse_metadata(cached, content_type)
        data = self._fetch_details(tmdb_id, content_type)
        self._save_cache(content_type, tmdb_id, data)
        return self._parse_metadata(data, content_type)

    def search_by_filters(
        self,
        content_type: str,
        genres: list[str] | None = None,
        origin_countries: list[str] | None = None,
        languages: list[str] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        size: int = 50,
    ) -> list[TmdbMetadata]:
        """Fetch candidates from TMDB discover endpoint using explicit filters."""
        log.debug("Discover: type=%s genres=%s countries=%s languages=%s years=%s-%s size=%d",
                   content_type, genres, origin_countries, languages, year_from, year_to, size)
        prefix = "tv" if content_type == "tv" else "movie"
        genre_map = TV_GENRE_IDS if content_type == "tv" else MOVIE_GENRE_IDS
        date_field = "first_air_date" if content_type == "tv" else "primary_release_date"

        params: dict = {"sort_by": "vote_count.desc", "vote_count.gte": 100}

        if genres:
            ids = [str(genre_map[g.lower()]) for g in genres if g.lower() in genre_map]
            unmapped = [g for g in genres if g.lower() not in genre_map]
            if unmapped:
                log.debug("Unmapped genres (not in TMDB genre map): %s", unmapped)
            if ids:
                # Any of the genres, not all: "mystery, crime, adventure" as an AND
                # leaves only a handful of films, too few to fill a request.
                params["with_genres"] = "|".join(ids)
                log.debug("Genre filter: %s -> TMDB IDs %s", genres, ids)

        if origin_countries:
            params["with_origin_country"] = "|".join(origin_countries)

        if languages:
            params["with_original_language"] = "|".join(languages)

        if year_from:
            params[f"{date_field}.gte"] = f"{year_from}-01-01"

        if year_to:
            params[f"{date_field}.lte"] = f"{year_to}-12-31"

        candidates: dict[int, TmdbMetadata] = {}
        page = 1
        while len(candidates) < size and page <= MAX_DISCOVER_PAGES:
            params["page"] = page
            data = self._get(f"discover/{prefix}", params=params)
            results = data.get("results", [])
            if not results:
                break
            for item in results:
                tmdb_id = item["id"]
                if tmdb_id in candidates:
                    continue
                cached = self._load_cache(content_type, tmdb_id)
                if cached:
                    candidates[tmdb_id] = self._parse_metadata(cached, content_type)
                else:
                    try:
                        details = self._fetch_details(tmdb_id, content_type)
                        self._save_cache(content_type, tmdb_id, details)
                        candidates[tmdb_id] = self._parse_metadata(details, content_type)
                        time.sleep(0.05)
                    except Exception as exc:
                        log.warning("TMDB fetch failed for ID %d: %s", tmdb_id, exc)
                        continue
                if len(candidates) >= size:
                    break
            page += 1

        log.debug("Discover returned %d candidates after %d pages", len(candidates), page - 1)
        return list(candidates.values())

    def search_keyword_exact(self, query: str) -> tuple[int, str] | None:
        """Return (keyword_id, name) for a case-insensitive exact TMDB keyword name.

        Partial matches are deliberately rejected so the Find page never silently
        broadens a keyword the user typed.
        """
        wanted = (query or "").strip().lower()
        if not wanted:
            return None
        data = self._get("search/keyword", params={"query": wanted, "page": 1})
        for item in data.get("results", []):
            name = item.get("name") or ""
            if name.lower() == wanted:
                return int(item["id"]), name
        return None

    def discover_catalog_page(
        self,
        content_type: str,
        release_start: date,
        release_end: date,
        genre: str | None = None,
        keyword_id: int | None = None,
        min_rating: float | None = None,
        page: int = 1,
        region: str = "US",
        sort_by: str = "vote_average.desc",
    ) -> CatalogPage:
        """One TMDB Discover page in TMDB order with a 100-vote floor, rating-sorted by default.

        Unlike search_by_filters(), this performs no detail hydration and writes
        nothing to the metadata cache. TV dates use first_air_date; TMDB has no
        regional first-premiere filter, so region is only sent for movies.
        """
        is_tv = content_type == "tv"
        prefix = "tv" if is_tv else "movie"
        genre_map = TV_GENRE_IDS if is_tv else MOVIE_GENRE_IDS
        date_field = "first_air_date" if is_tv else "primary_release_date"

        params: dict = {
            "sort_by": sort_by,
            "vote_count.gte": 100,
            f"{date_field}.gte": release_start.isoformat(),
            f"{date_field}.lte": release_end.isoformat(),
            "page": page,
        }
        if not is_tv:
            params["region"] = region
        if genre and genre.lower() in genre_map:
            params["with_genres"] = str(genre_map[genre.lower()])
        if keyword_id is not None:
            params["with_keywords"] = str(keyword_id)
        if min_rating is not None:
            params["vote_average.gte"] = min_rating

        data = self._get(f"discover/{prefix}", params=params)
        rows = tuple(self._parse_catalog_row(item, content_type) for item in data.get("results", []))
        return CatalogPage(
            rows=rows,
            page=int(data.get("page") or page),
            total_pages=int(data.get("total_pages") or 1),
        )

    def discover_language_page(
        self,
        content_type: str,
        language: str,
        release_start: date,
        release_end: date,
        page: int = 1,
    ) -> tuple[list[dict], int]:
        """One raw Discover page of titles originally in `language`, most popular first.

        No vote floor: for non-English titles TMDB's own votes are too thin to
        filter on, so callers filter on IMDb votes instead. Returns the raw
        result rows (which carry release dates, popularity, and genre_ids that
        CatalogTitle drops) and TMDB's total page count.
        """
        is_tv = content_type == "tv"
        date_field = "first_air_date" if is_tv else "primary_release_date"
        data = self._get(f"discover/{'tv' if is_tv else 'movie'}", params={
            "with_original_language": language,
            "sort_by": "popularity.desc",
            f"{date_field}.gte": release_start.isoformat(),
            f"{date_field}.lte": release_end.isoformat(),
            "page": page,
        })
        return list(data.get("results", [])), int(data.get("total_pages") or 0)

    @staticmethod
    def _parse_catalog_row(item: dict, content_type: str) -> CatalogTitle:
        is_tv = content_type == "tv"
        raw_date = item.get("first_air_date" if is_tv else "release_date") or ""
        year: int | None = None
        if len(raw_date) >= 4 and raw_date[:4].isdigit():
            year = int(raw_date[:4])
        return CatalogTitle(
            tmdb_id=int(item["id"]),
            content_type=content_type,
            title=item.get("name" if is_tv else "title") or item.get("original_name") or item.get("original_title") or "",
            year=year,
            poster_path=item.get("poster_path") or None,
            overview=item.get("overview") or "",
            vote_average=float(item.get("vote_average") or 0.0),
            vote_count=int(item.get("vote_count") or 0),
        )

    def get_candidates(self, content_type: str, size: int = 500) -> list[TmdbMetadata]:
        """
        Fetch top-rated and popular titles as the recommendation candidate pool.
        Fetches full details for each, using cache where available.
        """
        prefix = "tv" if content_type == "tv" else "movie"
        candidates: dict[int, TmdbMetadata] = {}
        pages_per_list = max(1, size // 40)  # 20 results/page x 2 lists

        for list_type in ("top_rated", "popular"):
            for page in range(1, pages_per_list + 1):
                data = self._get(f"{prefix}/{list_type}", {"page": page})
                for item in data.get("results", []):
                    tmdb_id = item["id"]
                    if tmdb_id in candidates:
                        continue
                    cached = self._load_cache(content_type, tmdb_id)
                    if cached:
                        candidates[tmdb_id] = self._parse_metadata(cached, content_type)
                    else:
                        try:
                            details = self._fetch_details(tmdb_id, content_type)
                            self._save_cache(content_type, tmdb_id, details)
                            candidates[tmdb_id] = self._parse_metadata(details, content_type)
                            time.sleep(0.05)  # respect TMDB rate limits
                        except Exception as exc:
                            log.warning("TMDB fetch failed for ID %d: %s", tmdb_id, exc)
                            continue
                    if len(candidates) >= size:
                        return list(candidates.values())

        return list(candidates.values())

    def get_watch_providers(
        self,
        tmdb_id: int,
        content_type: str,
        region: str,
        providers_cache_dir: str,
    ) -> list[str]:
        """Return flatrate (subscription) streaming provider names for a title in the given region.

        Results are cached in providers_cache_dir to avoid repeated API calls.
        Returns an empty list if no provider data is available.
        """
        if not content_type or not providers_cache_dir:
            return []
        cache_path = Path(providers_cache_dir) / content_type / region / f"{tmdb_id}.json"
        if cache_path.exists():
            cached = json.loads(cache_path.read_text())
            return cached.get("providers", [])

        endpoint = f"tv/{tmdb_id}/watch/providers" if content_type == "tv" else f"movie/{tmdb_id}/watch/providers"
        try:
            data = self._get(endpoint)
        except Exception as exc:
            log.debug("Watch providers fetch failed for %s/%d: %s", content_type, tmdb_id, exc)
            return []

        region_data = data.get("results", {}).get(region, {})
        flatrate = region_data.get("flatrate", [])
        providers = [p["provider_name"] for p in flatrate]

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"providers": providers}))
        return providers

    @staticmethod
    def _read_fresh_cache(path: Path, ttl_seconds: int) -> dict | None:
        """Return the cached JSON if the file is younger than ttl_seconds."""
        try:
            if time.time() - path.stat().st_mtime > ttl_seconds:
                return None
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Corrupt cache file %s, treating as a cache miss: %s", path, exc)
            return None

    def get_now_playing_ids(self, region: str, cache_dir: str) -> set[int] | None:
        """Return every movie id on TMDB's now-playing list for the region (6h cache).

        Returns None when the list could not be read completely: a title missing
        from a partial list must not be labelled as out of theaters. Rate limits
        propagate.
        """
        cache_path = Path(cache_dir) / "now_playing" / f"{region}.json"
        cached = self._read_fresh_cache(cache_path, NOW_PLAYING_TTL_SECONDS)
        if cached is not None:
            return {int(i) for i in cached.get("ids", [])}

        ids: set[int] = set()
        page = 1
        total_pages = 1
        while page <= total_pages:
            try:
                data = self._get("movie/now_playing", params={"region": region, "page": page})
            except TmdbRateLimitError:
                raise
            except Exception as exc:
                log.debug("Now-playing fetch failed for %s page %d: %s", region, page, type(exc).__name__)
                return None
            ids.update(int(item["id"]) for item in data.get("results", []) if item.get("id") is not None)
            total_pages = int(data.get("total_pages") or 1)
            page += 1

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"ids": sorted(ids)}))
        return ids

    def clear_cache(self) -> None:
        """Delete all cached TMDB responses."""
        if self.cache_dir.exists():
            shutil.rmtree(self.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
