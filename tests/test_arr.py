"""Send to Radarr / Sonarr: the client, the watchlist route, and the Settings test."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from recommender import arr, web
from recommender.web import app


def _response(status=200, body=None):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = body if body is not None else {}
    return resp


def _radarr():
    return arr.ArrClient("Radarr", "http://radarr:7878/", "key")


class TestArrClient:
    def test_adds_movie_monitored_and_searching(self):
        calls = []

        def fake(method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if url.endswith("/movie") and method == "GET":
                return _response(body=[])
            if url.endswith("/rootfolder"):
                return _response(body=[{"path": "/movies"}])
            if url.endswith("/qualityprofile"):
                return _response(body=[{"id": 4, "name": "HD-1080p"}])
            return _response(201, {})

        with patch("recommender.arr.requests.request", side_effect=fake):
            result = _radarr().add_movie("Heat", 949, "", "")
        assert result == arr.ArrResult(already_there=False, open_url="http://radarr:7878/movie/949")
        method, _url, body = calls[-1]
        assert method == "POST"
        assert body["tmdbId"] == 949 and body["rootFolderPath"] == "/movies" and body["qualityProfileId"] == 4
        assert body["monitored"] is True and body["addOptions"] == {"searchForMovie": True}

    def test_movie_already_in_radarr_is_not_added_again(self):
        with patch("recommender.arr.requests.request", return_value=_response(body=[{"id": 1}])) as req:
            result = _radarr().add_movie("Heat", 949, "", "")
        assert result.already_there is True
        assert req.call_count == 1

    def test_chosen_profile_missing_from_service_is_an_error(self):
        def fake(method, url, **kw):
            if url.endswith("/rootfolder"):
                return _response(body=[{"path": "/movies"}])
            if url.endswith("/qualityprofile"):
                return _response(body=[{"id": 4, "name": "HD-1080p"}])
            return _response(body=[])

        with patch("recommender.arr.requests.request", side_effect=fake):
            with pytest.raises(arr.ArrError, match="Quality profile Ultra-HD is not in Radarr"):
                _radarr().add_movie("Heat", 949, "", "Ultra-HD")

    def test_rejected_key_names_the_fix(self):
        with patch("recommender.arr.requests.request", return_value=_response(401)):
            with pytest.raises(arr.ArrError, match="rejected the API key"):
                _radarr().status()

    def test_unreachable_service_names_the_address(self):
        with patch("recommender.arr.requests.request", side_effect=requests.ConnectionError()):
            with pytest.raises(arr.ArrError, match="Could not reach http://radarr:7878"):
                _radarr().status()

    def test_refused_add_shows_the_services_reason(self):
        with patch("recommender.arr.requests.request",
                   return_value=_response(400, [{"errorMessage": "Path is not writable"}])):
            with pytest.raises(arr.ArrError, match="Path is not writable"):
                _radarr().status()

    def test_adds_series_every_season_and_searches(self):
        client = arr.ArrClient("Sonarr", "http://sonarr:8989", "key")
        calls = []

        def fake(method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if url.endswith("/series") and method == "GET":
                return _response(body=[])
            if url.endswith("/series/lookup"):
                return _response(body=[{"title": "Severance", "tvdbId": 371980, "titleSlug": "severance"}])
            if url.endswith("/rootfolder"):
                return _response(body=[{"path": "/tv"}])
            if url.endswith("/qualityprofile"):
                return _response(body=[{"id": 2, "name": "Any"}])
            return _response(201, {})

        with patch("recommender.arr.requests.request", side_effect=fake):
            result = client.add_series("Severance", 371980, "", "")
        assert result.open_url == "http://sonarr:8989/series/severance"
        body = calls[-1][2]
        assert body["rootFolderPath"] == "/tv" and body["monitored"] is True
        assert body["addOptions"] == {"monitor": "all", "searchForMissingEpisodes": True}

    def test_series_already_in_sonarr(self):
        client = arr.ArrClient("Sonarr", "http://sonarr:8989", "key")
        with patch("recommender.arr.requests.request",
                   return_value=_response(body=[{"tvdbId": 371980, "titleSlug": "severance"}])):
            result = client.add_series("Severance", 371980, "", "")
        assert result.already_there is True


@pytest.fixture
def client(tmp_path, monkeypatch):
    from recommender.user_store import init_db, save_title

    db = str(tmp_path / "test.db")
    init_db(db)
    save_title(db, "Heat", "movie", tmdb_id=949)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.RADARR_URL", "http://radarr:7878")
    monkeypatch.setattr("config.RADARR_API_KEY", "key")
    monkeypatch.setattr("config.SONARR_URL", "")
    monkeypatch.setattr("config.SONARR_API_KEY", "")
    monkeypatch.setattr(web, "_get_context", MagicMock(side_effect=RuntimeError("no setup")))
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret"
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["csrf_token"] = "t"
        yield c


def _send(client, **extra):
    return client.post("/watchlist/send", data={
        "_csrf_token": "t", "card_id": "wl-item-1", "title": "Heat",
        "content_type": "movie", "tmdb_id": "949", **extra,
    })


class TestWatchlistSend:
    def test_sent_card_says_so_and_links_to_radarr(self, client):
        with patch.object(arr.ArrClient, "add_movie",
                          return_value=arr.ArrResult(False, "http://radarr:7878/movie/949")):
            html = _send(client).get_data(as_text=True)
        assert 'id="wl-item-1"' in html
        assert "Sent to Radarr. Searching now." in html
        assert 'href="http://radarr:7878/movie/949"' in html
        assert "Send to Radarr" not in html

    def test_already_there_card(self, client):
        with patch.object(arr.ArrClient, "add_movie",
                          return_value=arr.ArrResult(True, "http://radarr:7878/movie/949")):
            html = _send(client).get_data(as_text=True)
        assert "Already in Radarr." in html

    def test_error_card_keeps_a_retry_button(self, client):
        with patch.object(arr.ArrClient, "add_movie", side_effect=arr.ArrError("Radarr refused it: boom")):
            html = _send(client).get_data(as_text=True)
        assert "Radarr refused it: boom" in html
        assert "Try again" in html

    def test_title_not_on_the_watchlist_is_refused(self, client):
        html = _send(client, content_type="tv", tmdb_id="1").get_data(as_text=True)
        assert html == "Not on the watchlist"

    def test_watchlist_page_shows_button_only_for_configured_service(self, client):
        html = client.get("/watchlist").get_data(as_text=True)
        assert "Send to Radarr" in html
        assert "Send to Sonarr" not in html


class TestSettingsArr:
    def test_test_connection_fills_the_pickers(self, client):
        with patch.object(arr.ArrClient, "status", return_value={"version": "5.2"}), \
             patch.object(arr.ArrClient, "root_folders", return_value=[{"path": "/movies"}]), \
             patch.object(arr.ArrClient, "quality_profiles", return_value=[{"id": 1, "name": "Any"}]):
            html = client.post("/settings/arr/test", data={"_csrf_token": "t", "service": "radarr"}).get_data(as_text=True)
        assert "Connected. Radarr 5.2, 1 root folders, 1 quality profiles." in html
        assert '<option value="/movies">' in html and '<option value="Any">' in html

    def test_test_connection_without_keys_says_where_to_add_them(self, client):
        html = client.post("/settings/arr/test", data={"_csrf_token": "t", "service": "sonarr"}).get_data(as_text=True)
        assert "Save the address and API key under Keys first." in html

    def test_save_writes_the_choices_to_local_config(self, client, tmp_path, monkeypatch):
        local = tmp_path / "config.local.yaml"
        monkeypatch.setattr("config.LOCAL_CONFIG_PATH", str(local))
        monkeypatch.setattr(web, "_reload_app_config", lambda: True)
        resp = client.post("/settings/arr", data={
            "_csrf_token": "t", "radarr_root_folder": "/movies", "radarr_quality_profile": "Any",
            "sonarr_root_folder": "", "sonarr_quality_profile": "",
        })
        assert resp.status_code == 302
        import yaml
        saved = yaml.safe_load(local.read_text())
        assert saved["arr"]["radarr"] == {"root_folder": "/movies", "quality_profile": "Any"}
