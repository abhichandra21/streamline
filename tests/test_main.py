import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from recommender.models import Recommendation


def make_rec(title="Broadchurch", explanation="Great fit."):
    return Recommendation(
        title=title, content_type="tv", score=0.9,
        vote_average=8.4, genres=["Crime", "Drama"],
        explanation=explanation,
    )


def test_print_recommendations_shows_title(capsys):
    from recommender.main import print_recommendations
    results = [make_rec("Broadchurch", "Fits your British crime taste.")]
    print_recommendations(results, "British crime drama")
    out = capsys.readouterr().out
    assert "Broadchurch" in out
    assert "Fits your British crime taste" in out


def test_print_recommendations_names_rating_source(capsys):
    from recommender.main import print_recommendations
    imdb = make_rec("Andhadhun", "x")
    imdb.vote_average, imdb.rating_source = 8.2, "imdb"
    tmdb = make_rec("Broadchurch", "y")
    print_recommendations([imdb, tmdb], "q")
    out = capsys.readouterr().out
    assert "IMDb 8.2" in out
    assert "TMDB " in out


def test_print_recommendations_empty(capsys):
    from recommender.main import print_recommendations
    print_recommendations([], "query")
    out = capsys.readouterr().out
    assert "No recommendations" in out


def test_main_exits_without_anthropic_key(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['recommender', 'test query'])
    import config
    original = config.ANTHROPIC_API_KEY
    config.ANTHROPIC_API_KEY = ""
    try:
        with pytest.raises(SystemExit) as exc_info:
            from recommender import main as main_module
            import importlib
            importlib.reload(main_module)
            main_module.main()
        assert exc_info.value.code == 1
    finally:
        config.ANTHROPIC_API_KEY = original


def test_create_client_reads_configured_api_key_name_only_from_environment(monkeypatch):
    import config
    from recommender.llm import create_client

    original_models = config.LLM_MODELS
    monkeypatch.setattr(
        config,
        "LLM_MODELS",
        {
            **original_models,
            "anthropic": {
                **original_models["anthropic"],
                "api_key_env": "WATCH_REGION",
            },
        },
    )
    monkeypatch.delenv("WATCH_REGION", raising=False)

    with pytest.raises(RuntimeError, match="WATCH_REGION not set"):
        create_client("anthropic")


def test_load_context_exits_if_no_watch_index(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, 'WATCH_INDEX_PATH', str(tmp_path / 'missing.json'))
    monkeypatch.setattr(config, 'TASTE_PROFILE_PATH', str(tmp_path / 'profile.txt'))
    monkeypatch.setattr(config, 'PLATFORM_PATHS', {})
    with pytest.raises(SystemExit):
        from recommender.main import load_context
        load_context()


def test_load_context_exits_if_no_taste_profile(tmp_path, monkeypatch):
    import config
    import json
    index_path = tmp_path / 'watch_index.json'
    index_path.write_text(json.dumps([{"tmdb_id": 0, "title": "downton abbey", "content_type": "tv"}]))
    monkeypatch.setattr(config, 'WATCH_INDEX_PATH', str(index_path))
    monkeypatch.setattr(config, 'TASTE_PROFILE_PATH', str(tmp_path / 'missing.txt'))
    monkeypatch.setattr(config, 'PLATFORM_PATHS', {})
    with pytest.raises(SystemExit):
        from recommender.main import load_context
        load_context()


def test_load_context_returns_lazy_context_regardless_of_platform_paths(monkeypatch, tmp_path):
    """load_context no longer parses zips; platform paths are ignored at runtime."""
    import config
    import json
    from recommender import main as main_module

    index_path = tmp_path / 'watch_index.json'
    index_path.write_text(json.dumps([{"tmdb_id": 0, "title": "downton abbey", "content_type": "tv"}]))
    profile_path = tmp_path / 'profile.txt'
    profile_path.write_text('taste profile')
    db_path = str(tmp_path / 'streamline.db')

    monkeypatch.setattr(config, 'PLATFORM_PATHS', {'netflix': ['/tmp/missing.zip'], 'prime': [], 'apple_tv': []})
    monkeypatch.setattr(config, 'MANUAL_TV_PATH', None)
    monkeypatch.setattr(config, 'MANUAL_MOVIES_PATH', None)
    monkeypatch.setattr(config, 'WATCH_INDEX_PATH', str(index_path))
    monkeypatch.setattr(config, 'TASTE_PROFILE_PATH', str(profile_path))
    monkeypatch.setattr(config, 'TMDB_API_KEY', 'tmdb')
    monkeypatch.setattr(config, 'EVENT_DB_PATH', db_path)
    monkeypatch.setattr(main_module, 'create_client', lambda _provider=None: object())

    ctx = main_module.load_context()

    # Events are lazy — no zip was parsed, no DB exists yet, so load returns []
    assert ctx.events == []
    # _events_resolved is None until first access (lazy)
    # (already resolved above by ctx.events call, so check _events_loader was set)
    assert ctx._events_loader is not None


def test_load_context_fallback_does_not_recreate_db(monkeypatch, tmp_path):
    import config
    import json
    from datetime import datetime, timedelta
    from recommender import main as main_module
    import recommender.setup as setup_module
    from recommender.ingestion.base import WatchEvent

    index_path = tmp_path / "watch_index.json"
    index_path.write_text(json.dumps([{"tmdb_id": 0, "title": "ted lasso", "content_type": "tv"}]))
    profile_path = tmp_path / "profile.txt"
    profile_path.write_text("taste profile")
    db_path = tmp_path / "streamline.db"

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(profile_path))
    monkeypatch.setattr(config, "TMDB_API_KEY", "tmdb")
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(db_path))
    monkeypatch.setattr(main_module, "create_client", lambda _provider=None: object())
    monkeypatch.setattr(
        setup_module,
        "_PLATFORM_PARSERS",
        [("netflix", lambda _path: [
            WatchEvent(
                platform="netflix",
                title="Ted Lasso S1E1",
                content_type="tv",
                series_name="Ted Lasso",
                watched_duration=timedelta(hours=1),
                total_duration=None,
                timestamp=datetime(2026, 1, 1),
                profile="user",
            )
        ])],
    )
    monkeypatch.setattr(setup_module, "_compute_file_sha256", lambda _path: "ignored")

    ctx = main_module.load_context()

    assert [event.series_name for event in ctx.events] == ["Ted Lasso"]
    assert not db_path.exists()


def test_resolve_platform_path_uses_default_when_key_missing(monkeypatch):
    import config

    monkeypatch.setattr(config, '_paths', {})

    resolved = config._resolve_platform_paths('netflix', 'data/netflix/export.zip')

    assert resolved == [str(config._ROOT / 'data/netflix/export.zip')]


def test_resolve_platform_path_allows_explicit_disable(monkeypatch):
    import config

    monkeypatch.setattr(config, '_paths', {'netflix': None})
    assert config._resolve_platform_paths('netflix', 'data/netflix/export.zip') == []

    monkeypatch.setattr(config, '_paths', {'netflix': ''})
    assert config._resolve_platform_paths('netflix', 'data/netflix/export.zip') == []


def test_merge_dicts_applies_local_overrides_recursively():
    import config

    base = {
        "platform_paths": {"netflix": None, "prime": None},
        "models": {"openai": {"fast": "base-fast"}},
    }
    local = {
        "platform_paths": {"netflix": "data/netflix/export.zip"},
        "models": {"openai": {"reason": "local-reason"}},
    }

    merged = config._merge_dicts(base, local)

    assert merged["platform_paths"]["netflix"] == "data/netflix/export.zip"
    assert merged["platform_paths"]["prime"] is None
    assert merged["models"]["openai"]["fast"] == "base-fast"
    assert merged["models"]["openai"]["reason"] == "local-reason"


def test_run_ingest_only_exits_if_no_provider_zips_are_configured(monkeypatch, capsys):
    import config
    import recommender.setup as setup

    monkeypatch.setattr(config, 'PLATFORM_PATHS', {'netflix': [], 'prime': [], 'apple_tv': []})
    monkeypatch.setattr(config, 'MANUAL_TV_PATH', 'manual-tv.csv')
    monkeypatch.setattr(config, 'MANUAL_MOVIES_PATH', 'manual-movies.csv')
    monkeypatch.setattr(setup, 'parse_manual', lambda *_args: [object()])

    with pytest.raises(SystemExit) as exc_info:
        setup.run_ingest_only()

    assert exc_info.value.code == 1
    assert 'No providers configured' in capsys.readouterr().err


def test_web_build_context_uses_lazy_events_loader(monkeypatch, tmp_path):
    """_build_context no longer parses zips; it sets a lazy events loader from the DB."""
    import config
    from recommender import web
    import json

    index_path = tmp_path / 'watch_index.json'
    index_path.write_text(json.dumps([{"tmdb_id": 0, "title": "downton abbey", "content_type": "tv"}]))
    profile_path = tmp_path / 'profile.txt'
    profile_path.write_text('taste profile')

    monkeypatch.setattr(config, 'WATCH_INDEX_PATH', str(index_path))
    monkeypatch.setattr(config, 'TASTE_PROFILE_PATH', str(profile_path))
    monkeypatch.setattr(config, 'TMDB_API_KEY', 'tmdb')
    monkeypatch.setattr(config, 'EVENT_DB_PATH', str(tmp_path / 'events.db'))
    monkeypatch.setattr(web, 'create_client', lambda: object())
    monkeypatch.setattr(web, 'load_events', lambda _path: [])

    ctx = web._build_context()

    # No zip parsing; context is built cleanly with a lazy events loader
    assert ctx is not None
    assert ctx._events_loader is not None


