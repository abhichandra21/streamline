import collections
import json
import logging
import math
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

import config

from . import imdb_ratings, user_store
from .enricher import enrich, enrich_batch, enrichment_key
from .ingestion.base import WatchEvent
from .llm import LLMClient
from .models import Recommendation
from .tmdb_client import TmdbClient, TmdbMetadata
from .structured_profile import select_profile_slice, structured_profile_text
from .user_state import UserStateIndex
from .watch_index import WatchIndex

log = logging.getLogger("recommender.query")


# Maps casual platform names users say to TMDB provider names.
PLATFORM_ALIASES: dict[str, str] = {
    "prime": "Amazon Prime Video",
    "amazon": "Amazon Prime Video",
    "amazon prime": "Amazon Prime Video",
    "netflix": "Netflix",
    "apple tv": "Apple TV Plus",
    "apple tv+": "Apple TV Plus",
    "apple": "Apple TV Plus",
    "hbo": "HBO Max",
    "hbo max": "HBO Max",
    "max": "HBO Max",
    "disney": "Disney Plus",
    "disney+": "Disney Plus",
    "disney plus": "Disney Plus",
    "paramount": "Paramount Plus",
    "paramount+": "Paramount Plus",
    "peacock": "Peacock",
    "hulu": "Hulu",
    # UK broadcast networks -> their streaming counterparts
    "bbc": "BBC iPlayer",
    "bbc one": "BBC iPlayer",
    "bbc two": "BBC iPlayer",
    "bbc iplayer": "BBC iPlayer",
    "iplayer": "BBC iPlayer",
    "itv": "ITVX",
    "itv1": "ITVX",
    "itvx": "ITVX",
    "channel 4": "Channel 4",
    "channel 5": "My5",
    "all 4": "Channel 4",
    # UK streaming
    "britbox": "BritBox",
    "now tv": "Now TV",
    "now": "Now TV",
}

# Brand grouping for granular TMDB streaming-provider names (consolidates
# ad-supported tiers, channel resells, and aliases). Used both to match a
# requested platform and to display providers on cards. Mirrors the
# client-side canonicalProvider() on the Searches page.
_PROVIDER_SUFFIXES = (" with ads", " amazon channel", " apple tv channel",
                      " roku premium channel")
_PROVIDER_BRANDS = (
    ("netflix", "Netflix"),
    ("amazon prime", "Amazon Prime Video"),
    ("prime video", "Amazon Prime Video"),
    ("disney", "Disney+"),
    ("paramount", "Paramount+"),
    ("britbox", "BritBox"),
    ("acorn", "Acorn TV"),
    ("apple tv", "Apple TV+"),
    ("hulu", "Hulu"),
    ("peacock", "Peacock"),
    ("hbo", "HBO Max"),
)


def _canonical_provider(raw: str) -> str:
    low = (raw or "").strip().lower()
    for suffix in _PROVIDER_SUFFIXES:
        if low.endswith(suffix):
            low = low[: -len(suffix)].strip()
    # TMDB called HBO Max plain "Max" for a while, and saved provider files
    # never expire. Matched exactly, since "max" is inside "Cinemax".
    if low == "max":
        return "HBO Max"
    for keyword, label in _PROVIDER_BRANDS:
        if keyword in low:
            return label
    return low.title()


def _on_platforms(provider_names: list[str] | None, requested_brands: list[str]) -> bool:
    """True if any of a title's TMDB provider names is one of the requested brands."""
    return any(_canonical_provider(n) in requested_brands for n in (provider_names or []))


def _requested_platform_brands(platforms: list[str] | None) -> list[str]:
    """Map requested platform names (from the query or config) to brand labels."""
    return [_canonical_provider(PLATFORM_ALIASES.get(p.lower(), p))
            for p in (platforms or config.STREAMING_PLATFORMS)]


MIN_QUERY_MATCH_SCORE = 0.6


@dataclass
class QueryIntent:
    genres: list[str]
    origin_countries: list[str]
    languages: list[str]
    mood_descriptors: list[str]
    similar_to: list[str]
    max_runtime_minutes: int | None
    year_from: int | None
    year_to: int | None
    unwatched_only: bool
    special_intent: str | None  # "title_verdict", "watchlist", "family", or None
    content_type: str           # "tv", "movie", or "both"
    top_n: int                  # default 3; 1 for "the single best", higher for "many options"
    platforms: list[str]        # e.g. ["Netflix"] from "spy thriller on Netflix"


@dataclass(init=False)
class RecommendContext:
    taste_profile: str
    watch_index: "WatchIndex"
    tmdb_client: TmdbClient
    llm: LLMClient
    cache_dir: str
    providers_cache_dir: str
    watch_region: str
    streaming_platforms: list[str]
    user_state: "UserStateIndex | None"
    structured_profile: dict | None
    _events_loader: Callable[[], list[WatchEvent]] | None
    _events_resolved: list[WatchEvent] | None

    def __init__(self, taste_profile, watch_index, tmdb_client, llm, cache_dir,
                 events: list[WatchEvent] | None = None,
                 _events_loader: Callable[[], list[WatchEvent]] | None = None,
                 providers_cache_dir="", watch_region="US",
                 streaming_platforms: list[str] | None = None,
                 user_state: "UserStateIndex | None" = None,
                 structured_profile: dict | None = None):
        self.taste_profile = taste_profile
        self.watch_index = watch_index
        self.tmdb_client = tmdb_client
        self.llm = llm
        self.cache_dir = cache_dir
        self.providers_cache_dir = providers_cache_dir
        self.watch_region = watch_region
        self.streaming_platforms = streaming_platforms or []
        self._events_loader = _events_loader
        self._events_resolved = events  # None = lazy, list = eager
        self.user_state = user_state
        self.structured_profile = structured_profile

    @property
    def events(self) -> list[WatchEvent]:
        if self._events_resolved is None:
            self._events_resolved = self._events_loader() if self._events_loader else []
        return self._events_resolved


def _profile_for_prompt(ctx: RecommendContext, intent: "QueryIntent") -> str:
    profile_slice = select_profile_slice(intent, ctx.structured_profile)
    return profile_slice or ctx.taste_profile


def whole_profile(ctx: RecommendContext) -> str:
    """The profile the home page shows, for prompts that need all of it; prose if none."""
    return structured_profile_text(ctx.structured_profile) or ctx.taste_profile or ""


@dataclass
class ConversationContext:
    """Tracks state across interactive REPL turns for refinement queries."""
    last_query: str
    last_intent: "QueryIntent"
    last_results: list[Recommendation]
    excluded_titles: set[str] = field(default_factory=set)  # grows across conversation


def _parse_json_response(text: str) -> dict | list:
    """Pull the first JSON value out of an LLM response.

    Models sometimes wrap the payload in a code fence, lead with a sentence, or
    append a prose "Note:" paragraph after the closing fence. Anchoring the
    fence strip to the end of the string left that trailing note in place and
    json.loads raised "Extra data", which callers turned into empty results.
    """
    text = text.strip()
    fenced = re.search(r'```(?:json)?\s*\n(.*?)\n?```', text, re.DOTALL)
    if fenced:
        return _decode_first_value(fenced.group(1).strip())
    return _decode_first_value(text)


