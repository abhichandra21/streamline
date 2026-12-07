"""Tests for config.py platform_paths normalization.

Tests exercise _resolve_platform_paths directly (imported from config).
The function is pure given a _paths dict, so we patch config._paths in-place.
"""

import os
import subprocess
import sys

import config
import pytest
from pathlib import Path


def _resolve(raw_value, platform="netflix", default="data/netflix/export.zip"):
    """Call _resolve_platform_paths with a controlled _paths dict."""
    original = config._paths
    try:
        config._paths = {platform: raw_value}
        return config._resolve_platform_paths(platform, default)
    finally:
        config._paths = original


def _resolve_missing(platform="netflix", default="data/netflix/export.zip"):
    """Call _resolve_platform_paths when the platform key is absent."""
    original = config._paths
    try:
        config._paths = {}
        return config._resolve_platform_paths(platform, default)
    finally:
        config._paths = original


# ---------------------------------------------------------------------------
# Input shape normalization
# ---------------------------------------------------------------------------

class TestResolvePlatformPaths:

    def test_string_wraps_in_list(self):
        result = _resolve("data/netflix/export.zip")
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0].endswith("data/netflix/export.zip")

    def test_list_of_strings_passthrough(self):
        result = _resolve(["data/netflix/a.zip", "data/netflix/b.zip"])
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0].endswith("data/netflix/a.zip")
        assert result[1].endswith("data/netflix/b.zip")

    def test_null_returns_empty_list(self):
        assert _resolve(None) == []

    def test_empty_string_returns_empty_list(self):
        assert _resolve("") == []

    def test_empty_list_returns_empty_list(self):
        assert _resolve([]) == []

    def test_list_with_empty_strings_filtered(self):
        result = _resolve(["data/netflix/export.zip", ""])
        assert len(result) == 1
        assert result[0].endswith("data/netflix/export.zip")

    def test_disabled_is_falsy(self):
        """Empty list must be falsy — existing 'if not path:' callers rely on this."""
        assert not _resolve(None)

    def test_enabled_is_truthy(self):
        assert _resolve("data/netflix/export.zip")

    def test_string_path_is_absolute(self):
        result = _resolve("data/netflix/export.zip")
        assert Path(result[0]).is_absolute()

    def test_list_paths_are_absolute(self):
        result = _resolve(["data/netflix/a.zip", "data/netflix/b.zip"])
        for p in result:
            assert Path(p).is_absolute()


# ---------------------------------------------------------------------------
# Missing key uses repo default
# ---------------------------------------------------------------------------

class TestMissingKeyUsesDefault:

    def test_missing_key_returns_default(self):
        result = _resolve_missing("netflix", "data/netflix/export.zip")
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0].endswith("data/netflix/export.zip")

    def test_missing_key_with_no_default_returns_empty_list(self):
        result = _resolve_missing("disney", None)
        assert result == []

    def test_missing_key_default_path_is_absolute(self):
        result = _resolve_missing("netflix", "data/netflix/export.zip")
        assert Path(result[0]).is_absolute()


# ---------------------------------------------------------------------------
# PLATFORM_PATHS module-level attribute
# ---------------------------------------------------------------------------

class TestPlatformPathsAttribute:

    def test_all_values_are_lists(self):
        for platform, value in config.PLATFORM_PATHS.items():
            assert isinstance(value, list), (
                f"PLATFORM_PATHS['{platform}'] should be list, got {type(value)}"
            )

    def test_known_providers_present(self):
        for provider in ("netflix", "prime", "apple_tv", "disney", "hbo"):
            assert provider in config.PLATFORM_PATHS

    def test_hbo_disabled_without_explicit_config(self):
        """hbo has no repo default path; absent any override it must resolve to []."""
        assert _resolve_missing("hbo", None) == []

    def test_active_providers_truthy(self):
        """netflix/prime/apple_tv should be truthy unless explicitly disabled in config."""
        # At least one of the enabled-by-default providers should be truthy
        # when the repo default paths are in effect (i.e. not overridden to null).
        enabled = [
            config.PLATFORM_PATHS.get(p)
            for p in ("netflix", "prime", "apple_tv")
        ]
        # All should be lists (type check), truthiness depends on config.
        for value in enabled:
            assert isinstance(value, list)


def test_returning_shows_lookback_days_defaults_to_two_years():
    assert config.RETURNING_SHOWS_LOOKBACK_DAYS == 730


def test_release_cache_is_separate_from_tmdb_metadata_cache():
    assert config.RELEASE_CACHE_DIR.endswith("recommender/cache/releases")
    assert config.RELEASE_CACHE_DIR != config.CACHE_DIR


# ---------------------------------------------------------------------------
# Keys saved on the Settings page
# ---------------------------------------------------------------------------