def test_run_ingest_only_accepts_empty_provider_export(monkeypatch, capsys, tmp_path):
    import config
    import recommender.setup as setup

    monkeypatch.setattr(config, 'PLATFORM_PATHS', {'netflix': ['/tmp/export.zip'], 'prime': [], 'apple_tv': []})
    monkeypatch.setattr(config, 'MANUAL_TV_PATH', None)
    monkeypatch.setattr(config, 'MANUAL_MOVIES_PATH', None)
    monkeypatch.setattr(config, 'EVENT_DB_PATH', str(tmp_path / 'streamline.db'))
    monkeypatch.setattr(setup, '_PLATFORM_PARSERS', [('netflix', lambda _path: [])])
    monkeypatch.setattr(setup, '_compute_file_sha256', lambda _path: 'fakesha256')

    setup.run_ingest_only()

    assert 'netflix:' in capsys.readouterr().err


def test_apple_tv_parse_reports_invalid_zip(tmp_path):
    from recommender.ingestion.apple_tv import parse

    bad_zip = tmp_path / 'bad.zip'
    bad_zip.write_text('not a zip archive')

    with pytest.raises(ValueError, match='Invalid zip file'):
        parse(str(bad_zip))


def _saved_settings(config_path):
    """The settings in effect after a save: config.yaml with config.local.yaml on top."""
    from recommender import web
    local_path = config_path.with_name("config.local.yaml")
    local = yaml.safe_load(local_path.read_text()) if local_path.exists() else {}
    return web._merge_settings_defaults(yaml.safe_load(config_path.read_text()) or {}, local or {})


def _settings_test_client(tmp_path, monkeypatch, raw_cfg: dict | None = None):
    import config
    from recommender import web

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw_cfg or {}, sort_keys=False))

    monkeypatch.setattr(web, "_CONFIG_PATH", config_path)
    # Settings save to the local config under the app home, not next to config.yaml.
    monkeypatch.setattr(config, "LOCAL_CONFIG_PATH", tmp_path / "config.local.yaml")
    monkeypatch.setattr(web, "_reload_app_config", lambda: None)
    web.app.config.update(TESTING=True, SECRET_KEY="test-secret")
    client = web.app.test_client()
    # Set up a CSRF token in the session
    with client.session_transaction() as sess:
        sess["csrf_token"] = "test-csrf-token"
    return client, config_path, web


def _settings_form_data(web, raw_cfg: dict | None = None, **overrides):
    cfg = web._resolve_settings_config(raw_cfg or {})
    data = {
        "provider": cfg["provider"],
        "anthropic_fast": cfg["models"]["anthropic"]["fast"],
        "anthropic_reason": cfg["models"]["anthropic"]["reason"],
        "anthropic_api_key_env": cfg["models"]["anthropic"].get("api_key_env", ""),
        "gemini_fast": cfg["models"]["gemini"]["fast"],
        "gemini_reason": cfg["models"]["gemini"]["reason"],
        "gemini_api_key_env": cfg["models"]["gemini"].get("api_key_env", ""),
        "openai_fast": cfg["models"]["openai"]["fast"],
        "openai_reason": cfg["models"]["openai"]["reason"],
        "openai_api_key_env": cfg["models"]["openai"].get("api_key_env", ""),
        "openai_base_url": cfg["models"]["openai"].get("base_url") or "",
        "llm_timeout_fast": str(cfg["llm"]["timeout_fast"]),
        "llm_timeout_reason": str(cfg["llm"]["timeout_reason"]),
        "llm_timeout_profile_batch": str(cfg["llm"]["timeout_profile_batch"]),
        "llm_timeout_profile_merge": str(cfg["llm"]["timeout_profile_merge"]),
        "llm_tokens_fast": str(cfg["llm"]["tokens_fast"]),
        "llm_tokens_intent": str(cfg["llm"]["tokens_intent"]),
        "llm_tokens_ranking": str(cfg["llm"]["tokens_ranking"]),
        "llm_tokens_suggestions": str(cfg["llm"]["tokens_suggestions"]),
        "llm_tokens_profile_batch": str(cfg["llm"]["tokens_profile_batch"]),
        "llm_tokens_profile_merge": str(cfg["llm"]["tokens_profile_merge"]),
        "llm_tokens_abandoned": str(cfg["llm"]["tokens_abandoned"]),
        "llm_profile_batch_size": str(cfg["llm"]["profile_batch_size"]),
        "llm_rate_limit_wait": str(cfg["llm"]["rate_limit_wait"]),
        "weight_completion": str(cfg["scoring"]["weight_completion"]),
        "weight_rewatch": str(cfg["scoring"]["weight_rewatch"]),
        "weight_recency": str(cfg["scoring"]["weight_recency"]),
        "default_tv_runtime": str(cfg["scoring"]["default_tv_runtime"]),
        "default_movie_runtime": str(cfg["scoring"]["default_movie_runtime"]),
        "rewatch_saturation": str(cfg["scoring"]["rewatch_saturation"]),
        "default_top_n": str(cfg["default_top_n"]),
        "min_vote_count": str(cfg["min_vote_count"]),
        "recency_half_life_days": str(cfg["recency_half_life_days"]),
        "watch_region": cfg["watch_region"],
        "streaming_platforms": ", ".join(cfg["streaming_platforms"]),
        "manual_timestamp_mode": "now" if cfg["manual"]["timestamp"] == "now" else "fixed",
        "manual_timestamp_date": "2022-01-01" if cfg["manual"]["timestamp"] == "now" else cfg["manual"]["timestamp"],
        "manual_tv_duration": str(cfg["manual"]["tv_duration_minutes"]),
        "manual_movie_duration": str(cfg["manual"]["movie_duration_minutes"]),
        "log_level": cfg["log_level"],
    }
    data["_csrf_token"] = "test-csrf-token"
    data.update(overrides)
    return data


def test_settings_page_populates_runtime_defaults_and_accepts_blank_numeric_fields(tmp_path, monkeypatch):
    raw_cfg = {"provider": "gemini"}
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    response = client.get("/settings")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="llm_timeout_fast" value="30"' in body
    assert 'name="default_tv_runtime" value="45"' in body
    assert 'name="default_top_n" value="3"' in body
    assert 'name="recency_half_life_days" value="90"' in body

    post_response = client.post(
        "/settings",
        data=_settings_form_data(
            web,
            raw_cfg,
            llm_timeout_fast="",
            weight_completion="",
            default_tv_runtime="",
            default_top_n="",
            recency_half_life_days="",
            manual_tv_duration="",
        ),
    )

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["llm"]["timeout_fast"] == 30
    assert saved_cfg["scoring"]["weight_completion"] == 0.5
    assert saved_cfg["scoring"]["default_tv_runtime"] == 45
    assert saved_cfg["default_top_n"] == 3
    assert saved_cfg["recency_half_life_days"] == 90
    assert saved_cfg["manual"]["tv_duration_minutes"] == 45


def test_settings_save_preserves_custom_manual_timestamp(tmp_path, monkeypatch):
    raw_cfg = {"manual": {"timestamp": "2024-07-01"}}
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    response = client.get("/settings")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="manual_timestamp_date"' in body
    assert 'value="2024-07-01"' in body

    post_response = client.post(
        "/settings",
        data=_settings_form_data(web, raw_cfg, log_level="DEBUG"),
    )

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["manual"]["timestamp"] == "2024-07-01"


def test_settings_save_shows_rebuild_command_after_scoring_change(tmp_path, monkeypatch):
    raw_cfg = {"provider": "anthropic"}
    client, _, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post(
        "/settings",
        data=_settings_form_data(
            web,
            raw_cfg,
            weight_completion="0.6",
            weight_rewatch="0.2",
            weight_recency="0.2",
        ),
    )

    assert post_response.status_code == 302
    location = post_response.headers["Location"]
    assert "saved=1" in location
    assert "rebuild_command" in location
    assert "refresh-profile" in location


def test_settings_page_shows_default_api_key_env_as_placeholder(tmp_path, monkeypatch):
    raw_cfg = {"provider": "gemini"}
    client, _, _ = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    response = client.get("/settings")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="gemini_api_key_env"' in body
    assert 'placeholder="GEMINI_API_KEY"' in body
    assert 'value="GEMINI_API_KEY"' not in body


def test_settings_page_renders_provider_panels_for_client_side_switching(tmp_path, monkeypatch):
    raw_cfg = {"provider": "anthropic"}
    client, _, _ = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    response = client.get("/settings")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'data-provider-panel="anthropic"' in body
    assert 'data-provider-panel="gemini"' in body
    assert 'data-provider-panel="openai"' in body


def test_settings_save_omits_default_api_key_env_names(tmp_path, monkeypatch):
    raw_cfg = {
        "provider": "anthropic",
        "models": {
            "anthropic": {"api_key_env": "ANTHROPIC_API_KEY"},
            "gemini": {"api_key_env": "GEMINI_API_KEY"},
            "openai": {"api_key_env": "OPENAI_API_KEY"},
        },
    }
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg))

    assert post_response.status_code == 302
    # Default names are never written as overrides, and config.yaml is left as it was.
    local_cfg = yaml.safe_load(config_path.with_name("config.local.yaml").read_text()) or {}
    for provider in ("anthropic", "gemini", "openai"):
        assert "api_key_env" not in local_cfg.get("models", {}).get(provider, {})
    assert yaml.safe_load(config_path.read_text()) == raw_cfg