def _decode_first_value(text: str) -> dict | list:
    """Decode the first JSON object or array in text, ignoring prose around it.

    A preamble can contain the same punctuation the payload opens with
    ("Here are the rankings [best first]:"), so committing to the earliest
    delimiter is not enough. Try each one in order and keep the first that
    decodes. raw_decode stops at the end of a complete value, so trailing
    commentary is ignored rather than fatal.
    """
    decoder = json.JSONDecoder()
    for start in range(len(text)):
        if text[start] not in '{[':
            continue
        try:
            value, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(value, (dict, list)):
            return value
    raise json.JSONDecodeError("No JSON object or array found", text, 0)


def _optional_positive_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _safe_query_intent(data: dict) -> QueryIntent:
    """Construct QueryIntent with validation and defaults for missing/extra fields."""
    known_fields = {f.name for f in QueryIntent.__dataclass_fields__.values()}
    filtered = {k: v for k, v in data.items() if k in known_fields}
    defaults = {
        "genres": [], "origin_countries": [], "languages": [],
        "mood_descriptors": [], "similar_to": [],
        "max_runtime_minutes": None, "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None,
        "content_type": "both", "top_n": config.DEFAULT_TOP_N,
        "platforms": [],
    }
    for key, default in defaults.items():
        if key not in filtered:
            filtered[key] = default
    if isinstance(filtered.get("top_n"), str):
        filtered["top_n"] = int(filtered["top_n"])
    filtered["max_runtime_minutes"] = _optional_positive_int(filtered.get("max_runtime_minutes"))
    if filtered.get("content_type") not in ("tv", "movie", "both"):
        filtered["content_type"] = "both"
    return QueryIntent(**filtered)


def parse_intent(
    query: str,
    client: LLMClient,
    conv_ctx: "ConversationContext | None" = None,
) -> QueryIntent:
    """Parse a natural language query into structured intent."""
    log.debug("Parsing intent for: %r", query)

    context_section = ""
    if conv_ctx:
        prev_titles = ", ".join(f'"{r.title}"' for r in conv_ctx.last_results[:3])
        context_section = (
            f'\nPrevious query: "{conv_ctx.last_query}"\n'
            f'Previous results: {prev_titles}\n'
            'The new query may be a refinement (e.g. "but something British", '
            '"more like #2", "something lighter"). Interpret it relative to the previous query.\n'
        )

    prompt = (
        'Parse this streaming recommendation query into structured intent. '
        'Return ONLY valid JSON with these fields:\n'
        '- genres: list of genre strings e.g. ["crime", "drama"]\n'
        '- origin_countries: list of ISO-3166 alpha-2 codes e.g. ["GB", "IN"]\n'
        '- languages: list of ISO-639-1 codes e.g. ["hi", "en"]\n'
        '- mood_descriptors: list of mood/tone words e.g. ["slow-burn", "feel-good"]\n'
        '- similar_to: list of title names for similarity search\n'
        '- max_runtime_minutes: integer or null\n'
        '- year_from: integer or null'
        + (f'. By default only titles from {config.MIN_YEAR} on are searched. Set year_from '
           'when the query clearly asks for older work: a decade ("70s thrillers"), "classic" '
           'or "old", an era, or a director or star known mainly for older work. Do not set it '
           'just because a similar_to title is old.'
           if config.MIN_YEAR > 0 else '')
        + '\n'
        '- year_to: integer or null\n'
        '- unwatched_only: boolean (default true)\n'
        '- special_intent: one of "title_verdict", "watchlist", "family" or null. '
        'Use "title_verdict" when the query asks for a verdict on one named title, however it '
        'is worded: would I like X, should I watch X, is X for me, is X worth it, what do you '
        'think of X, should I finish X, should I go back to X. Put that title alone in '
        'similar_to.\n'
        '- content_type: "tv", "movie", or "both"\n'
        f'- top_n: integer — default is {config.DEFAULT_TOP_N}; use 1 only if user asks for '
        '"the single best" or "one recommendation"; use 5-10 for "a lot" or "many options"\n'
        '- platforms: list of streaming platform names the user wants e.g. ["Netflix"] '
        'from "on Netflix" or "available on Prime" — use exact names like '
        '"Netflix", "Amazon Prime Video", "Apple TV Plus", "HBO Max", "Disney Plus", '
        '"Paramount Plus", "Peacock", "Hulu"; empty list if no platform specified\n'
        f'{context_section}\n'
        f'Query: "{query}"'
    )
    response_text = client.generate(prompt, role="reason", max_tokens=config.TOKENS_INTENT,
                                     timeout=config.TIMEOUT_REASON)
    log.debug("Raw intent response: %s", response_text[:500])
    try:
        data = _parse_json_response(response_text)
        intent = _safe_query_intent(data)
        log.debug("Parsed intent: genres=%s countries=%s languages=%s content_type=%s "
                   "mood=%s similar_to=%s special=%s top_n=%d",
                   intent.genres, intent.origin_countries, intent.languages,
                   intent.content_type, intent.mood_descriptors, intent.similar_to,
                   intent.special_intent, intent.top_n)
        return intent
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        log.warning("Failed to parse intent: %s", exc)
        return QueryIntent(
            genres=[], origin_countries=[], languages=[],
            mood_descriptors=[], similar_to=[],
            max_runtime_minutes=None, year_from=None, year_to=None,
            unwatched_only=True, special_intent=None,
            content_type="both", top_n=config.DEFAULT_TOP_N,
            platforms=[],
        )


def build_feedback_block(max_more: int = 30, max_less: int = 10) -> str:
    """The owner's current More/Less ratings as a prompt block, read fresh each call.

    Returns "" when there is nothing to say or the ratings cannot be read.
    """
    try:
        ratings = user_store.load_ratings(config.EVENT_DB_PATH)
        # Newest edit first, so a just-changed rating always makes the cap.
        ratings.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    except Exception as exc:
        log.warning("Could not read ratings for the prompt: %s", exc)
        return ""

    def names(kind: str, limit: int) -> str:
        # The cap keeps the most recently changed.
        picked = [r for r in ratings if r["rating"] == kind][:limit]
        return ", ".join(
            f'{r["title"]} ({"TV" if r["content_type"] == "tv" else "film"})' for r in picked
        )

    more = names(user_store.RATING_MORE, max_more)
    less = names(user_store.RATING_LESS, max_less)
    if not more and not less:
        return ""
    lines = ["OWNER'S EXPLICIT FEEDBACK (current, overrides the taste profile where they conflict):"]
    if more:
        lines.append(f"More like this: {more}")
    if less:
        lines.append(f"Less like this: {less}")
    lines.append("Treat a Less title as a dislike of that title's specific qualities, "
                 "not of its whole genre.")
    return "\n".join(lines)