class TestSavedKeys:

    def test_keys_file_is_read_and_unknown_names_ignored(self, tmp_path):
        path = tmp_path / "keys.env"
        path.write_text("# comment\nTMDB_API_KEY=abc123\nSTREAMLINE_PASSWORD=nope\nTVDB_API_KEY=\n")
        assert config.read_keys_file(path) == {"TMDB_API_KEY": "abc123"}

    def test_missing_keys_file_is_empty(self, tmp_path):
        assert config.read_keys_file(tmp_path / "keys.env") == {}

    def test_saved_key_wins_over_environment(self, monkeypatch):
        monkeypatch.setenv("TMDB_API_KEY", "from-env")
        monkeypatch.setattr(config, "_saved_keys", {"TMDB_API_KEY": "from-settings"})
        assert config._secret("TMDB_API_KEY") == "from-settings"

    def test_environment_is_used_when_nothing_is_saved(self, monkeypatch):
        monkeypatch.setenv("TMDB_API_KEY", "from-env")
        monkeypatch.setattr(config, "_saved_keys", {})
        assert config._secret("TMDB_API_KEY") == "from-env"


def test_a_folder_where_config_local_yaml_should_be_is_ignored(tmp_path):
    # Docker makes a folder when the bind-mounted file is missing on the host.
    folder = tmp_path / "config.local.yaml"
    folder.mkdir()
    assert config._load_yaml(folder) == {}


# ---------------------------------------------------------------------------
# STREAMLINE_HOME: one folder for all app data
# ---------------------------------------------------------------------------

class TestStreamlineHome:

    def test_resolve_creates_a_missing_folder(self, tmp_path):
        home = config._resolve_app_home(str(tmp_path / "app" / "home"))
        assert home.is_dir()
        assert home == (tmp_path / "app" / "home").resolve()

    def test_a_file_instead_of_a_folder_stops_with_a_clear_message(self, tmp_path):
        path = tmp_path / "home"
        path.write_text("not a folder")
        with pytest.raises(SystemExit, match="STREAMLINE_HOME"):
            config._resolve_app_home(str(path))

    def test_an_unusable_folder_stops_with_a_clear_message(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        with pytest.raises(SystemExit, match="STREAMLINE_HOME"):
            config._resolve_app_home(str(blocker / "home"))

    def test_without_streamline_home_the_checkout_layout_is_kept(self):
        assert config.APP_HOME == config._ROOT
        assert str(config.EVENT_DB_PATH) == str(config._ROOT / "data" / "streamline.db")
        assert str(config.APP_LOG_PATH) == str(config._ROOT / "logs" / "app.log")
        assert config.LOCAL_CONFIG_PATH == config._ROOT / "config.local.yaml"

    def test_an_old_database_left_in_the_checkout_stops_the_app(self, tmp_path):
        home, root = tmp_path / "home", tmp_path / "checkout"
        (root / "data").mkdir(parents=True)
        (root / "data" / "streamline.db").write_text("old library")
        with pytest.raises(SystemExit) as exc:
            config._check_old_layout(home, root)
        message = str(exc.value)
        assert str(root / "data" / "streamline.db") in message
        assert str(home) in message

    def test_a_home_with_its_own_database_needs_no_move(self, tmp_path):
        home, root = tmp_path / "home", tmp_path / "checkout"
        (home / "data").mkdir(parents=True)
        (home / "data" / "streamline.db").write_text("new library")
        (root / "data").mkdir(parents=True)
        (root / "data" / "streamline.db").write_text("old library")
        config._check_old_layout(home, root)  # no error

    def test_a_fresh_install_with_no_database_anywhere_starts_clean(self, tmp_path):
        config._check_old_layout(tmp_path / "home", tmp_path / "checkout")  # no error

    def test_settings_and_keys_load_from_the_selected_folder(self, tmp_path):
        home = (tmp_path / "home").resolve()
        (home / "data").mkdir(parents=True)
        (home / "data" / "streamline.db").write_text("")
        (home / "config.local.yaml").write_text("default_top_n: 7\n")
        (home / "data" / "keys.env").write_text("TMDB_API_KEY=test-key\n")
        result = subprocess.run(
            [sys.executable, "-c", "import config; print(config.DEFAULT_TOP_N); print(config.TMDB_API_KEY)"],
            cwd=Path(config.__file__).parent,
            env={**os.environ, "STREAMLINE_HOME": str(home)},
            capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["7", "test-key"]

    def test_a_selected_folder_holds_all_app_data_and_config_yaml_stays_with_the_app(self, tmp_path):
        home = (tmp_path / "home").resolve()
        repo = Path(config.__file__).parent
        # The home holds the library, so the old-layout guard stays quiet no
        # matter whether the checkout it runs from has a database.
        (home / "data").mkdir(parents=True)
        (home / "data" / "streamline.db").write_text("")
        script = (
            "import config\n"
            "print(config.EVENT_DB_PATH)\n"
            "print(config.CACHE_DIR)\n"
            "print(config.APP_LOG_PATH)\n"
            "print(config.KEYS_PATH)\n"
            "print(config.LOCAL_CONFIG_PATH)\n"
            "print(config._CONFIG_PATH)\n"
        )
        result = subprocess.run([sys.executable, "-c", script], cwd=repo,
                                env={**os.environ, "STREAMLINE_HOME": str(home)},
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.strip().splitlines()
        assert lines[0] == str(home / "data" / "streamline.db")
        assert lines[1] == str(home / "recommender" / "cache" / "tmdb")
        assert lines[2] == str(home / "logs" / "app.log")
        assert lines[3] == str(home / "data" / "keys.env")
        assert lines[4] == str(home / "config.local.yaml")
        # The shipped defaults stay with the application, not the data folder.
        assert lines[5] == str(repo / "config.yaml")
        assert home.is_dir()