def test_settings_save_preserves_custom_api_key_env_override(tmp_path, monkeypatch):
    raw_cfg = {
        "provider": "openai",
        "models": {
            "openai": {
                "fast": "gpt-4.1-mini",
                "reason": "gpt-4.1",
                "api_key_env": "STREAMLINE_OPENAI_KEY",
            },
        },
    }
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg))

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["models"]["openai"]["api_key_env"] == "STREAMLINE_OPENAI_KEY"


def test_settings_save_clears_custom_api_key_env_override(tmp_path, monkeypatch):
    raw_cfg = {
        "provider": "openai",
        "models": {
            "openai": {
                "fast": "gpt-4.1-mini",
                "reason": "gpt-4.1",
                "api_key_env": "STREAMLINE_OPENAI_KEY",
            },
        },
    }
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post(
        "/settings",
        data=_settings_form_data(web, raw_cfg, openai_api_key_env=""),
    )

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["models"]["openai"]["api_key_env"] == "OPENAI_API_KEY"
    assert yaml.safe_load(config_path.read_text()) == raw_cfg


def test_settings_save_preserves_explicit_platform_path_disables(tmp_path, monkeypatch):
    raw_cfg = {
        "platform_paths": {
            "netflix": None,
            "prime": "",
            "apple_tv": "data/AppleTV/export.zip",
        }
    }
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg))

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["platform_paths"] == {
        "netflix": None,
        "prime": "",
        "apple_tv": "data/AppleTV/export.zip",
    }


def test_settings_save_preserves_local_model_token_controls(tmp_path, monkeypatch):
    raw_cfg = {
        "models": {
            "local": {
                "fast": "gpt-oss:120b",
                "reason": "gpt-oss:120b",
                "base_url": "http://192.168.1.75:11434/v1",
                "thinking": True,
                "thinking_token_scale": 1,
                "thinking_token_floor": 0,
            }
        }
    }
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg))

    assert post_response.status_code == 302
    saved_cfg = _saved_settings(config_path)
    assert saved_cfg["models"]["local"] == raw_cfg["models"]["local"]


def test_web_module_initializes_logging_on_import():
    import recommender.log as log_module
    import recommender.web as web_module

    original_setup_logging = log_module.setup_logging
    calls: list[str | None] = []

    def fake_setup_logging(level_override: str | None = None) -> None:
        calls.append(level_override)

    try:
        log_module.setup_logging = fake_setup_logging
        importlib.reload(web_module)
        assert calls == [None]
    finally:
        log_module.setup_logging = original_setup_logging
        importlib.reload(web_module)


# ── 3b: apple_tv key in PLATFORM_PATHS ────────────────────────────────────

def test_apple_tv_key_present_in_platform_paths():
    import config
    assert "apple_tv" in config.PLATFORM_PATHS


# ── 3c: _resolve_platform_path with default=None ─────────────────────────

def test_resolve_platform_path_with_none_default_returns_none_when_key_missing(monkeypatch):
    import config
    monkeypatch.setattr(config, "_paths", {})
    assert config._resolve_platform_paths("apple_tv", None) == []


# ── 3d: config.local.yaml overrides config.yaml when both present ─────────

def test_local_config_overrides_base_config_when_both_files_present(tmp_path):
    import config

    base_file = tmp_path / "config.yaml"
    base_file.write_text(
        "provider: anthropic\nplatform_paths:\n  netflix: data/netflix/export.zip\n"
    )
    local_file = tmp_path / "config.local.yaml"
    local_file.write_text(
        "platform_paths:\n  apple_tv: /path/to/apple_export.zip\n"
    )

    base = config._load_yaml(base_file)
    local = config._load_yaml(local_file)
    merged = config._merge_dicts(base, local)

    assert merged["provider"] == "anthropic"
    assert merged["platform_paths"]["netflix"] == "data/netflix/export.zip"
    assert merged["platform_paths"]["apple_tv"] == "/path/to/apple_export.zip"


# ── 4c: Mixed: one provider fails, one succeeds -> strict mode exit 1 ──────

def test_run_ingest_only_exits_if_one_provider_fails_in_strict_mode(monkeypatch, capsys):
    import config
    import recommender.setup as setup
    from datetime import datetime, timedelta
    from recommender.ingestion.base import WatchEvent

    def _ok_parser(_path):
        return [WatchEvent(
            platform="netflix",
            title="Succession",
            content_type="tv",
            series_name="Succession",
            watched_duration=timedelta(hours=1),
            total_duration=None,
            timestamp=datetime(2026, 1, 1),
            profile="",
        )]

    def _fail_parser(_path):
        raise ValueError("corrupt zip")

    monkeypatch.setattr(config, "PLATFORM_PATHS", {
        "netflix": "/tmp/netflix.zip",
        "prime": "/tmp/prime.zip",
        "apple_tv": None,
    })
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [
        ("netflix", _ok_parser),
        ("prime", _fail_parser),
    ])

    with pytest.raises(SystemExit) as exc_info:
        setup.run_ingest_only()

    assert exc_info.value.code == 1
    assert "FAIL" in capsys.readouterr().err


# ── 4d: All providers valid with events -> prints TV/movie breakdown ────────

def test_run_ingest_only_prints_tv_and_movie_summary(monkeypatch, capsys, tmp_path):
    import config
    import recommender.setup as setup
    from datetime import datetime, timedelta
    from recommender.ingestion.base import WatchEvent

    def _parser(_path):
        return [
            WatchEvent(
                platform="netflix",
                title="Succession: Season 1: Episode 1 (Episode 1)",
                content_type="tv",
                series_name="Succession",
                watched_duration=timedelta(hours=1),
                total_duration=None,
                timestamp=datetime(2026, 1, 1),
                profile="",
            ),
            WatchEvent(
                platform="netflix",
                title="Inception",
                content_type="movie",
                series_name="Inception",
                watched_duration=timedelta(hours=2),
                total_duration=None,
                timestamp=datetime(2026, 1, 2),
                profile="",
            ),
        ]

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(tmp_path / "streamline.db"))
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", _parser)])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "fakesha256")

    setup.run_ingest_only()

    err = capsys.readouterr().err
    assert "TV shows" in err
    assert "movies" in err


# ── 4e: run_setup() with zero total events -> exit 1 ──────────────────────

def test_run_setup_exits_with_no_watch_events_message(monkeypatch, capsys, tmp_path):
    import config
    import recommender.setup as setup

    db_path = str(tmp_path / "streamline.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "TMDB_API_KEY", "fake-tmdb-key")
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [])])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "fakesha256")
    class _FakeLLM:
        provider = "anthropic"
    monkeypatch.setattr(setup, "create_client", lambda _provider=None: _FakeLLM())

    with pytest.raises(SystemExit) as exc_info:
        setup.run_setup()

    assert exc_info.value.code == 1
    assert "No watch events found" in capsys.readouterr().err


# ── 5c: Ordinary recommendation flow still works after provider zips removed

def test_load_context_works_with_no_configured_providers(monkeypatch, tmp_path):
    """After provider zips are removed, load_context returns cached index/profile."""
    import config
    import json
    from recommender import main as main_module

    index_path = tmp_path / "watch_index.json"
    index_path.write_text(json.dumps([{"tmdb_id": 1, "title": "succession", "content_type": "tv"}]))
    profile_path = tmp_path / "profile.txt"
    profile_path.write_text("taste profile")
    db_path = tmp_path / "streamline.db"

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": [], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(profile_path))
    monkeypatch.setattr(config, "TMDB_API_KEY", "tmdb")
    monkeypatch.setattr(config, "EVENT_DB_PATH", str(db_path))
    monkeypatch.setattr(main_module, "create_client", lambda _provider=None: object())

    ctx = main_module.load_context()

    assert ctx.events == []
    assert ctx.taste_profile == "taste profile"


def test_event_db_path_defaults_to_data_streamline_db():
    import config
    assert config.EVENT_DB_PATH.endswith("data/streamline.db")