def rank_candidates(
    query: str,
    taste_profile: str,
    candidates: list[TmdbMetadata],
    enrichments: dict[str, str],
    client: LLMClient,
    top_n: int = 1,
    context_note: str | None = None,
    feedback_block: str = "",
    relax_platform: bool = False,
) -> list[Recommendation]:
    """Rank candidates against taste profile."""
    log.debug("Ranking %d candidates for query: %r (top_n=%d)", len(candidates), query, top_n)
    # Picks come back by candidate number, since two candidates can share a
    # title. A bare title is accepted only when it names a single candidate.
    title_counts = collections.Counter(c.title for c in candidates)
    meta_by_title = {c.title: c for c in candidates if title_counts[c.title] == 1}

    cands_str = '\n'.join(
        f"{i+1}. {c.title}, {c.release_year or 'year unknown'}, "
        f"{'TV series' if c.content_type == 'tv' else 'film'}, "
        f"{_rating_label(c)}: {enrichments.get(enrichment_key(c), ' '.join(c.genres))}"
        for i, c in enumerate(candidates)
    )
    log.debug("Candidate list sent to ranker:\n%s", cands_str)

    # On the fallback pass the query still names the service; say that
    # availability does not count against fit, or the model drops the
    # off-platform titles the fallback needs.
    platform_rule = (
        '- Streaming availability does not count against fit in this pass: the '
        'requested services came up empty. Do not reject or omit a title because '
        'it is on another service; check every other part of the query as usual.\n'
        if relax_platform else '')

    prompt = (
        'Pick the best picks for this user. The query decides what belongs; '
        'the taste profile only orders titles that fit equally well.\n\n'
        f'QUERY: "{query}"\n\n'
        + (f'TONIGHT\'S CONTEXT (use to nudge ordering, not as a hard filter):\n{context_note}\n\n'
           if context_note else '')
        + f'TASTE PROFILE:\n{taste_profile}\n\n'
        + (f'{feedback_block}\n\n' if feedback_block else '')
        + f'CANDIDATES (title, year, type, rating, votes, description):\n{cands_str}\n\n'
        'Rules:\n'
        '- Match the type asked for. "Movies" means feature films, not TV movies, specials, or episodes.\n'
        '- This person prefers popular, well-made, well-known titles they would actually sit down '
        'for tonight over niche or obscure ones, unless the query or notes ask for lesser-known picks.\n'
        '- Score 0-1 on query fit, nudged by taste fit.\n'
        f'- Return the {top_n} best. If fewer truly fit, return fewer. '
        'Never include weak matches just to fill the count.\n'
        '- One pick that misses the request costs more trust than a shorter list. '
        'Check every part of the query (genre, mood, pace, who it is for, type, era). '
        'If you would have to qualify the explanation, as in "only partly a spy show", '
        '"more propulsive than slow-burn" or "better for older kids", it does not fit.\n'
        + platform_rule +
        '- Name a title as one this user likes or has watched only when the taste profile '
        'or the feedback above states it as liked; a title under "Less like this" is one '
        'they disliked, not evidence they like it. Otherwise describe the taste without '
        'naming titles.\n\n'
        'Return ONLY valid JSON: a list of objects with fields:\n'
        '- id: integer (the candidate\'s number from the list above)\n'
        '- title: string (exact title from candidates)\n'
        '- fits_request: boolean (true only if it fits every part of the query)\n'
        '- explanation: string (1-2 sentences why this fits the query and this user)\n'
        '- score: float 0-1\n'
    )
    # Scale output tokens based on result count
    rank_tokens = max(config.TOKENS_RANKING, top_n * 200 + 200)
    response_text = client.generate(prompt, role="reason", max_tokens=rank_tokens,
                                     timeout=config.TIMEOUT_REASON)

    log.debug("Raw ranking response: %s", response_text)
    try:
        ranked = _parse_json_response(response_text)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        log.warning("Failed to parse ranking response: %s", exc)
        return []
    results = []
    picked: set[int] = set()
    for item in ranked:
        title = item.get('title', '')
        number = item.get('id')
        numbered = (isinstance(number, int) and not isinstance(number, bool)
                    and 1 <= number <= len(candidates))
        # A number whose candidate has another title is a slip; a unique title wins.
        if numbered and (candidates[number - 1].title == title or title not in meta_by_title):
            index = number - 1
        elif title in meta_by_title:
            index = candidates.index(meta_by_title[title])
        else:
            log.debug("Ranked title not in candidates, skipping: %r", title)
            continue
        if index in picked:
            continue
        meta = candidates[index]
        title = meta.title
        if item.get('fits_request') is False:
            log.debug("Ranker says title misses part of the request, skipping: %r", title)
            continue
        score = float(item.get('score', 0))
        if score < MIN_QUERY_MATCH_SCORE:
            log.debug("Ranked title below query threshold, skipping: %r (score=%.2f)", title, score)
            continue
        picked.add(index)
        results.append(Recommendation(
            title=title,
            content_type=meta.content_type,
            score=score,
            vote_average=meta.rating,
            genres=meta.genres,
            explanation=item.get('explanation', ''),
            rating_source=meta.rating_source,
            tmdb_id=meta.tmdb_id,
        ))
    log.debug("Ranking returned %d results", len(results))
    return results[:top_n]


# Sources whose exports record how long each play lasted. Manual lists, Seen it,
# Max and Disney+ get a made-up duration per title, so their time means nothing.
REAL_DURATION_PLATFORMS = frozenset({"netflix", "prime", "apple_tv", "plex"})

_MARKDOWN = re.compile(r"(\*+|__|`|^#+\s*)", re.MULTILINE)


def _norm_title(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)", "", title.lower()).strip()


def _verdict_lookup(target: str, content_type: str, ctx: RecommendContext) -> TmdbMetadata | None:
    """The TMDB title a one-title question is about; an exact title match wins."""
    types = ["tv", "movie"] if content_type == "both" else [content_type]
    found = [m for m in (ctx.tmdb_client.get_metadata(target, ct) for ct in types) if m]
    if not found:
        return None
    exact = [m for m in found if _norm_title(m.title) == _norm_title(target)]
    return max(exact or found, key=lambda m: m.vote_count)


def _verdict_watch_facts(meta: TmdbMetadata, ctx: RecommendContext) -> str:
    # Exports often spell a title differently from TMDB ("Veep:"), so also take
    # the export spellings the watch index matched to this TMDB ID.
    names = {_norm_title(meta.title)} | {
        _norm_title(entry["title"]) for entry in ctx.watch_index.entries
        if entry.get("tmdb_id") == meta.tmdb_id and entry.get("content_type") == meta.content_type
    }
    matching = [
        e for e in ctx.events
        if _norm_title(e.series_name if e.content_type == "tv" else e.title) in names
    ]
    seen_it = bool(ctx.user_state and ctx.user_state.is_manually_watched(meta))
    marked = seen_it or ctx.watch_index.is_watched(meta)
    lines = []
    real = [e for e in matching if e.platform in REAL_DURATION_PLATFORMS]
    if seen_it:
        # Seen it is the owner saying they finished it, wherever the plays stop.
        lines.append("You marked it Seen it, so you have finished it.")
    elif real:
        hours = sum(e.watched_duration.total_seconds() for e in real) / 3600
        last = max(real, key=lambda e: e.timestamp)
        lines.append(f"You have watched {hours:.1f} hours of it, last on {last.timestamp:%B %d, %Y}.")
        if meta.content_type == "tv":
            episodes = len({e.title for e in real})
            lines.append(f'You have played {episodes} episode(s); the last was "{last.title}".')
    elif matching or marked:
        lines.append("You have marked it as watched, but there is no record of how much. "
                     "Do not guess how far you got.")
    else:
        lines.append("You have not watched any of it.")
    rating = ctx.user_state.get_rating(meta) if ctx.user_state else None
    if rating == user_store.RATING_MORE:
        lines.append("You marked it Loved.")
    elif rating == user_store.RATING_LESS:
        lines.append("You marked it Not for me.")
    return "\n".join(lines)


