"""Configuration loader.

Reads non-secret settings from config.yaml plus optional local overrides from
config.local.yaml. Secrets come from the environment, or from data/keys.env
when they were saved on the Settings page. All module-level attributes are
available as before for backward compat.

STREAMLINE_HOME selects one folder for all app data; when unset, the
checkout layout is kept (see APP_HOME below).
"""

import os
from pathlib import Path

import yaml

_ROOT = Path(__file__).parent


def _resolve_app_home(value: str) -> Path:
    """Prepare the folder STREAMLINE_HOME selects for all app data.

    Creates it when missing. An unusable folder stops the app with a clear
    message: falling back to another location would open an empty library.
    """
    home = Path(value).expanduser()
    if home.exists() and not home.is_dir():
        raise SystemExit(f"STREAMLINE_HOME points at a file, not a folder: {home}")
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SystemExit(f"STREAMLINE_HOME cannot be used as a folder: {home} ({exc})") from exc
    home = home.resolve()
    if not os.access(home, os.R_OK | os.W_OK | os.X_OK):
        raise SystemExit(f"STREAMLINE_HOME is not readable and writable: {home}")
    return home


def _check_old_layout(home: Path, root: Path) -> None:
    """Refuse to open an empty library when the checkout still holds the data.

    A selected home without a database while the checkout has one means the
    data was left behind: an old Docker compose file mounting data/ at
    /app/data, or a STREAMLINE_HOME set on a checkout that already has a
    library. Starting anyway would scatter new plays and ratings across both
    folders and lose them when the container is replaced.
    """
    if (home / "data" / "streamline.db").exists():
        return
    old = root / "data" / "streamline.db"
    if old.exists():
        raise SystemExit(
            f"STREAMLINE_HOME is {home}, which has no data/streamline.db, but one exists at {old}. "
            "Move the data into the STREAMLINE_HOME folder first (see \"Upgrading from the old "
            "layout\" in https://streamline-docs.pages.dev/guides/docker/), or unset "
            "STREAMLINE_HOME. Starting here would open an empty library and lose new data."
        )


# One folder for all app data: the database, saved keys, local settings,
# imported history, caches, generated profiles and logs. Unset keeps today's
# checkout layout, so existing installations keep working untouched. The
# folder holds the same relative layout as a checkout (data/,
# recommender/cache/, logs/, config.local.yaml). config.yaml itself ships
# with the application and stays in the checkout or image.
_home = os.environ.get("STREAMLINE_HOME", "").strip()
if _home:
    APP_HOME = _resolve_app_home(_home)
    _check_old_layout(APP_HOME, _ROOT)
else:
    APP_HOME = _ROOT

DATA_DIR = APP_HOME / "data"
CACHE_ROOT = APP_HOME / "recommender" / "cache"
LOG_DIR = APP_HOME / "logs"

_CONFIG_PATH = _ROOT / "config.yaml"
LOCAL_CONFIG_PATH = APP_HOME / "config.local.yaml"