def test_refresh_data_reingests_configured_exports(monkeypatch, capsys, tmp_path):
    """--refresh-data should parse current exports and persist the refreshed event set."""
    import config
    import recommender.setup as setup
    from recommender.event_store import init_db, load_events, replace_provider_events
    from datetime import datetime, timedelta
    from recommender.ingestion.base import WatchEvent

    db_path = str(tmp_path / "streamline.db")
    init_db(db_path)
    replace_provider_events(db_path, "netflix", [
        WatchEvent(platform="netflix", title="Succession S1E1", content_type="tv",
                   series_name="Succession", watched_duration=timedelta(hours=1),
                   total_duration=None, timestamp=datetime(2026, 1, 1), profile="user"),
    ], [{"path": "/export.zip", "sha256": "sha1"}], "sha1")

    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    # Provide a non-None path so the current zip loop WOULD call the parser (making pre-fix test fail)
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/netflix_export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "TMDB_API_KEY", "fake-tmdb-key")

    # Track that the current export is parsed during refresh.
    parser_called = False
    def _spy_parser(_path):
        nonlocal parser_called
        parser_called = True
        return [
            WatchEvent(
                platform="netflix",
                title="The Bear S1E1",
                content_type="tv",
                series_name="The Bear",
                watched_duration=timedelta(hours=1),
                total_duration=None,
                timestamp=datetime(2026, 2, 1),
                profile="user",
            ),
        ]
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", _spy_parser)])

    class _FakeLLM:
        provider = "anthropic"
    monkeypatch.setattr(setup, "create_client", lambda _provider=None: _FakeLLM())

    # Mock TMDB and downstream to avoid real API calls
    mock_tmdb = MagicMock()
    mock_tmdb.get_metadata.return_value = None
    monkeypatch.setattr(setup, "TmdbClient", lambda **_kw: mock_tmdb)

    index_path = tmp_path / "watch_index.json"
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrichments"))
    monkeypatch.setattr(config, "PROVIDERS_CACHE_DIR", str(tmp_path / "providers"))
    monkeypatch.setattr(config, "OVERRIDES_PATH", str(tmp_path / "overrides.json"))
    monkeypatch.setattr(setup, "enrich_batch", lambda *_a, **_kw: {})
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "freshsha")
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(tmp_path / "profile.txt"))

    # Run refresh_data - parser should be called and the refreshed event set should reach SQLite.
    try:
        setup.run_setup(refresh_data=True)
    except (SystemExit, Exception):
        pass  # Downstream build steps are not fully mocked here.

    refreshed = load_events(db_path, provider="netflix")
    assert parser_called, "Refresh-data should re-parse configured provider exports"
    assert [event.title for event in refreshed] == ["The Bear S1E1"]


def test_run_setup_zero_events_persists_imports_before_exit(monkeypatch, capsys, tmp_path):
    import config
    import recommender.setup as setup
    from recommender.event_store import get_import_info

    db_path = str(tmp_path / "streamline.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "TMDB_API_KEY", "fake-tmdb-key")
    monkeypatch.setattr(setup, "_PLATFORM_PARSERS", [("netflix", lambda _path: [])])
    monkeypatch.setattr(setup, "_compute_file_sha256", lambda _path: "fakesha256")

    class _FakeLLM:
        provider = "anthropic"
    monkeypatch.setattr(setup, "create_client", lambda _provider=None: _FakeLLM())

    with pytest.raises(SystemExit) as exc_info:
        setup.run_setup()

    assert exc_info.value.code == 1
    assert "No watch events found" in capsys.readouterr().err

    # Even though setup exited, zero-event import should be in SQLite
    info = get_import_info(db_path)
    assert "netflix" in info
    assert info["netflix"]["event_count"] == 0


def test_load_context_does_not_parse_zips(monkeypatch, tmp_path):
    """load_context should not call any provider parsers."""
    import config
    import json
    from recommender import main as main_module

    index_path = tmp_path / "watch_index.json"
    index_path.write_text(json.dumps([{"tmdb_id": 1, "title": "test", "content_type": "tv"}]))
    profile_path = tmp_path / "profile.txt"
    profile_path.write_text("taste profile")
    db_path = str(tmp_path / "streamline.db")

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(profile_path))
    monkeypatch.setattr(config, "TMDB_API_KEY", "tmdb")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(main_module, "create_client", lambda _provider=None: object())

    # Should not import or call any parser
    ctx = main_module.load_context()

    # events should be lazy (empty because no SQLite DB)
    assert ctx.events == []
    # The key assertion: no zip parsing happened (would have raised FileNotFoundError
    # for /tmp/export.zip if parsers were called)


def test_load_context_debug_log_does_not_force_events_load(monkeypatch, tmp_path):
    """Debug log should not access ctx.events (would force lazy load)."""
    import config
    import json
    from recommender import main as main_module

    index_path = tmp_path / "watch_index.json"
    index_path.write_text(json.dumps([{"tmdb_id": 1, "title": "test", "content_type": "tv"}]))
    profile_path = tmp_path / "profile.txt"
    profile_path.write_text("taste profile")
    db_path = str(tmp_path / "streamline.db")

    monkeypatch.setattr(config, "PLATFORM_PATHS", {"netflix": [], "prime": [], "apple_tv": []})
    monkeypatch.setattr(config, "MANUAL_TV_PATH", None)
    monkeypatch.setattr(config, "MANUAL_MOVIES_PATH", None)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index_path))
    monkeypatch.setattr(config, "TASTE_PROFILE_PATH", str(profile_path))
    monkeypatch.setattr(config, "TMDB_API_KEY", "tmdb")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)

    mock_llm = MagicMock()
    monkeypatch.setattr(main_module, "create_client", lambda _provider=None: mock_llm)

    ctx = main_module.load_context()
    # After load_context, _events_resolved should still be None (not loaded)
    assert ctx._events_resolved is None


def test_liked_writes_to_sqlite(tmp_path, monkeypatch):
    from recommender.user_store import init_db, load_ratings
    import recommender.user_store as us

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    monkeypatch.setattr(us, "resolve_rating_content_type", lambda *_args, **_kwargs: "tv")
    monkeypatch.setattr("sys.argv", ["recommend", "--liked", "Breaking Bad"])
    monkeypatch.setattr("config.WATCH_INDEX_PATH", str(tmp_path / "wi.json"))
    monkeypatch.setattr("config.TASTE_PROFILE_PATH", str(tmp_path / "tp.txt"))

    from recommender.main import main
    main()

    ratings = load_ratings(db)
    # --liked is a superseded spelling kept working; it stores the new value.
    assert any(r["title"] == "Breaking Bad" and r["rating"] == "more" for r in ratings)


def test_add_writes_to_sqlite(tmp_path, monkeypatch):
    from recommender.user_store import init_db, list_manual_archive

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    monkeypatch.setattr("sys.argv", ["recommend", "--add", "The Bear", "--type", "tv"])
    monkeypatch.setattr("config.WATCH_INDEX_PATH", str(tmp_path / "wi.json"))
    monkeypatch.setattr("config.TASTE_PROFILE_PATH", str(tmp_path / "tp.txt"))

    from recommender.main import main
    main()

    archive = list_manual_archive(db)
    assert any(a["title"] == "The Bear" for a in archive)


def test_cache_audit_reports_existing_cache_with_mismatched_title(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex

    cache_path = tmp_path / "tv" / "55063.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 55063,
        "name": "Man on the Moon: The Epic Journey of Apollo 11",
    }))
    index = WatchIndex(
        tmdb_ids={55063},
        tmdb_keys={("tv", 55063)},
        normalized_titles={("apollo 11", "tv")},
        entries=[{"tmdb_id": 55063, "title": "Apollo 11", "content_type": "tv"}],
    )

    setup._audit_cache_mismatches(index, str(tmp_path), audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "Apollo 11" in err
    assert "Man on the Moon" in err


def test_cache_audit_allows_exact_short_title_match(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex

    cache_path = tmp_path / "movie" / "11.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 11,
        "title": "Up",
        "release_date": "2009-05-28",
    }))
    index = WatchIndex(
        tmdb_ids={11},
        tmdb_keys={("movie", 11)},
        normalized_titles={("up", "movie")},
        entries=[{"tmdb_id": 11, "title": "Up", "content_type": "movie"}],
    )

    setup._audit_cache_mismatches(index, str(tmp_path), audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "possible wrong TMDB match" not in err
    assert "title mismatch" not in err


def test_resolve_tmdb_id_override_accepts_plausible_cached_match(tmp_path):
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "11.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({"id": 11, "title": "Up", "release_date": "2009-05-28"}))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    meta = setup._resolve_tmdb_id_override(tmdb, "Up", "movie", 11)

    assert meta is not None
    assert meta.title == "Up"


def test_resolve_tmdb_id_override_rejects_bogus_cached_match(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    # "Don" pinned to "America's Sweethearts" — the exact LLM-poisoning
    # failure mode documented in #51.
    cache_path = tmp_path / "movie" / "11467.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({"id": 11467, "title": "America's Sweethearts"}))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    meta = setup._resolve_tmdb_id_override(tmdb, "Don", "movie", 11467)

    assert meta is None
    assert "Rejecting override" in capsys.readouterr().err


def test_resolve_tmdb_id_override_accepts_match_via_original_title(tmp_path):
    """A Devanagari source title pinned to a tmdb_id whose localized title is
    English but whose original_title matches must not be rejected."""
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "12345.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 12345, "title": "Don", "original_title": "डॉन",
        "release_date": "2006-10-20",
    }))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    meta = setup._resolve_tmdb_id_override(tmdb, "डॉन", "movie", 12345)

    assert meta is not None
    assert meta.title == "Don"


def test_resolve_tmdb_id_override_accepts_match_via_corrected_search_title(tmp_path):
    """An override that supplies both a corrected "title" and a "tmdb_id"
    must validate against the corrected title too, not just the raw,
    noisy source title that the override exists to route around."""
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "21.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({"id": 21, "title": "21", "release_date": "2008-03-28"}))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    meta = setup._resolve_tmdb_id_override(
        tmdb, "21 REPACK", "movie", 21, search_title="21",
    )

    assert meta is not None
    assert meta.title == "21"