def _verdict_title_facts(meta: TmdbMetadata, ctx: RecommendContext) -> str:
    lines = []
    if meta.rating:
        source = "IMDb" if meta.rating_source == "imdb" else "TMDB"
        lines.append(f"{source} rating: {meta.rating:.1f}/10.")
    if meta.content_type == "tv":
        try:
            details = ctx.tmdb_client.fetch_tv_series_details(meta.tmdb_id)
        except Exception as exc:
            log.warning("Could not fetch show details for %r: %s", meta.title, exc)
            details = {}
        if details.get("number_of_seasons"):
            lines.append(f'{details["number_of_seasons"]} season(s), '
                         f'{details.get("number_of_episodes") or "?"} episodes.')
        if details.get("status"):
            lines.append(f'Status: {details["status"]}.')
    elif meta.runtime_minutes:
        lines.append(f"Runtime: {meta.runtime_minutes} minutes.")
    if meta.release_year:
        lines.append(f"First released: {meta.release_year}.")
    return "\n".join(lines)


def _handle_title_verdict(query: str, intent: QueryIntent, ctx: RecommendContext) -> list[Recommendation]:
    """Answer one-title questions: would I like X, should I watch or finish X."""
    target = intent.similar_to[0] if intent.similar_to else query
    log.debug("Handling title verdict for target: %r", target)

    meta = _verdict_lookup(target, intent.content_type, ctx)
    if not meta:
        return [Recommendation(
            title=target,
            content_type=intent.content_type if intent.content_type != "both" else "tv",
            score=0.0, vote_average=0.0, genres=[],
            explanation=f'I couldn\'t find "{target}" on TMDB. Check the spelling or try the full title.',
        )]
    attach_imdb_ratings([meta], ctx.tmdb_client)
    desc = enrich(meta, ctx.cache_dir, ctx.llm)

    prompt = (
        f'The person you are talking to asked: "{query}"\n\n'
        f'About "{meta.title}": {desc}\n\n'
        f'Facts about it:\n{_verdict_title_facts(meta, ctx)}\n\n'
        f'Their history with it:\n{_verdict_watch_facts(meta, ctx)}\n\n'
        f'Their taste profile:\n{whole_profile(ctx)}\n\n'
        'Answer them directly, speaking to them as "you". Start with a clear yes, no or '
        'probably, then give one or two concrete reasons in one or two short plain sentences. '
        'Use the facts above when they matter, such as how many seasons there are or '
        'whether the show has ended. Do not quote or paraphrase the taste profile\'s wording, '
        'and do not mention watch time unless it is given above. Plain text only, no markdown.'
    )
    response_text = ctx.llm.generate(prompt, role="reason", max_tokens=config.TOKENS_ABANDONED,
                                      timeout=config.TIMEOUT_REASON)

    providers = []
    if ctx.providers_cache_dir:
        providers = ctx.tmdb_client.get_watch_providers(
            meta.tmdb_id, meta.content_type, ctx.watch_region, ctx.providers_cache_dir,
        )
    return [Recommendation(
        title=meta.title,
        content_type=meta.content_type,
        score=0.5,
        vote_average=meta.rating,
        genres=meta.genres,
        explanation=_MARKDOWN.sub("", response_text).strip(),
        streaming_providers=providers,
        rating_source=meta.rating_source,
    )]


def _extract_why_not_title(query: str) -> str | None:
    """Extract title from 'why not X?' / 'why didn't you recommend X?' queries."""
    q = query.strip().rstrip("?").lower()
    for prefix in ("why not ", "why didn't you recommend ", "why wasn't ", "why isn't "):
        if q.startswith(prefix):
            return query.strip().rstrip("?")[len(prefix):].strip()
    return None


def _handle_why_not(title: str, ctx: RecommendContext) -> list[Recommendation]:
    """Trace a title through the pipeline and explain why it wasn't recommended."""
    lines: list[str] = [f'Tracing "{title}" through the pipeline:\n']

    # Step 1: TMDB lookup
    meta_tv = ctx.tmdb_client.get_metadata(title, "tv")
    meta_movie = ctx.tmdb_client.get_metadata(title, "movie")
    meta = meta_tv or meta_movie

    if not meta:
        lines.append("  TMDB: [bold red]Not found[/bold red] — title not in TMDB database.")
        lines.append("  → Try searching with the exact title, or it may be too obscure for TMDB.")
        return [Recommendation(
            title=title, content_type="unknown", score=0.0, vote_average=0.0, genres=[],
            explanation="\n".join(lines),
        )]

    # Resolve the IMDb-first rating once, so every exit below reports the
    # same rating the pipeline would have used.
    attach_imdb_ratings([meta], ctx.tmdb_client)
    ct_label = f"{meta.content_type.upper()} — ID {meta.tmdb_id}"
    genres_str = ", ".join(meta.genres) or "none"
    lines.append(f"  TMDB: [green]Found[/green] — {ct_label}, genres: [{genres_str}], {_rating_label(meta)}")

    # Step 2: Watch index
    if ctx.watch_index.is_watched(meta):
        lines.append("  Watch index: [yellow]WATCHED[/yellow] — already in your watch history.")
        lines.append("  → Excluded because you've already watched it.")
        return [Recommendation(
            title=meta.title, content_type=meta.content_type,
            score=0.0, vote_average=meta.rating, genres=meta.genres,
            rating_source=meta.rating_source,
            explanation="\n".join(lines),
        )]
    lines.append("  Watch index: [green]Not watched[/green] — not in watch history.")

    # Step 2b: Manual archive and dismissed check
    if ctx.user_state:
        if ctx.user_state.is_manually_watched(meta):
            lines.append("  User state: [yellow]WATCHED[/yellow] — manually added to archive.")
            lines.append("  → Excluded because you marked it as watched.")
            return [Recommendation(
                title=meta.title, content_type=meta.content_type,
                score=0.0, vote_average=meta.rating, genres=meta.genres,
                rating_source=meta.rating_source,
                explanation="\n".join(lines),
            )]
        if ctx.user_state.is_dismissed(meta):
            lines.append("  User state: [yellow]DISMISSED[/yellow] — marked as won't watch.")
            lines.append("  → Excluded because you dismissed this title.")
            return [Recommendation(
                title=meta.title, content_type=meta.content_type,
                score=0.0, vote_average=meta.rating, genres=meta.genres,
                rating_source=meta.rating_source,
                explanation="\n".join(lines),
            )]
        lines.append("  User state: [green]OK[/green] — not dismissed or manually archived.")

    # Step 3: Popularity / vote threshold
    if meta.vote_count < config.MIN_VOTE_COUNT:
        lines.append(
            f"  Popularity: [yellow]Below threshold[/yellow] — "
            f"only {meta.vote_count} votes (minimum {config.MIN_VOTE_COUNT})."
        )
        lines.append("  → Filtered out as too obscure. Lower MIN_VOTE_COUNT in config.py to include it.")
        return [Recommendation(
            title=meta.title, content_type=meta.content_type,
            score=0.0, vote_average=meta.rating, genres=meta.genres,
            rating_source=meta.rating_source,
            explanation="\n".join(lines),
        )]
    lines.append(f"  Popularity: [green]OK[/green] — {meta.vote_count} votes.")

    # Step 3b: Rating filter, on the same IMDb-first rating the pipeline uses
    if config.MIN_RATING > 0 and meta.rating < config.MIN_RATING:
        lines.append(
            f"  Rating: [yellow]Below minimum[/yellow] — "
            f"{_rating_label(meta)} (minimum {config.MIN_RATING})."
        )
        lines.append("  → Filtered by min_rating setting. Lower it in Settings to include this title.")
        return [Recommendation(
            title=meta.title, content_type=meta.content_type,
            score=0.0, vote_average=meta.rating, genres=meta.genres,
            rating_source=meta.rating_source,
            explanation="\n".join(lines),
        )]
    if config.MIN_RATING > 0:
        lines.append(f"  Rating: [green]OK[/green] — {_rating_label(meta)} (minimum {config.MIN_RATING}).")

    # Step 3c: Year filter
    if config.MIN_YEAR > 0 and meta.release_year and meta.release_year < config.MIN_YEAR:
        lines.append(
            f"  Year: [yellow]Too old[/yellow] — "
            f"released {meta.release_year} (minimum {config.MIN_YEAR})."
        )
        lines.append("  → Filtered by min_year setting. Lower it in Settings to include this title.")
        return [Recommendation(
            title=meta.title, content_type=meta.content_type,
            score=0.0, vote_average=meta.rating, genres=meta.genres,
            rating_source=meta.rating_source,
            explanation="\n".join(lines),
        )]
    if config.MIN_YEAR > 0 and meta.release_year:
        lines.append(f"  Year: [green]OK[/green] — released {meta.release_year} (minimum {config.MIN_YEAR}).")

    # Step 4: Candidate pool (we can't replay the last query, so explain what gets it included)
    lines.append(
        "  Candidate pool: Title would need to appear via TMDB Discover filters "
        "(matching genres/country/language) OR be suggested by Claude's semantic search."
    )
    lines.append(
        "  → If it didn't appear, try a broader query or mention it by name "
        "(e.g. \"something like <Title>\")."
    )

    return [Recommendation(
        title=meta.title, content_type=meta.content_type,
        score=0.0, vote_average=meta.rating, genres=meta.genres,
        rating_source=meta.rating_source,
        explanation="\n".join(lines),
    )]