def _load_yaml(path: Path) -> dict:
    # Docker makes a folder when a bind-mounted file is missing on the host.
    if not path.is_file():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _merge_dicts(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _merge_dicts(merged[key], value)
        else:
            merged[key] = value
    return merged


_cfg = _merge_dicts(_load_yaml(_CONFIG_PATH), _load_yaml(LOCAL_CONFIG_PATH))

# ── Logging ──
LOG_LEVEL = os.environ.get("LOG_LEVEL", _cfg.get("log_level", "WARNING")).upper()

# ── Secrets ──
# The keys the Settings page can set. A value saved there (data/keys.env) wins
# over the environment, since it is the newer choice; clearing it on the page
# brings back the environment value (.env is an optional launcher convenience).
SETTINGS_KEY_NAMES = (
    "TMDB_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
    "TVDB_API_KEY", "PLEX_URL", "PLEX_TOKEN", "PLEX_WEBHOOK_TOKEN",
    "RADARR_URL", "RADARR_API_KEY", "SONARR_URL", "SONARR_API_KEY",
)
KEYS_PATH = DATA_DIR / "keys.env"


def read_keys_file(path: Path = KEYS_PATH) -> dict[str, str]:
    """NAME=value lines saved by the Settings page; unknown names are ignored."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    keys = {}
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name.strip() in SETTINGS_KEY_NAMES and value.strip():
            keys[name.strip()] = value.strip()
    return keys


_saved_keys = read_keys_file()


def _secret(name: str) -> str:
    return _saved_keys.get(name) or os.environ.get(name, "")


TMDB_API_KEY = _secret("TMDB_API_KEY")
ANTHROPIC_API_KEY = _secret("ANTHROPIC_API_KEY")
GEMINI_API_KEY = _secret("GEMINI_API_KEY")
OPENAI_API_KEY = _secret("OPENAI_API_KEY")
# Plex: the webhook token guards POST /plex/webhook; URL and token let the
# webhook look up show IDs and sync ratings (see recommender/plex.py).
PLEX_WEBHOOK_TOKEN = _secret("PLEX_WEBHOOK_TOKEN")
PLEX_URL = _secret("PLEX_URL")
PLEX_TOKEN = _secret("PLEX_TOKEN")
# TheTVDB: followed shows' release times on On Deck (see recommender/tvdb.py).
TVDB_API_KEY = _secret("TVDB_API_KEY")
# Radarr and Sonarr: the watchlist's "Send to" button (see recommender/arr.py).
RADARR_URL = _secret("RADARR_URL")
RADARR_API_KEY = _secret("RADARR_API_KEY")
SONARR_URL = _secret("SONARR_URL")
SONARR_API_KEY = _secret("SONARR_API_KEY")

LLM_DEFAULT_API_KEY_ENVS: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "local": "OPENAI_API_KEY",  # local endpoints don't require a real key
    "tollfree": "TOLLFREE_API_KEY",
}

# ── LLM settings ──
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", _cfg.get("provider", "anthropic"))
LLM_MODELS: dict[str, dict[str, object]] = _cfg.get("models", {
    "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-5-5"},
    "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
    "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
    "local": {"fast": "llama3.2", "reason": "llama3.2", "base_url": "http://localhost:11434/v1"},
    "tollfree": {"fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5",
                 "base_url": "http://127.0.0.1:8096/v1", "timeout_scale": 3},
})


def get_llm_api_key_env(provider: str) -> str:
    """Resolve the environment variable name for a provider API key.

    The common case uses provider-specific defaults. config.yaml only needs an
    api_key_env entry when the deployment uses a non-standard variable name.
    """
    configured_models = LLM_MODELS.get(provider, {})
    configured_env = str(configured_models.get("api_key_env") or "").strip()
    if configured_env:
        return configured_env

    return LLM_DEFAULT_API_KEY_ENVS.get(provider, f"{provider.upper()}_API_KEY")

# ── LLM call settings ──
_llm_cfg = _cfg.get("llm", {})

# Timeouts (seconds)
TIMEOUT_FAST = _llm_cfg.get("timeout_fast", 30)
TIMEOUT_REASON = _llm_cfg.get("timeout_reason", 60)
TIMEOUT_PROFILE_BATCH = _llm_cfg.get("timeout_profile_batch", 60)
TIMEOUT_PROFILE_MERGE = _llm_cfg.get("timeout_profile_merge", 300)

# Max output tokens
TOKENS_FAST = _llm_cfg.get("tokens_fast", 200)
TOKENS_INTENT = _llm_cfg.get("tokens_intent", 650)
TOKENS_RANKING = _llm_cfg.get("tokens_ranking", 2000)
TOKENS_SUGGESTIONS = _llm_cfg.get("tokens_suggestions", 1000)
TOKENS_PROFILE_BATCH = _llm_cfg.get("tokens_profile_batch", 13000)
TOKENS_PROFILE_MERGE = _llm_cfg.get("tokens_profile_merge", 26000)
TOKENS_PROFILE_CLUSTERS = _llm_cfg.get("tokens_profile_clusters", 8000)
TOKENS_ABANDONED = _llm_cfg.get("tokens_abandoned", 500)

# Taste profile
PROFILE_BATCH_SIZE = _llm_cfg.get("profile_batch_size", 200)
RATE_LIMIT_WAIT = _llm_cfg.get("rate_limit_wait", 65)

# ── Scoring weights ──
_scoring = _cfg.get("scoring", {})
USE_VIEWING_SIGNALS = _scoring.get("use_viewing_signals", False)
WEIGHT_COMPLETION = _scoring.get("weight_completion", 0.5)
WEIGHT_REWATCH = _scoring.get("weight_rewatch", 0.3)
WEIGHT_RECENCY = _scoring.get("weight_recency", 0.2)
DEFAULT_TV_RUNTIME = _scoring.get("default_tv_runtime", 45)
DEFAULT_MOVIE_RUNTIME = _scoring.get("default_movie_runtime", 90)
REWATCH_SATURATION = _scoring.get("rewatch_saturation", 5)

# ── Manual title settings ──
_manual = _cfg.get("manual", {})
MANUAL_TIMESTAMP = _manual.get("timestamp", "now")  # "now" or "YYYY-MM-DD"
MANUAL_TV_DURATION_MINUTES = _manual.get("tv_duration_minutes", 45)
MANUAL_MOVIE_DURATION_MINUTES = _manual.get("movie_duration_minutes", 120)

# ── Recommendation settings ──
DEFAULT_TOP_N = _cfg.get("default_top_n", 3)
CANDIDATE_POOL_SIZE = _cfg.get("candidate_pool_size", 500)
# Upper bound on how many candidates get LLM enrichment + ranking. Enrichment is
# one serial LLM call per uncached title, so a broad query (e.g. from the Mood
# Match wizard) can otherwise enrich 100+ titles and take minutes. Filtered
# queries normally stay well under this, so they are unaffected.
MAX_ENRICH_CANDIDATES = int(_cfg.get("max_enrich_candidates", 40))
MIN_VOTE_COUNT = _cfg.get("min_vote_count", 20)
MIN_RATING = float(_cfg.get("min_rating", 0))
MIN_YEAR = int(_cfg.get("min_year", 0))
RECENCY_HALF_LIFE_DAYS = _cfg.get("recency_half_life_days", 90)

# ── Returning shows ──
RETURNING_SHOWS_LOOKBACK_DAYS = int(_cfg.get("returning_shows_lookback_days", 730))

# ── Mood Match wizard ──
_wizard = _cfg.get("wizard", {})
WIZARD_MAX_QUESTIONS = int(_wizard.get("max_questions", 4))
# Soft floor (incl. the content-type tap): the wizard must keep asking until it
# has this many answers before it may finish on its own. The user can still
# bail early with "Show me something now". Bounded by the max above.
WIZARD_MIN_QUESTIONS = min(int(_wizard.get("min_questions", 4)), WIZARD_MAX_QUESTIONS)
# Output-token ceiling for each wizard turn. The finalize turn emits a full
# QueryIntent JSON (summary + intent + context_note), which overflows the
# smaller intent-parsing budget and gets truncated, so it needs its own limit.
WIZARD_MAX_TOKENS = int(_wizard.get("max_tokens", 2000))

# ── Streaming availability ──
WATCH_REGION = _cfg.get("watch_region", "US")
STREAMING_PLATFORMS: list[str] = _cfg.get("streaming_platforms", [])
# Where Radarr and Sonarr put what the watchlist sends them. Blank means the
# service's first root folder and first quality profile.
ARR_SETTINGS: dict = _cfg.get("arr") or {}

# ── Data paths ──
_paths = _cfg.get("platform_paths", {})
# Platforms with a path set in a config file, rather than the built-in default.
CONFIGURED_PLATFORMS = frozenset(_paths)


def _resolve_platform_paths(platform: str, default: str | None) -> list[str]:
    """Normalize a platform_paths entry to a list of absolute path strings.

    Input shapes accepted (from config.yaml or config.local.yaml):
      - string        -> one path (wrapped in list)
      - list[str]     -> multiple paths
      - null / ""     -> disabled (empty list)
      - empty list    -> disabled (empty list)
      - missing key   -> repo default path (wrapped in list), or empty list if no default

    Returns an empty list to signal "disabled".
    """
    if platform not in _paths:
        # Missing key: keep repo default if one exists.
        if default is None:
            return []
        return [str(APP_HOME / default)]

    raw = _paths[platform]

    # Explicit null or empty string disables the source.
    if raw in (None, ""):
        return []

    # Normalize to list.
    if isinstance(raw, str):
        paths = [raw]
    elif isinstance(raw, list):
        paths = raw
    else:
        raise TypeError(f"platform_paths.{platform} must be a string, list, or null, got {type(raw).__name__}")

    # Filter out any empty strings, then resolve against APP_HOME.
    return [str(APP_HOME / p) for p in paths if p]


PLATFORM_PATHS: dict[str, list[str]] = {
    "netflix": _resolve_platform_paths("netflix", "data/netflix/export.zip"),
    "prime": _resolve_platform_paths("prime", "data/prime_video/Prime Video.zip"),
    "apple_tv": _resolve_platform_paths("apple_tv", "data/AppleTV/Apple Media Services Information Part 1 of 2.zip"),
    "disney": _resolve_platform_paths("disney", None),
    "hbo": _resolve_platform_paths("hbo", None),
}
DISNEY_PROFILES: list[str] = list(_cfg.get("disney_profiles", []) or [])
NETFLIX_PROFILES: list[str] = list(_cfg.get("netflix_profiles", []) or [])
MANUAL_TV_PATH = str(APP_HOME / _cfg.get("manual_tv_path", "data/manual/tv.csv"))
MANUAL_MOVIES_PATH = str(APP_HOME / _cfg.get("manual_movies_path", "data/manual/movies.csv"))
OVERRIDES_PATH = str(APP_HOME / _cfg.get("overrides_path", "data/overrides.json"))
EVENT_DB_PATH = str(APP_HOME / _cfg.get("event_db_path", "data/streamline.db"))

# ── Backups ──
_backup = _cfg.get("backup", {}) or {}
BACKUP_KEEP = int(_backup.get("keep") or 7)
BACKUP_FOLDER = (_backup.get("folder") or "").strip() or None
BACKUP_RCLONE_REMOTE = (_backup.get("rclone_remote") or "").strip() or None

# ── Cache paths (under CACHE_ROOT; not user-configurable) ──
CACHE_DIR = str(CACHE_ROOT / "tmdb")
ENRICHMENT_CACHE_DIR = str(CACHE_ROOT / "enrichments")
PROVIDERS_CACHE_DIR = str(CACHE_ROOT / "providers")
# Find page: US now-playing ids on a 6h TTL.
FIND_CACHE_DIR = str(CACHE_ROOT / "find")
RELEASE_CACHE_DIR = str(CACHE_ROOT / "releases")
# Followed shows' regular air times (recommender/tvdb.py).
TVDB_CACHE_DIR = str(CACHE_ROOT / "tvdb")
# Local copy of IMDb's daily ratings dataset (recommender/imdb_ratings.py).
IMDB_RATINGS_DB_PATH = str(CACHE_ROOT / "imdb_ratings.db")
TASTE_PROFILE_PATH = str(CACHE_ROOT / "taste_profile.txt")
STRUCTURED_TASTE_PROFILE_PATH = str(CACHE_ROOT / "taste_profile_structured.json")
# Taste tags per loved title, the household's theme map, and saved row words.
TASTE_TAGS_PATH = str(CACHE_ROOT / "taste_tags.json")
TASTE_THEMES_PATH = str(CACHE_ROOT / "taste_themes.json")
TASTE_WORDS_PATH = str(CACHE_ROOT / "taste_words.json")
TASTE_PLACEMENTS_PATH = str(CACHE_ROOT / "taste_placements.json")
WATCH_INDEX_PATH = str(CACHE_ROOT / "watch_index.json")
FEEDBACK_PATH = str(CACHE_ROOT / "feedback.json")
TMDB_AUDIT_PATH = str(CACHE_ROOT / "logs/tmdb_audit.txt")
PROFILE_STALE_FLAG = str(CACHE_ROOT / ".profile_stale")
APP_LOG_PATH = str(LOG_DIR / "app.log")