def test_resolve_tmdb_id_override_trust_bypasses_validation_for_abbreviations(tmp_path):
    """The old "force this ID" escape hatch: a deliberately abbreviated
    source title ("LOTR: Fellowship") that looks nothing like the real
    title by any string-similarity measure must still be accepted when the
    override explicitly opts out of validation via "trust": true."""
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "120.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 120, "title": "The Lord of the Rings: The Fellowship of the Ring",
        "release_date": "2001-12-19",
    }))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))

    # Without trust, this is correctly rejected -- confirms the escape
    # hatch is actually needed here, not a no-op.
    untrusted = setup._resolve_tmdb_id_override(tmdb, "LOTR: Fellowship", "movie", 120)
    assert untrusted is None

    trusted = setup._resolve_tmdb_id_override(tmdb, "LOTR: Fellowship", "movie", 120, trust=True)
    assert trusted is not None
    assert trusted.title == "The Lord of the Rings: The Fellowship of the Ring"


def test_resolve_tmdb_id_override_fetches_and_caches_when_uncached(tmp_path):
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    tmdb._fetch_details = lambda tmdb_id, ct: {"id": tmdb_id, "title": "Up", "release_date": "2009-05-28"}

    meta = setup._resolve_tmdb_id_override(tmdb, "Up", "movie", 11)

    assert meta is not None
    assert meta.title == "Up"
    assert (tmp_path / "movie" / "11.json").exists()


def test_resolve_tmdb_id_override_returns_none_on_fetch_failure(tmp_path, capsys):
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    def _boom(tmdb_id, ct):
        raise RuntimeError("network down")

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    tmdb._fetch_details = _boom

    meta = setup._resolve_tmdb_id_override(tmdb, "Up", "movie", 11)

    assert meta is None
    assert "fetch failed" in capsys.readouterr().err.lower()


def test_build_hints_map_manual_year():
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='manual', title='Honeyland', content_type='movie',
        series_name='Honeyland', watched_duration=timedelta(minutes=120),
        total_duration=timedelta(minutes=120), timestamp=datetime.now(),
        profile='', release_year_hint=2019,
    )
    hints_map = setup._build_hints_map([event])
    assert ('Honeyland', 'movie') in hints_map
    assert hints_map[('Honeyland', 'movie')].release_year == 2019


def test_build_hints_map_manual_no_year():
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='manual', title='Some Movie', content_type='movie',
        series_name='Some Movie', watched_duration=timedelta(minutes=120),
        total_duration=timedelta(minutes=120), timestamp=datetime.now(),
        profile='',
    )
    hints_map = setup._build_hints_map([event])
    assert ('Some Movie', 'movie') not in hints_map


def test_build_hints_map_apple_tv_runtime():
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='apple_tv', title='Test Movie', content_type='movie',
        series_name='Test Movie', watched_duration=timedelta(minutes=100),
        total_duration=timedelta(minutes=142), timestamp=datetime.now(),
        profile='testuser',
    )
    hints_map = setup._build_hints_map([event])
    hints = hints_map[('Test Movie', 'movie')]
    assert hints.runtime_minutes == 142
    assert hints.runtime_is_exact is True


def test_build_hints_map_language_hint():
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='netflix', title='डॉन', content_type='movie',
        series_name='डॉन', watched_duration=timedelta(minutes=120),
        total_duration=None, timestamp=datetime.now(),
        profile='', language_hint='hi',
    )
    hints_map = setup._build_hints_map([event])
    assert hints_map[('डॉन', 'movie')].language == 'hi'


def test_build_hints_map_manual_duration_not_used():
    """Manual default durations should not be passed as runtime hints."""
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='manual', title='Generic Movie', content_type='movie',
        series_name='Generic Movie', watched_duration=timedelta(minutes=120),
        total_duration=timedelta(minutes=120), timestamp=datetime.now(),
        profile='',
    )
    hints_map = setup._build_hints_map([event])
    # No year hint and manual platform -> no hints entry
    assert ('Generic Movie', 'movie') not in hints_map


def test_build_hints_map_disney_synthesized_duration_not_used():
    """Disney's synthesized 45-min default must not be used as a runtime
    hint -- it isn't a real measurement and would false-positive against
    every short episode (#51 Layer 5)."""
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    event = WatchEvent(
        platform='disney', title='Daddy Putdown', content_type='tv',
        series_name='Bluey: Shorts Season 1', watched_duration=timedelta(minutes=45),
        total_duration=timedelta(minutes=45), timestamp=datetime.now(),
        profile='',
    )
    hints_map = setup._build_hints_map([event])
    hints = hints_map.get(('Bluey: Shorts Season 1', 'tv'))
    assert hints is not None and hints.runtime_minutes is None


def test_build_hints_map_merges_complementary_hints_across_events():
    """A Netflix watch (inexact runtime only) and a later manual entry for
    the same title (release year only) must both contribute -- taking only
    the first event seen would lose whichever hint the other carried."""
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    netflix_event = WatchEvent(
        platform='netflix', title='Honeyland', content_type='movie',
        series_name='Honeyland', watched_duration=timedelta(minutes=61),
        total_duration=None, timestamp=datetime.now(), profile='',
    )
    manual_event = WatchEvent(
        platform='manual', title='Honeyland', content_type='movie',
        series_name='Honeyland', watched_duration=timedelta(minutes=120),
        total_duration=timedelta(minutes=120), timestamp=datetime.now(),
        profile='', release_year_hint=2019,
    )

    hints_map = setup._build_hints_map([netflix_event, manual_event])
    hints = hints_map[('Honeyland', 'movie')]
    assert hints.release_year == 2019
    assert hints.runtime_minutes == 61
    assert hints.runtime_is_exact is False


def test_build_hints_map_prefers_exact_runtime_over_inexact():
    """An apple_tv event's exact runtime must win over a netflix/prime
    event's rough watched-duration-derived runtime for the same title,
    regardless of which one is seen first."""
    from datetime import datetime, timedelta
    import recommender.setup as setup
    from recommender.ingestion.base import WatchEvent

    netflix_event = WatchEvent(
        platform='netflix', title='Dune', content_type='movie',
        series_name='Dune', watched_duration=timedelta(minutes=65),
        total_duration=None, timestamp=datetime.now(), profile='',
    )
    apple_tv_event = WatchEvent(
        platform='apple_tv', title='Dune', content_type='movie',
        series_name='Dune', watched_duration=timedelta(minutes=150),
        total_duration=timedelta(minutes=155), timestamp=datetime.now(), profile='',
    )

    hints_map = setup._build_hints_map([netflix_event, apple_tv_event])
    hints = hints_map[('Dune', 'movie')]
    assert hints.runtime_minutes == 155
    assert hints.runtime_is_exact is True