_WHAT_ELSE_PATTERNS = re.compile(
    r'^(what else|more|show more|anything else|other options?)\??$', re.IGNORECASE
)
_MORE_LIKE_N = re.compile(r'^more like #?(\d+)', re.IGNORECASE)


# Concurrency for candidate-generation TMDB lookups. These are independent
# HTTP/cache reads, so fetching them in parallel collapses many serial round
# trips. Candidates are still appended serially afterward to keep dedup
# deterministic.
_CANDIDATE_FETCH_CONCURRENCY = 8


# A suggested name's show or movie match with under a fifth of the other's votes is dropped.
_LESSER_MATCH_RATIO = 5


def _parallel_fetch(fn, items: list):
    """Map ``fn`` over ``items`` in a thread pool, preserving input order.

    Per-item exceptions are swallowed (return None for that slot) so one failed
    TMDB lookup never aborts candidate generation — matching the old per-call
    tolerance where get_metadata simply returned None.
    """
    items = list(items)
    if not items:
        return []

    def _safe(item):
        try:
            return fn(item)
        except Exception as exc:   # network / parse failure on one lookup
            log.debug("Candidate fetch failed for %r: %s", item, exc)
            return None

    if len(items) == 1:
        return [_safe(items[0])]
    workers = min(_CANDIDATE_FETCH_CONCURRENCY, len(items))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_safe, items))


def _rating_label(c: TmdbMetadata) -> str:
    if c.rating_source == "imdb":
        return f"IMDb {c.rating:.1f} from {c.rating_votes:,} votes"
    return f"TMDB {c.rating:.1f} from {c.rating_votes:,} votes"


def attach_imdb_ratings(
    candidates: list[TmdbMetadata],
    tmdb: TmdbClient,
    db_path: str | None = None,
) -> None:
    """Fill imdb_id, imdb_rating, and imdb_votes in place from the local IMDb copy.

    Titles without an IMDb ID or rating keep TMDB's numbers. With no local
    copy this does nothing, so the pipeline behaves exactly as before.
    """
    db_path = db_path or config.IMDB_RATINGS_DB_PATH
    if not candidates or imdb_ratings.refreshed_at(db_path) is None:
        return
    missing = [c for c in candidates if not c.imdb_id and c.tmdb_id is not None]
    for c, imdb_id in zip(missing, _parallel_fetch(
            lambda c: tmdb.get_imdb_id(c.tmdb_id, c.content_type), missing)):
        c.imdb_id = imdb_id
    found = imdb_ratings.lookup(db_path, [c.imdb_id for c in candidates if c.imdb_id])
    for c in candidates:
        rating = found.get(c.imdb_id) if c.imdb_id else None
        if rating:
            c.imdb_rating, c.imdb_votes = rating.rating, rating.votes


_DISCOVER_SIZE = 30
_MAX_REFILL_ROUNDS = 2
_REFILL_SEEN_MAX = 80       # cap on titles named in a refill prompt


def _has_discover_filters(intent: "QueryIntent") -> bool:
    """Return True when TMDB Discover has user-specified narrowing filters."""
    return bool(
        intent.genres
        or intent.origin_countries
        or intent.languages
        or intent.year_from
        or intent.year_to
    )


def _matches_request(candidate: TmdbMetadata, intent: "QueryIntent") -> bool:
    """True if the candidate has the requested content type and falls in the requested years.

    Every candidate source goes through this, because related-title lookups and
    LLM suggestions do not honor the request on their own. An unknown release
    year passes, like an unknown runtime.
    """
    if intent.content_type in ("tv", "movie") and candidate.content_type != intent.content_type:
        return False
    year = candidate.release_year
    if year and intent.year_from and year < intent.year_from:
        return False
    if year and intent.year_to and year > intent.year_to:
        return False
    return True


def _min_year_applies(intent: "QueryIntent | None") -> bool:
    """The min_year setting is a default; a request that names years replaces it."""
    return config.MIN_YEAR > 0 and not (intent and (intent.year_from or intent.year_to))


def _candidate_allowed(
    candidate: TmdbMetadata,
    ctx: "RecommendContext",
    extra_excludes: set[str],
    intent: "QueryIntent | None" = None,
) -> bool:
    if intent is not None and not _matches_request(candidate, intent):
        return False
    if ctx.watch_index.is_watched(candidate):
        return False
    if candidate.title in extra_excludes:
        return False
    if ctx.user_state and ctx.user_state.is_manually_watched(candidate):
        return False
    if ctx.user_state and ctx.user_state.is_dismissed(candidate):
        return False
    if _min_year_applies(intent) and candidate.release_year and candidate.release_year < config.MIN_YEAR:
        return False
    return True


def _within_runtime(candidate: TmdbMetadata, max_runtime_minutes: int | None) -> bool:
    """True if the candidate fits the runtime ceiling.

    Unknown runtime always passes — it cannot be safely filtered. For TV,
    runtime_minutes is the episode runtime, so "under an hour" matches a
    45-minute episode.
    """
    ceiling = _optional_positive_int(max_runtime_minutes)
    if not ceiling:
        return True
    candidate_runtime = _optional_positive_int(candidate.runtime_minutes)
    if not candidate_runtime:
        return True
    return candidate_runtime <= ceiling


def _append_candidate(
    candidates: list[TmdbMetadata],
    seen_ids: set[tuple[str, int]],
    candidate: TmdbMetadata,
    ctx: "RecommendContext",
    extra_excludes: set[str],
    intent: "QueryIntent | None" = None,
) -> bool:
    key = (candidate.content_type, candidate.tmdb_id)
    if key in seen_ids:
        return False
    if not _candidate_allowed(candidate, ctx, extra_excludes, intent):
        return False
    candidates.append(candidate)
    seen_ids.add(key)
    return True