def test_audit_reports_year_mismatch(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex
    from recommender.tmdb_client import MatchHints

    cache_path = tmp_path / "movie" / "111.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 111, "title": "Iceland", "release_date": "1942-01-01",
        "runtime": 90, "vote_count": 50, "popularity": 5, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={111},
        tmdb_keys={("movie", 111)},
        normalized_titles={("iceland", "movie")},
        entries=[{"tmdb_id": 111, "title": "Iceland", "content_type": "movie"}],
    )
    hints_map = {("Iceland", "movie"): MatchHints(release_year=2016)}

    setup._audit_cache_mismatches(index, str(tmp_path), hints_map, audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "year mismatch" in err.lower() or "source year 2016" in err


def test_audit_reports_runtime_mismatch(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex
    from recommender.tmdb_client import MatchHints

    cache_path = tmp_path / "movie" / "555.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 555, "title": "Hum Tum", "release_date": "2004-05-28",
        "runtime": 80, "vote_count": 100, "popularity": 10, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={555},
        tmdb_keys={("movie", 555)},
        normalized_titles={("hum tum", "movie")},
        entries=[{"tmdb_id": 555, "title": "Hum Tum", "content_type": "movie"}],
    )
    hints_map = {("Hum Tum", "movie"): MatchHints(runtime_minutes=140, runtime_is_exact=True)}

    setup._audit_cache_mismatches(index, str(tmp_path), hints_map, audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "runtime" in err.lower() or "source 140min" in err


def test_audit_ignores_inexact_runtime_hint_from_partial_watch(tmp_path, capsys):
    """A 61-minute Netflix watch of a real 120-minute movie is a correct
    match stopped partway through, not a runtime mismatch -- the inexact
    watched-duration heuristic must not be compared against real runtime."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex
    from recommender.tmdb_client import MatchHints

    cache_path = tmp_path / "movie" / "42.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 42, "title": "Some Movie", "release_date": "2019-01-01",
        "runtime": 120, "vote_count": 100, "popularity": 10, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={42},
        tmdb_keys={("movie", 42)},
        normalized_titles={("some movie", "movie")},
        entries=[{"tmdb_id": 42, "title": "Some Movie", "content_type": "movie"}],
    )
    hints_map = {("Some Movie", "movie"): MatchHints(runtime_minutes=61, runtime_is_exact=False)}

    setup._audit_cache_mismatches(index, str(tmp_path), hints_map, audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "runtime" not in err.lower()


def test_audit_existing_title_mismatch_still_works(tmp_path, capsys):
    """Existing title mismatch audit continues to work."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex

    cache_path = tmp_path / "movie" / "700.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 700, "title": "The King", "release_date": "2019-10-11",
        "runtime": 140, "vote_count": 2000, "popularity": 50, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={700},
        tmdb_keys={("movie", 700)},
        normalized_titles={("kesari", "movie")},
        entries=[{"tmdb_id": 700, "title": "Kesari", "content_type": "movie"}],
    )

    setup._audit_cache_mismatches(index, str(tmp_path), audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "Kesari" in err
    assert "The King" in err


def test_titles_are_compatible_strips_diacritics():
    import recommender.setup as setup
    assert setup._titles_are_compatible("Cafe Society", "Café Society")


def test_titles_are_compatible_drops_leading_article():
    import recommender.setup as setup
    assert setup._titles_are_compatible("The Matrix", "Matrix")
    assert setup._titles_are_compatible("Matrix", "The Matrix")


def test_titles_are_compatible_normalizes_ampersand():
    import recommender.setup as setup
    assert setup._titles_are_compatible("Spy & Spy", "Spy and Spy")


def test_titles_are_compatible_rejects_distinct_sequels():
    """Neither direction of substring containment should pass -- these are
    different works with different tmdb_ids, not the same title with a
    trimmed subtitle. A prior version of this check accepted the shorter
    title being contained in the longer one in either direction."""
    import recommender.setup as setup
    assert not setup._titles_are_compatible("Avatar", "Avatar: The Way of Water")
    assert not setup._titles_are_compatible("Avatar: The Way of Water", "Avatar")
    assert not setup._titles_are_compatible("Dune", "Dune: Part Two")
    assert not setup._titles_are_compatible("Apollo 11", "Man on the Moon: The Epic Journey of Apollo 11")


def test_titles_are_compatible_high_similarity_cosmetic_variant():
    """A near-identical title (minor punctuation/spelling difference) that
    isn't an exact match after normalization should still be accepted."""
    import recommender.setup as setup
    assert setup._titles_are_compatible("Spider-Man: No Way Home", "Spider Man: No Way Home")


def test_titles_are_compatible_strips_general_punctuation():
    """Punctuation-glyph-only differences are the same title, not a
    cosmetic near-miss that should depend on the fuzzy-ratio threshold."""
    import recommender.setup as setup
    assert setup._titles_are_compatible("WALL-E", "WALL·E")  # hyphen vs middle dot
    assert setup._titles_are_compatible("'83", "83")
    assert setup._titles_are_compatible("Shank's", "Shank")


def test_titles_are_compatible_preserves_acronym_dots():
    """Blanket punctuation-stripping would collapse "I.T." (the 2016 film)
    and "It" (Stephen King's) to the same "it" -- distinct works, not a
    punctuation variant of one title. The dots in an acronym-style title
    are load-bearing and must survive normalization."""
    import recommender.setup as setup
    assert not setup._titles_are_compatible("It", "I.T.")
    assert setup._titles_are_compatible("I.T.", "I.T.")


def test_titles_are_compatible_still_rejects_unrelated():
    import recommender.setup as setup
    assert not setup._titles_are_compatible("Don", "America's Sweethearts")


def test_audit_high_confidence_real_bugs_section(tmp_path, capsys):
    """An entry failing both the title check AND the year check should be
    surfaced in a dedicated high-confidence section, not buried in noise."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex
    from recommender.tmdb_client import MatchHints

    cache_path = tmp_path / "movie" / "11467.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 11467, "title": "America's Sweethearts", "release_date": "2001-07-20",
        "runtime": 103, "vote_count": 2000, "popularity": 40, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={11467},
        tmdb_keys={("movie", 11467)},
        normalized_titles={("don", "movie")},
        entries=[{"tmdb_id": 11467, "title": "Don", "content_type": "movie"}],
    )
    hints_map = {("Don", "movie"): MatchHints(release_year=2006)}

    setup._audit_cache_mismatches(index, str(tmp_path), hints_map, audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "likely real bugs" in err.lower()
    assert "Don" in err
    assert "America's Sweethearts" in err


def test_audit_title_only_mismatch_not_flagged_as_high_confidence(tmp_path, capsys):
    """A title mismatch with no corroborating year/runtime signal should
    stay in the noisier 'title mismatches' section, not high-confidence."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex

    cache_path = tmp_path / "tv" / "55063.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 55063, "name": "Man on the Moon: The Epic Journey of Apollo 11",
    }))
    index = WatchIndex(
        tmdb_ids={55063},
        tmdb_keys={("tv", 55063)},
        normalized_titles={("apollo 11", "tv")},
        entries=[{"tmdb_id": 55063, "title": "Apollo 11", "content_type": "tv"}],
    )

    setup._audit_cache_mismatches(index, str(tmp_path), audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "likely real bugs" not in err.lower()


def test_audit_flags_same_title_severe_year_collision(tmp_path, capsys):
    """"Doctor Who" (2005) cached as the unrelated 1963 "Doctor Who" has an
    identical normalized title -- it never lands in title_mismatches, so it
    was previously invisible to the high-confidence section even though a
    42-year gap is an obvious wrong match, not a metadata quirk."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex
    from recommender.tmdb_client import MatchHints

    cache_path = tmp_path / "tv" / "57.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 57, "name": "Doctor Who", "first_air_date": "1963-11-23",
        "vote_count": 100, "popularity": 10, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={57},
        tmdb_keys={("tv", 57)},
        normalized_titles={("doctor who", "tv")},
        entries=[{"tmdb_id": 57, "title": "Doctor Who", "content_type": "tv"}],
    )
    hints_map = {("Doctor Who", "tv"): MatchHints(release_year=2005)}

    setup._audit_cache_mismatches(index, str(tmp_path), hints_map, audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "likely real bugs" in err.lower()
    assert "Doctor Who" in err
    assert "2005" in err


def test_audit_flags_severe_year_collision_from_parenthetical_title_year(tmp_path, capsys):
    """Same scenario as above, but with NO hints_map entry at all -- the
    disambiguating year only exists as "(2005)" in the raw indexed title.
    _titles_are_compatible strips parenthetical content before comparing,
    so without a fallback this year signal would be discarded before ever
    being checked, leaving the collision invisible."""
    import json
    import recommender.setup as setup
    from recommender.watch_index import WatchIndex

    cache_path = tmp_path / "tv" / "57.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({
        "id": 57, "name": "Doctor Who", "first_air_date": "1963-11-23",
        "vote_count": 100, "popularity": 10, "poster_path": "/p.jpg",
    }))
    index = WatchIndex(
        tmdb_ids={57},
        tmdb_keys={("tv", 57)},
        normalized_titles={("doctor who", "tv")},
        entries=[{"tmdb_id": 57, "title": "Doctor Who (2005)", "content_type": "tv"}],
    )

    setup._audit_cache_mismatches(index, str(tmp_path), audit_output_path=str(tmp_path / "audit.txt"))

    err = capsys.readouterr().err
    assert "likely real bugs" in err.lower()
    assert "Doctor Who (2005)" in err


def test_events_fallback_survives_a_history_only_database(tmp_path, monkeypatch):
    """Recording or opening query history creates the event database file.
    The export fallback keys off having no events, so installs that never
    ingested into SQLite still load their provider exports."""
    import config
    from recommender import history, main

    db_path = str(tmp_path / "streamline.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    monkeypatch.setattr(history, "LEGACY_HISTORY_PATH", tmp_path / "query_history.json")

    history.record("first search", [], "anthropic", "")
    assert Path(db_path).exists()

    from_exports = [make_rec("Placeholder")]
    with patch("recommender.setup.load_platform_events_from_exports",
               return_value=from_exports) as loader:
        assert main._events_loader_fallback() == from_exports
    loader.assert_called_once_with(fail_on_error=False)


def test_events_fallback_trusts_an_initialized_empty_event_store(tmp_path, monkeypatch):
    """Setup persists zero-event imports, so an initialized store that holds no
    events is authoritative. Re-parsing exports behind it would make the
    database advisory instead."""
    import config
    from recommender import main
    from recommender.event_store import init_db, replace_provider_events

    db_path = str(tmp_path / "streamline.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db_path)
    init_db(db_path)
    replace_provider_events(
        db_path, "netflix", [], [{"path": "/export.zip", "sha256": "sha"}], "snap",
    )

    with patch("recommender.setup.load_platform_events_from_exports") as loader:
        assert main._events_loader_fallback() == []
    loader.assert_not_called()


def _hint_event(platform, title, when):
    from datetime import timedelta
    from recommender.ingestion.base import WatchEvent
    return WatchEvent(
        platform=platform, title=title, content_type='movie', series_name=title,
        watched_duration=timedelta(minutes=30), total_duration=None,
        timestamp=when, profile='',
    )


def test_build_hints_map_records_earliest_watch_date():
    from datetime import datetime
    import recommender.setup as setup

    events = [
        _hint_event('prime', 'Shank', datetime(2019, 9, 2, 20, 0)),
        _hint_event('prime', 'Shank', datetime(2019, 8, 26, 21, 0)),
    ]
    hints = setup._build_hints_map(events)[('Shank', 'movie')]
    assert str(hints.first_watch_date) == '2019-08-26'


def test_build_hints_map_ignores_manual_synthetic_timestamp():
    from datetime import datetime
    import recommender.setup as setup

    events = [_hint_event('manual', 'Some Movie', datetime.now())]
    assert ('Some Movie', 'movie') not in setup._build_hints_map(events)


def test_build_hints_map_manual_does_not_move_first_watch_date():
    from datetime import datetime
    import recommender.setup as setup

    events = [
        _hint_event('manual', 'Both', datetime(2001, 1, 1)),
        _hint_event('netflix', 'Both', datetime(2022, 3, 4)),
    ]
    hints = setup._build_hints_map(events)[('Both', 'movie')]
    assert str(hints.first_watch_date) == '2022-03-04'


def test_manual_entry_is_not_rejected_for_release_after_synthetic_timestamp(tmp_path):
    """End to end: a manual-only title (timestamp = now) gets no first-watch
    hint, so a freshly released candidate is still matchable."""
    from datetime import datetime
    from unittest.mock import patch
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    hints = setup._build_hints_map([_hint_event('manual', 'New Film', datetime(2020, 1, 1))])
    assert ('New Film', 'movie') not in hints

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    cand = {"id": 9, "title": "New Film", "release_date": "2026-01-01", "poster_path": "/p"}
    with patch.object(tmdb, "_search_candidates", return_value=[cand]):
        assert tmdb._ranked_search("New Film", "movie", hints.get(('New Film', 'movie'))) == 9


def test_resolve_tmdb_id_override_accepts_edition_suffix(tmp_path):
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "168259.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({"id": 168259, "title": "Furious 7"}))

    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    meta = setup._resolve_tmdb_id_override(
        tmdb, "Furious 7 - Extended Edition", "movie", 168259,
    )
    assert meta is not None


def _override_with_cache_title(tmp_path, tmdb_id, cache_title, source_title):
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / f"{tmdb_id}.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({"id": tmdb_id, "title": cache_title}))
    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    return setup._resolve_tmdb_id_override(tmdb, source_title, "movie", tmdb_id)


def test_resolve_tmdb_id_override_edition_strip_does_not_accept_a_sequel(tmp_path):
    assert _override_with_cache_title(
        tmp_path, 4, "Scream 3", "Scream 2 - Extended Edition",
    ) is None
    assert _override_with_cache_title(
        tmp_path, 5, "Scream 2", "Scream 2 - Extended Edition",
    ) is not None


@pytest.mark.parametrize("source", [
    "Furious 7 - Director\u2019s Cut",
    "Furious 7 - Extended Edition (2015)",
    "Furious 7 - Extended",
    "Furious 7: Unrated",
    "Furious 7 Extended Edition",
    "Furious 7-Extended Edition",
    "Furious 7 \u2014 Extended Edition",
])
def test_resolve_tmdb_id_override_accepts_edition_variants(tmp_path, source):
    assert _override_with_cache_title(tmp_path, 168259, "Furious 7", source) is not None


def test_override_for_a_film_titled_the_final_cut_still_passes(tmp_path):
    assert _override_with_cache_title(tmp_path, 7, "The Final Cut", "The Final Cut") is not None
    assert _override_with_cache_title(
        tmp_path, 8, "Blade Runner: The Final Cut", "Blade Runner: The Final Cut",
    ) is not None


def test_resolve_tmdb_id_override_records_rejection(tmp_path, capsys):
    import json
    import recommender.setup as setup
    from recommender.tmdb_client import TmdbClient

    cache_path = tmp_path / "movie" / "11467.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(json.dumps({"id": 11467, "title": "America's Sweethearts"}))

    rejected: list[str] = []
    tmdb = TmdbClient(api_key="unused", cache_dir=str(tmp_path))
    assert setup._resolve_tmdb_id_override(
        tmdb, "Don", "movie", 11467, rejected=rejected,
    ) is None
    assert len(rejected) == 1
    assert "Don" in rejected[0] and "11467" in rejected[0]


def test_print_override_problems_lists_rejections_and_duplicates(capsys):
    import recommender.setup as setup

    setup._print_override_problems(
        ["'Don' -> tmdb_id 11467 (America's Sweethearts)"], ["Delhi Cops"],
    )
    out = capsys.readouterr().err
    assert "Don" in out and "America's Sweethearts" in out
    assert "Delhi Cops" in out


def test_print_override_problems_is_silent_when_clean(capsys):
    import recommender.setup as setup

    setup._print_override_problems([], [])
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_overrides_find_duplicate_keys(tmp_path):
    from recommender import overrides as ov

    p = tmp_path / "overrides.json"
    p.write_text('{"A": {"skip": true}, "B": {"title": "b"}, "A": {"title": "a"}}')
    assert ov.find_duplicate_keys(str(p)) == ["A"]
    # Load semantics unchanged: last one wins.
    assert ov.load(str(p))["A"] == {"title": "a"}


def test_overrides_find_duplicate_keys_handles_missing_and_bad_files(tmp_path):
    from recommender import overrides as ov

    assert ov.find_duplicate_keys(str(tmp_path / "nope.json")) == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert ov.find_duplicate_keys(str(bad)) == []


def test_build_hints_map_ignores_hbo_synthetic_timestamp():
    from datetime import datetime
    import recommender.setup as setup

    events = [_hint_event('hbo', 'Succession', datetime.now())]
    assert ('Succession', 'movie') not in setup._build_hints_map(events)


def test_build_hints_map_hbo_cannot_lower_real_first_watch_date():
    from datetime import datetime
    import recommender.setup as setup

    events = [
        _hint_event('hbo', 'Both', datetime(2001, 1, 1)),
        _hint_event('netflix', 'Both', datetime(2022, 3, 4)),
    ]
    hints = setup._build_hints_map(events)[('Both', 'movie')]
    assert str(hints.first_watch_date) == '2022-03-04'


def test_overrides_find_duplicate_keys_ignores_nested_duplicates(tmp_path):
    from recommender import overrides as ov

    p = tmp_path / "overrides.json"
    p.write_text('{"A": {"title": "x", "title": "y"}, "B": {"skip": true}}')
    assert ov.find_duplicate_keys(str(p)) == []


def _rematch_env(monkeypatch, tmp_path):
    from recommender import user_store
    import config
    db = str(tmp_path / "events.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(tmp_path / "watch_index.json"))
    user_store.init_db(db)
    return db, user_store


def _entry(title, ct, tmdb_id):
    return {"title": title, "content_type": ct, "tmdb_id": tmdb_id}


def _old_index(tmp_path, entries):
    import json
    path = tmp_path / "old_index.json"
    path.write_text(json.dumps(entries))
    return path


def _report(tmp_path, old_entries, new_entries):
    import recommender.setup as setup
    return setup._build_rematch_report(_old_index(tmp_path, old_entries), None, new_entries)


def _load_json(result):
    import json
    from pathlib import Path
    return json.loads(Path(result["path"]).read_text())


def test_rematch_reports_follow_and_rating_with_restorable_rows(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.follow_show(db, "Platonic", 278011, 2)
    user_store.mark_show_caught_up(db, 278011, 2, 5)
    user_store.rate_title(db, "Platonic", "tv", "more", tmdb_id=278011)

    result = _report(
        tmp_path,
        [_entry("Platonic", "tv", 278011), _entry("Same", "movie", 1)],
        [_entry("Platonic", "tv", 112211), _entry("Same", "movie", 1)],
    )
    setup._print_rematch_summary(result)

    err = capsys.readouterr().err
    assert "Platonic: tv/278011 -> tv/112211" in err and "followed" in err and "rated more" in err
    assert "Same" not in err
    data = _load_json(result)
    state = data["with_user_state"][0]["user_state"]
    assert state["title_ratings"][0]["rating"] == "more"
    follow = state["show_tracking"][0]
    assert (follow["tracking_from_season"], follow["caught_up_season"], follow["caught_up_episode"]) == (2, 2, 5)
    assert len(data["all_changes"]) == 1
    # Read-only: the follow is still on the old id.
    assert [r["tmdb_id"] for r in user_store.list_show_tracking(db)] == [278011]


def test_rematch_reports_dedup_merged_alias(monkeypatch, tmp_path):
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "Old Alias", "movie", "less", tmdb_id=77)
    result = _report(
        tmp_path,
        [_entry("Real Title", "movie", 5), _entry("Old Alias", "movie", 77)],
        [_entry("Real Title", "movie", 5)],
    )
    assert [c["old"]["tmdb_id"] for c in result["with_state"]] == [77]


def test_rematch_reports_title_collision_by_id(monkeypatch, tmp_path):
    """Breathe: /10 and /20 become /30 and /10; a title join sees both titles
    as still matched, an ID join sees /20 gone."""
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "Breathe", "movie", "more", tmdb_id=20)
    result = _report(
        tmp_path,
        [_entry("Breathe", "movie", 10), _entry("Breathe", "movie", 20)],
        [_entry("Breathe", "movie", 30), _entry("Breathe", "movie", 10)],
    )
    assert [c["old"]["tmdb_id"] for c in result["with_state"]] == [20]
    assert result["with_state"][0]["user_state"]["title_ratings"][0]["rating"] == "more"


def test_rematch_reports_type_mismatch_rating(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "21 Jump Street", "movie", "more", tmdb_id=1486)
    result = _report(
        tmp_path,
        [_entry("21 Jump Street", "tv", 1486)],
        [_entry("21 Jump Street", "movie", 64688)],
    )
    setup._print_rematch_summary(result)
    assert "type mismatch" in capsys.readouterr().err
    row = result["with_state"][0]["user_state"]["title_ratings"][0]
    assert row["match"] == "type mismatch"


def test_rematch_changes_without_state_only_in_full_list(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    result = _report(tmp_path, [_entry("Lonely", "movie", 5)], [_entry("Lonely", "movie", 0)])
    setup._print_rematch_summary(result)
    err = capsys.readouterr().err
    assert "1 TMDB matches" in err and "have user state" not in err
    data = _load_json(result)
    assert data["with_user_state"] == []
    assert data["all_changes"][0]["likely_new"][0]["tmdb_id"] is None


def test_rematch_unchanged_prints_and_writes_nothing(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    result = _report(tmp_path, [_entry("Same", "movie", 1)], [_entry("Same", "movie", 1)])
    setup._print_rematch_summary(result)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not list(tmp_path.glob("rematches_*.json"))


def test_rematch_no_previous_index_is_silent(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    backup, error = setup._snapshot_previous_index(str(tmp_path / "missing.json"), "20260101_000000")
    assert backup is None and error is None
    result = setup._build_rematch_report(backup, error, [_entry("A", "movie", 1)])
    setup._print_rematch_summary(result)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_rematch_unreadable_previous_index_prints_skip_line(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    result = setup._build_rematch_report(bad, None, [_entry("A", "movie", 1)])
    setup._print_rematch_summary(result)
    err = capsys.readouterr().err
    assert "Rematch check skipped: previous index unreadable" in err and "bad.json" in err


def test_rematch_state_read_failure_prints_all_gone_keys(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    def boom(_db):
        raise RuntimeError("db locked")
    monkeypatch.setattr(setup, "_read_user_state", boom)
    result = _report(tmp_path, [_entry("A", "tv", 1)], [_entry("A", "tv", 2)])
    setup._print_rematch_summary(result)
    err = capsys.readouterr().err
    assert "Could not read user state" in err and "A: tv/1 -> tv/2" in err
    assert _load_json(result)["user_state_check_failed"] == "db locked"


def test_rematch_failure_is_reported_not_raised(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    import config
    _rematch_env(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(tmp_path / "no_such_dir" / "watch_index.json"))
    result = _report(tmp_path, [_entry("A", "tv", 1)], [_entry("A", "tv", 2)])
    setup._print_rematch_summary(result)
    assert "Rematch check failed" in capsys.readouterr().err


def test_rematch_backup_is_created_and_json_exists_without_printing(monkeypatch, tmp_path):
    """The JSON is written by the build step, so a later setup failure before
    the end-of-setup summary cannot lose it."""
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    index = tmp_path / "watch_index.json"
    index.write_text('[{"title": "A", "content_type": "tv", "tmdb_id": 1}]')
    backup, error = setup._snapshot_previous_index(str(index), "20260101_000000")
    assert error is None and backup.name == "watch_index_20260101_000000.json"
    assert backup.read_text() == index.read_text()
    result = setup._build_rematch_report(backup, error, [_entry("A", "tv", 2)])
    assert list(tmp_path.glob("rematches_*.json")) and result["backup"] == str(backup)


def _entry_p(title, ct, tmdb_id, platforms):
    return {**_entry(title, ct, tmdb_id), "platforms": platforms, "last_watched": "2026-01-01"}


def test_rematch_flags_surviving_key_with_different_title_and_state(monkeypatch, tmp_path, capsys):
    """Breathe: /10 and /20 become /30 and /10. /20 is gone; /10 survives but
    now stands for a different watched title, and holds a rating and a follow."""
    import recommender.setup as setup
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "Breathe", "tv", "more", tmdb_id=10)
    user_store.follow_show(db, "Breathe", 10, 1)

    result = _report(
        tmp_path,
        [_entry_p("Breathe 2014", "tv", 10, ["netflix"]), _entry_p("Breathe 2018", "tv", 20, ["prime"])],
        [_entry_p("Breathe 2018", "tv", 10, ["prime"]), _entry_p("Breathe 2014", "tv", 30, ["netflix"])],
    )
    setup._print_rematch_summary(result)

    assert [c["old"]["tmdb_id"] for c in result["ambiguous"]] == [10]
    amb = result["ambiguous"][0]
    assert amb["old_titles"] != amb["new_titles"] and amb["old_platforms"] != amb["new_platforms"]
    assert set(amb["user_state"]) == {"title_ratings", "show_tracking"}
    assert "same ID, different watched title" in capsys.readouterr().err
    assert _load_json(result)["ambiguous"][0]["old"]["tmdb_id"] == 10


def test_rematch_does_not_flag_unchanged_surviving_key_with_state(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "Same", "tv", "more", tmdb_id=10)
    old = [_entry_p("Same", "tv", 10, ["netflix"])]
    new = [{**_entry_p("Same", "tv", 10, ["netflix"]), "last_watched": "2026-09-09"}]
    result = _report(tmp_path, old, new)
    setup._print_rematch_summary(result)
    captured = capsys.readouterr()
    assert result["ambiguous"] == [] and captured.err == ""


def test_rematch_reports_type_mismatch_even_when_other_key_is_indexed(monkeypatch, tmp_path):
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "Jump", "movie", "more", tmdb_id=1486)
    result = _report(
        tmp_path,
        [_entry("Jump", "tv", 1486)],
        [_entry("Jump", "movie", 1486), _entry("Jump", "movie", 64688)],
    )
    row = result["with_state"][0]["user_state"]["title_ratings"][0]
    assert row["match"] == "type mismatch (other type still in index)"


def test_rematch_flags_21_jump_street_split_with_movie_rows(monkeypatch, tmp_path):
    """Movie and series used to merge into tv/1486; now the movie is
    movie/64688 and tv/1486 survives. The movie/1486 rating and manual entry
    must still be reported."""
    db, user_store = _rematch_env(monkeypatch, tmp_path)
    user_store.rate_title(db, "21 Jump Street", "movie", "more", tmdb_id=1486)
    user_store.add_to_archive(db, "21 Jump Street", "movie", tmdb_id=1486)

    result = _report(
        tmp_path,
        [_entry_p("21 Jump Street", "tv", 1486, ["netflix", "manual"])],
        [_entry_p("21 Jump Street", "movie", 64688, ["manual"]),
         _entry_p("21 Jump Street", "tv", 1486, ["netflix"])],
    )
    assert [c["old"]["tmdb_id"] for c in result["ambiguous"]] == [1486]
    state = result["ambiguous"][0]["user_state"]
    assert state["title_ratings"][0]["match"] == "type mismatch"
    assert "manual_archive_entries" in state


def test_rematch_state_read_failure_lists_ambiguous_candidates(monkeypatch, tmp_path, capsys):
    import recommender.setup as setup
    _rematch_env(monkeypatch, tmp_path)
    def boom(_db):
        raise RuntimeError("db locked")
    monkeypatch.setattr(setup, "_read_user_state", boom)
    result = _report(
        tmp_path,
        [_entry_p("A", "tv", 1, ["netflix"])],
        [_entry_p("A", "tv", 1, ["prime"])],
    )
    setup._print_rematch_summary(result)
    err = capsys.readouterr().err
    assert "Could not read user state" in err and "tv/1:" in err


def test_settings_save_writes_only_changes_to_config_local(tmp_path, monkeypatch):
    raw_cfg = {"provider": "anthropic", "default_top_n": 3}
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)
    local_path = config_path.with_name("config.local.yaml")
    local_path.write_text(yaml.safe_dump({"platform_paths": {"netflix": "data/netflix/export.zip"}}))
    base_before = config_path.read_text()

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg, default_top_n="7"))

    assert post_response.status_code == 302
    # config.yaml is tracked in git, so the Settings page must never rewrite it.
    assert config_path.read_text() == base_before
    local_cfg = yaml.safe_load(local_path.read_text())
    assert local_cfg["platform_paths"] == {"netflix": "data/netflix/export.zip"}
    assert local_cfg["default_top_n"] == 7
    assert "provider" not in local_cfg  # unchanged from config.yaml, so not copied

    # Setting it back to config.yaml's value removes the override.
    client.post("/settings", data=_settings_form_data(web, raw_cfg, default_top_n="3"))
    assert "default_top_n" not in yaml.safe_load(local_path.read_text())


def test_settings_save_lands_in_the_app_home_and_survives_a_restart(tmp_path, monkeypatch):
    """The Settings page saves into STREAMLINE_HOME, and a fresh process reads it back."""
    import config

    home = (tmp_path / "home").resolve()
    (home / "data").mkdir(parents=True)
    # The home holds the library, so the old-layout guard stays quiet.
    (home / "data" / "streamline.db").write_text("")
    raw_cfg = {"provider": "anthropic", "default_top_n": 3}
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)
    monkeypatch.setattr(config, "LOCAL_CONFIG_PATH", home / "config.local.yaml")

    post_response = client.post("/settings", data=_settings_form_data(web, raw_cfg, default_top_n="7"))
    assert post_response.status_code == 302

    out = subprocess.run(
        [sys.executable, "-c", "import config; print(config.DEFAULT_TOP_N)"],
        cwd=Path(config.__file__).parent,
        env={**os.environ, "STREAMLINE_HOME": str(home)},
        capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "7"


def test_settings_save_clears_custom_api_key_env_set_in_config_local(tmp_path, monkeypatch):
    raw_cfg = {"provider": "openai", "models": {"openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1"}}}
    client, config_path, web = _settings_test_client(tmp_path, monkeypatch, raw_cfg)
    config_path.with_name("config.local.yaml").write_text(
        yaml.safe_dump({"models": {"openai": {"api_key_env": "MY_KEY"}}}))
    effective = _saved_settings(config_path)

    post_response = client.post(
        "/settings",
        data=_settings_form_data(web, effective, openai_api_key_env=""),
    )

    assert post_response.status_code == 302
    assert _saved_settings(config_path)["models"]["openai"]["api_key_env"] == "OPENAI_API_KEY"