def ask(
    query: str,
    ctx: RecommendContext,
    top_n_override: int | None = None,
    conv_ctx: "ConversationContext | None" = None,
    intent_override: "QueryIntent | None" = None,
    context_note: str | None = None,
    exclude_titles: set[str] | None = None,
) -> list[Recommendation]:
    """Answer a natural language recommendation query end-to-end.

    ``exclude_titles`` are hard-excluded from the candidate pool (exact title
    match), e.g. titles already shown that a refinement should not repeat.
    """
    why_not_title = _extract_why_not_title(query)
    if why_not_title:
        return _handle_why_not(why_not_title, ctx)

    # Conversational refinement: "what else?" → re-run last query, exclude seen titles.
    if conv_ctx and _WHAT_ELSE_PATTERNS.match(query.strip()):
        log.debug("'What else?' detected — re-running last intent with exclusions")
        intent = conv_ctx.last_intent
        intent.top_n = top_n_override or intent.top_n
        extra_excludes = conv_ctx.excluded_titles
    else:
        extra_excludes: set[str] = set()
        # Conversational refinement: "more like #N" — extract title from last results.
        if conv_ctx:
            m = _MORE_LIKE_N.match(query.strip())
            if m:
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(conv_ctx.last_results):
                    picked = conv_ctx.last_results[idx].title
                    log.debug("'More like #%d' → using %r as similar_to", idx + 1, picked)
                    query = f"more like {picked}"

        if intent_override is not None:
            intent = intent_override
        else:
            intent = parse_intent(query, ctx.llm, conv_ctx=conv_ctx)
        if top_n_override is not None:
            intent.top_n = top_n_override

    # Hard exclusions (e.g. titles already shown that a refine must not repeat).
    if exclude_titles:
        extra_excludes = set(extra_excludes) | set(exclude_titles)

    if intent.special_intent in ('title_verdict', 'abandoned'):
        return _handle_title_verdict(query, intent, ctx)

    profile_for_prompt = _profile_for_prompt(ctx, intent)
    feedback_block = build_feedback_block()

    content_types = ['tv', 'movie'] if intent.content_type == 'both' else [intent.content_type]
    seen_ids: set[tuple[str, int]] = set()

    # Source 1: TMDB Discover (structured metadata filter)
    candidates: list[TmdbMetadata] = []
    run_discover = _has_discover_filters(intent) or not intent.similar_to
    if not run_discover:
        log.debug("Skipping unfiltered TMDB Discover for similar_to-only query")

    effective_year_from = config.MIN_YEAR if _min_year_applies(intent) else intent.year_from

    discover_cts = list(content_types) if run_discover else []

    def _add_discover(size: int) -> bool:
        """Add Discover candidates. A bigger size reaches further down the same list.

        Returns True if Discover filled the size asked for, i.e. may have more.
        """
        def _discover(ct):
            log.debug("TMDB discover: type=%s genres=%s countries=%s languages=%s years=%s-%s",
                       ct, intent.genres, intent.origin_countries, intent.languages,
                       intent.year_from, intent.year_to)
            return ctx.tmdb_client.search_by_filters(
                content_type=ct,
                genres=intent.genres,
                origin_countries=intent.origin_countries,
                languages=intent.languages,
                year_from=effective_year_from,
                year_to=intent.year_to,
                size=size,
            )

        pre_filter = len(candidates)
        may_have_more = False
        for ct, batch in zip(discover_cts, _parallel_fetch(_discover, discover_cts)):
            batch = batch or []
            may_have_more = may_have_more or len(batch) >= size
            log.debug("TMDB returned %d candidates for %s", len(batch), ct)
            for candidate in batch:
                _append_candidate(candidates, seen_ids, candidate, ctx, extra_excludes, intent)
        log.debug("Candidate filters: %d -> %d candidates",
                  pre_filter, len(candidates))
        return may_have_more

    _add_discover(_DISCOVER_SIZE)

    if intent.similar_to:
        related_added = 0
        seed_tasks = [(seed, ct) for seed in intent.similar_to for ct in content_types]

        def _related(task):
            seed_title, ct = task
            seed_meta = ctx.tmdb_client.get_metadata(seed_title, ct)
            if not seed_meta:
                return []
            return ctx.tmdb_client.get_related_titles(
                seed_meta.tmdb_id, seed_meta.content_type, size=30)

        for related in _parallel_fetch(_related, seed_tasks):
            for candidate in (related or []):
                if _append_candidate(candidates, seen_ids, candidate, ctx, extra_excludes, intent):
                    related_added += 1
        log.debug("TMDB related titles added %d new candidates", related_added)

    # Source 2: LLM suggestions (semantic, taste-aware — always runs)
    suggestion_keys: set[tuple[str, int]] = set()   # taste-aware picks to protect from the trim
    suggested_titles: set[str] = set()   # every title the LLM named, kept or filtered out
    requested_platforms = _requested_platform_brands(intent.platforms)

    def _add_suggestions(already_seen: list[str] | None = None,
                         restrict_platforms: bool = True) -> bool:
        """Add LLM suggestions. Returns True if the LLM named any title."""
        log.debug("Fetching LLM suggestions for semantic coverage (similar_to=%s)", intent.similar_to)
        suggestions = _generate_suggestions(query, profile_for_prompt, ctx.llm,
                                             similar_to=intent.similar_to,
                                             already_seen=already_seen,
                                             context_note=context_note,
                                             feedback_block=feedback_block,
                                             year_from=effective_year_from,
                                             year_to=intent.year_to,
                                             platforms=requested_platforms if restrict_platforms else None,
                                             region=ctx.watch_region,
                                             relax_platform=not restrict_platforms
                                             and bool(requested_platforms))
        log.debug("LLM suggested %d titles: %s", len(suggestions), suggestions)
        suggested_titles.update(suggestions)
        suggestion_count = 0
        suggestion_tasks = [(title, ct) for title in suggestions for ct in content_types]

        def _resolve(task):
            title, ct = task
            return title, ct, ctx.tmdb_client.get_metadata(title, ct)

        # A name can match a show and a movie ("Happy Valley": the crime series and a
        # small documentary). Drop a match far less known than the other one; keep
        # both when both are well known ("Fargo").
        matches_by_title: dict[str, list[TmdbMetadata]] = {}
        for resolved in _parallel_fetch(_resolve, suggestion_tasks):
            if not resolved:
                continue
            title, ct, meta = resolved
            if meta and meta.content_type == ct:
                matches_by_title.setdefault(title, []).append(meta)

        kept_matches = []
        for matches in matches_by_title.values():
            top_votes = max(m.vote_count for m in matches)
            kept_matches += [m for m in matches if m.vote_count * _LESSER_MATCH_RATIO >= top_votes]

        for meta in kept_matches:
            if _append_candidate(
                    candidates, seen_ids, meta, ctx, extra_excludes, intent):
                suggestion_count += 1
                if meta.tmdb_id is not None:
                    suggestion_keys.add((meta.content_type, meta.tmdb_id))
        log.debug("LLM suggestions added %d new candidates", suggestion_count)
        return bool(suggestions)

    _add_suggestions()

    # The rating floor runs before the runtime check, so a below-floor short
    # title cannot satisfy the runtime filter and then be removed, emptying the
    # pool the runtime fallback would otherwise have kept.
    attach_imdb_ratings(candidates, ctx.tmdb_client)
    if config.MIN_RATING > 0:
        candidates = [c for c in candidates if c.rating >= config.MIN_RATING]

    def _rank_pool(candidates: list[TmdbMetadata], context_note: str | None,
                   first_round: bool = True, platform_first: bool = True,
                   allow_platform_fallback: bool = False) -> list[Recommendation]:
        """Runtime-filter, trim, enrich, rank, and platform-filter one pool of candidates.

        Only the first round may relax the runtime limit or the platform filter;
        a refill must not sneak in titles the request rules out.
        The exception is the unrestricted suggestion pass after a platform search
        came back empty: its picks fall back like the first round's.
        """
        pool, pool_note = candidates, context_note   # for the unfiltered retry below
        # Runtime is a hard filter when known, applied once over the whole pool so a
        # fallback is possible. If every candidate with a known runtime exceeds the
        # ceiling (e.g. "movie under an hour" — feature films are rarely that short),
        # a strict filter would empty the pool; instead keep it and downgrade runtime
        # to a ranking signal so the user still sees the closest, shortest matches.
        if intent.max_runtime_minutes and candidates:
            within = [c for c in candidates if _within_runtime(c, intent.max_runtime_minutes)]
            if within or not first_round:
                candidates = within
            else:
                log.debug("Runtime ceiling %d emptied the pool; relaxing to a ranking signal",
                          intent.max_runtime_minutes)
                context_note = (
                    (context_note or "")
                    + f"\nRuntime limit ({intent.max_runtime_minutes} min) was too restrictive; "
                      "prefer the shortest strong matches and note if a pick runs longer. "
                      "Runtime does not count against fits_request for this query."
                ).strip()

        # Keep only what is on the requested services before ranking. Ranking
        # first and filtering after let a pool mostly on other services fill
        # every ranked slot, leaving nothing on the service the user asked for.
        # Compared by brand, since TMDB lists tiers and resells under several
        # names ("Paramount Plus Premium", "HBO Max Amazon Channel").
        # A ranking whose pool holds nothing on the requested services is the
        # fallback ranking: say availability does not count against fit, or the
        # ranker rejects the very titles the alternatives need.
        fallback_ranking = bool(requested_platforms) and (
            allow_platform_fallback or not platform_first)
        narrowed = False
        if platform_first and ctx.providers_cache_dir and requested_platforms and candidates:
            providers = _parallel_fetch(
                lambda c: ctx.tmdb_client.get_watch_providers(
                    c.tmdb_id, c.content_type, ctx.watch_region, ctx.providers_cache_dir),
                candidates)
            on_platform = [c for c, names in zip(candidates, providers)
                           if _on_platforms(names, requested_platforms)]
            log.debug("On requested platforms %s: %d of %d candidates",
                      requested_platforms, len(on_platform), len(candidates))
            if not on_platform:
                # Nothing on the services in this pool: this ranking feeds the
                # unfiltered fallback below.
                fallback_ranking = True
            # The first round keeps the whole pool when nothing is on the
            # platforms, so the unfiltered fallback below still has results.
            if on_platform or not (first_round or allow_platform_fallback):
                narrowed = len(on_platform) < len(candidates)
                candidates = on_platform

        if log.isEnabledFor(logging.DEBUG) and candidates:
            log.debug("Final candidate pool (%d): %s",
                       len(candidates),
                       [f"{c.title} ({c.content_type}, {_rating_label(c)})" for c in candidates])

        if not candidates:
            log.debug("No candidates after all sources, returning empty")
            return []

        # Bound enrichment/ranking cost, but never let the popularity sort discard the
        # taste-aware LLM suggestions: reserve their slots first, then fill the rest
        # with the strongest remaining candidates by rating weighted by vote volume.
        if len(candidates) > config.MAX_ENRICH_CANDIDATES:
            def _weight(c):
                return (c.rating or 0) * math.log10((c.rating_votes or 0) + 10)

            suggested = [c for c in candidates
                         if (c.content_type, c.tmdb_id) in suggestion_keys]
            others = [c for c in candidates
                      if (c.content_type, c.tmdb_id) not in suggestion_keys]
            suggested.sort(key=_weight, reverse=True)
            others.sort(key=_weight, reverse=True)
            kept = (suggested + others)[:config.MAX_ENRICH_CANDIDATES]
            log.debug("Trimming candidate pool %d -> %d before enrichment "
                      "(%d/%d protected LLM suggestions kept)",
                      len(candidates), config.MAX_ENRICH_CANDIDATES,
                      min(len(suggested), config.MAX_ENRICH_CANDIDATES), len(suggested))
            candidates = kept

        log.debug("Enriching %d candidates", len(candidates))
        # Keyed by identity: two candidates can share a title.
        meta_dict = {enrichment_key(c): c for c in candidates}
        enrichments = enrich_batch(meta_dict, ctx.cache_dir, ctx.llm)

        # Annotate results with streaming provider data (and optionally filter by platform).
        if ctx.providers_cache_dir:
            # Rank with a larger pool when platform filtering is active, so we have
            # enough candidates after discarding titles not on the requested service.
            rank_size = max(intent.top_n * 3, 15) if requested_platforms else intent.top_n
            results = rank_candidates(query, profile_for_prompt, candidates, enrichments,
                                      ctx.llm, rank_size, context_note=context_note,
                                      feedback_block=feedback_block,
                                      relax_platform=fallback_ranking)

            annotated = []
            unfiltered = []
            for rec in results:
                if rec.tmdb_id and rec.content_type:
                    providers = ctx.tmdb_client.get_watch_providers(
                        rec.tmdb_id, rec.content_type,
                        ctx.watch_region, ctx.providers_cache_dir,
                    )
                    rec.streaming_providers = providers
                unfiltered.append(rec)
                if requested_platforms:
                    if not _on_platforms(rec.streaming_providers, requested_platforms):
                        log.debug("Filtering out %r — not on requested platforms %s", rec.title, requested_platforms)
                        continue
                annotated.append(rec)
                if len(annotated) == intent.top_n:
                    break

            # Nothing on the platforms survived ranking: rank the whole pool once
            # more, so the unfiltered fallback still has off-platform picks to show.
            if (first_round or allow_platform_fallback) and not annotated and narrowed:
                log.debug("No on-platform pick survived ranking; ranking the whole pool")
                return _rank_pool(pool, pool_note, platform_first=False)

            # If platform filter removed everything, fall back to unfiltered results
            if ((first_round or allow_platform_fallback) and not annotated
                    and unfiltered and requested_platforms):
                log.debug("Platform filter removed all results — returning unfiltered top %d", intent.top_n)
                annotated = unfiltered[:intent.top_n]
                # Tell the user these are not on what they asked for.
                for rec in annotated:
                    rec.not_on_platforms = list(requested_platforms)

            return annotated

        results = rank_candidates(query, profile_for_prompt, candidates, enrichments,
                                  ctx.llm, intent.top_n, context_note=context_note,
                                  feedback_block=feedback_block,
                                  relax_platform=fallback_ranking)
        return results

    results = _rank_pool(candidates, context_note)

    # Off-service picks wait here, from every round: they must not fill the
    # count and stop the search for verified on-service matches.
    fallback_results = [r for r in results if r.not_on_platforms]
    results = [r for r in results if not r.not_on_platforms]

    # Nothing on the services survived: the next suggestion pass runs
    # unrestricted, because the alternatives need off-service titles.
    unrestricted_pass = bool(requested_platforms) and not results

    # Ranking, the runtime filter, and the score cutoff can all leave fewer than
    # asked for. Go back for more, a hard-capped couple of times: reach further
    # down Discover and ask the LLM for other titles, telling it what has been
    # tried. Only the new candidates are ranked, then merged in by score.
    for round_no in range(1, _MAX_REFILL_ROUNDS + 1):
        if len(results) >= intent.top_n:
            break
        log.debug("Only %d results for %d wanted; refill round %d",
                  len(results), intent.top_n, round_no)
        before = len(candidates)
        discover_full = _add_discover(_DISCOVER_SIZE * (round_no + 1)) if discover_cts else False
        rescue = unrestricted_pass
        unrestricted_pass = False
        suggested_any = _add_suggestions(
            sorted({c.title for c in candidates} | extra_excludes | suggested_titles)[:_REFILL_SEEN_MAX],
            restrict_platforms=not rescue)
        fresh = candidates[before:]
        attach_imdb_ratings(fresh, ctx.tmdb_client)
        if config.MIN_RATING > 0:
            fresh = [c for c in fresh if c.rating >= config.MIN_RATING]
        if fresh:
            seen = {(r.content_type, r.tmdb_id) for r in results}
            # Rank with the fallback allowed so off-service titles from any
            # round can become labeled alternatives once the search is done.
            new_recs = [r for r in _rank_pool(fresh, context_note, first_round=False,
                                              allow_platform_fallback=True)
                        if (r.content_type, r.tmdb_id) not in seen]
            fallback_results += [r for r in new_recs if r.not_on_platforms]
            results += [r for r in new_recs if not r.not_on_platforms]
            results.sort(key=lambda r: r.score, reverse=True)
            results = results[:intent.top_n]
        elif not discover_full and not suggested_any and not rescue:
            break   # both sources are out of titles; another round would find
                    # nothing. An empty rescue pass still earns the final
                    # service-specific round.

    # The labeled alternatives are shown only if the bounded search found
    # nothing on the requested services.
    if not results:
        results = fallback_results[:intent.top_n]

    if conv_ctx is not None:
        conv_ctx.last_intent = intent
    return results


def _generate_suggestions(
    query: str,
    taste_profile: str,
    client: LLMClient,
    similar_to: list[str] | None = None,
    already_seen: list[str] | None = None,
    context_note: str | None = None,
    feedback_block: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    platforms: list[str] | None = None,
    region: str = "",
    relax_platform: bool = False,
) -> list[str]:
    """Ask LLM to suggest specific titles based on query and taste profile."""
    seen_ctx = ""
    if already_seen:
        seen_ctx = f'Do not suggest any of these: {", ".join(already_seen)}. '
    similar_ctx = ""
    if similar_to:
        similar_ctx = f'\nThe user specifically wants something like: {", ".join(similar_to)}.\n'
    # Refinements such as "more obscure" arrive here, so the request can override the defaults below.
    note_ctx = f'Notes on the request: {context_note}\n' if context_note else ''
    # Titles on other services are dropped by the platform filter, so say so up
    # front rather than let the model fill slots with well-known titles elsewhere.
    if platforms:
        names = " or ".join(platforms)
        region_note = f" in the {region}" if region else ""
        platform_ctx = (f'Only titles streaming on {names}{region_note} count; '
                        'titles on other services are removed. ')
    elif relax_platform:
        # The query still names the service, so say availability does not
        # apply, or a compliant model keeps withholding off-platform titles.
        platform_ctx = ('The streaming services asked for came up empty. Ignore '
                        'streaming availability for this request and suggest '
                        'titles from any service; every other part of the '
                        'request still counts. ')
    else:
        platform_ctx = ''
    # Titles outside the years are dropped later, so say so rather than waste slots.
    if year_from and year_to:
        years_ctx = f'Only titles released from {year_from} to {year_to} count. '
    elif year_from:
        years_ctx = f'Only titles released in {year_from} or later count. '
    elif year_to:
        years_ctx = f'Only titles released in {year_to} or earlier count. '
    else:
        years_ctx = ''

    prompt = (
        f'A user asked for: "{query}"\n'
        f'{similar_ctx}{note_ctx}\n'
        f'Taste profile (background only; the query comes first):\n{taste_profile}\n\n'
        + (f'{feedback_block}\n\n' if feedback_block else '')
        + 'Name 40 real titles that clearly fit the request. This person prefers popular, '
        'well-known, widely liked films and shows over obscure or arthouse ones, unless the '
        'request asks for lesser-known picks; a strong '
        'rating and lots of votes are good signs. Feature films and full series only: no TV '
        'movies, specials, episodes, documentaries about the subject, or anime unless asked. '
        'The user has seen about 2,000 titles including most famous classics, so list more '
        'than you think is needed; anything already seen is removed automatically. '
        f'{platform_ctx}{years_ctx}{seen_ctx}\n'
        'Return ONLY a JSON array of exact title strings.'
    )
    response_text = client.generate(prompt, role="reason", max_tokens=config.TOKENS_SUGGESTIONS,
                                     timeout=config.TIMEOUT_REASON)
    try:
        result = _parse_json_response(response_text)
        return [t for t in result if isinstance(t, str)] if isinstance(result, list) else []
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
