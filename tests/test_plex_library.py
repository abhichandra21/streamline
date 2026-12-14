"""Plex in the where-to-watch line: the library read, its cache, and the cards."""
import json
from unittest.mock import MagicMock

import pytest

import config
from recommender import plex, web
from recommender.event_store import init_db, load_events
from recommender.user_store import init_db as init_user_db, save_title
from recommender.web import app


class FakeSession:
    """Answers the two library calls from canned listings: no network."""

    def __init__(self, friendly_name="Metroplex"):
        self.paths: list[str] = []
        self.friendly_name = friendly_name

    def get(self, url, headers=None, params=None, timeout=None):
        path = url.removeprefix("http://plex:32400")
        self.paths.append(path)
        body = {
            "/": {"friendlyName": self.friendly_name},
            "/library/sections": {"Directory": [
                {"key": "1", "type": "movie"},
                {"key": "2", "type": "show"},
                {"key": "3", "type": "artist"},
            ]},
            "/library/sections/1/all": {"Metadata": [
                {"Guid": [{"id": "imdb://tt1"}, {"id": "tmdb://101"}]},
                {"Guid": [{"id": "imdb://tt2"}]},
            ]},
            "/library/sections/2/all": {"Metadata": [{"Guid": [{"id": "tmdb://202"}]}]},
        }[path]
        response = MagicMock()
        response.json.return_value = {"MediaContainer": body}
        return response


def test_library_tmdb_ids_splits_movies_and_shows_and_skips_the_rest():
    session = FakeSession()
    client = plex.PlexClient("http://plex:32400", "token", session=session)

    ids = client.library_tmdb_ids()

    assert ids == {"movie": {101}, "tv": {202}}
    assert "/library/sections/3/all" not in session.paths


def test_server_name_is_the_friendly_name():
    client = plex.PlexClient("http://plex:32400", "token", session=FakeSession("Metroplex"))

    assert client.server_name() == "Metroplex"


@pytest.mark.parametrize("friendly_name", [None, "", "  "])
def test_server_name_falls_back_to_plex(friendly_name):
    client = plex.PlexClient("http://plex:32400", "token", session=FakeSession(friendly_name))

    assert client.server_name() == "Plex"


class FakeLibraryClient:
    def __init__(self, name="Metroplex"):
        self.calls = 0
        self.fail = False
        self.name = name

    def server_name(self):
        return self.name

    def library_tmdb_ids(self):
        self.calls += 1
        if self.fail:
            raise plex.PlexError("down")
        return {"movie": {101}, "tv": {202}}


@pytest.fixture
def library(monkeypatch):
    fake = FakeLibraryClient()
    clock = [1000.0]
    monkeypatch.setattr(web, "_get_plex_client", lambda: fake)
    monkeypatch.setattr(web.time, "monotonic", lambda: clock[0])
    web._clear_plex_library()
    yield fake, clock
    web._clear_plex_library()


def test_the_library_is_fetched_once_inside_ten_minutes_and_again_after(library):
    fake, clock = library

    web._plex_library_ids()
    clock[0] += 599
    web._plex_library_ids()
    assert fake.calls == 1

    clock[0] += 2
    web._plex_library_ids()
    assert fake.calls == 2


def test_after_a_failed_fetch_it_waits_a_minute_before_trying_again(library):
    fake, clock = library
    fake.fail = True

    assert web._plex_library_ids() is None
    clock[0] += 59
    web._plex_library_ids()
    assert fake.calls == 1

    clock[0] += 2
    web._plex_library_ids()
    assert fake.calls == 2


def test_a_failed_refetch_keeps_the_last_good_set(library):
    fake, clock = library
    web._plex_library_ids()
    fake.fail = True
    clock[0] += 601

    assert web._plex_library_ids() == {"movie": {101}, "tv": {202}}
    assert fake.calls == 2


def test_the_server_name_goes_first_and_leaves_three_services(library):
    assert web._with_plex(["A", "B", "C", "D"], 101, "movie") == ["Metroplex", "A", "B", "C"]
    assert web._with_plex(["A"], 101, "tv") == ["A"]
    assert web._with_plex(["A"], None, "movie") == ["A"]


def test_tmdbs_own_plex_service_stays_a_separate_entry(library):
    assert web._with_plex(["Plex", "Netflix"], 101, "movie") == ["Metroplex", "Plex", "Netflix"]


def test_a_server_without_a_name_is_labelled_plex(library, monkeypatch):
    fake, _ = library
    fake.name = "Plex"

    assert web._with_plex(["Plex", "Netflix"], 101, "movie") == ["Plex", "Netflix"]
    assert web._with_plex(["Netflix"], 101, "movie") == ["Plex", "Netflix"]


def test_a_renamed_server_shows_its_new_name_after_the_refresh(library):
    fake, clock = library
    web._plex_library_ids()
    assert web._with_plex(["Netflix"], 101, "movie") == ["Metroplex", "Netflix"]

    fake.name = "Metroplex 2"
    clock[0] += 599
    assert web._with_plex(["Netflix"], 101, "movie") == ["Metroplex", "Netflix"]

    clock[0] += 2
    web._plex_library_ids()
    assert web._with_plex(["Netflix"], 101, "movie") == ["Metroplex 2", "Netflix"]


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "streamline.db")
    init_db(path)
    init_user_db(path)
    monkeypatch.setattr(config, "EVENT_DB_PATH", path)
    monkeypatch.setattr(config, "FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    monkeypatch.setattr(config, "PLEX_WEBHOOK_TOKEN", "secret")
    monkeypatch.setattr(config, "PLEX_URL", "")
    monkeypatch.setattr(config, "PLEX_TOKEN", "")
    monkeypatch.delenv("STREAMLINE_PASSWORD", raising=False)
    save_title(path, "Alpha Film", "movie", tmdb_id=101)
    save_title(path, "Beta Film", "movie", tmdb_id=303)
    return path


@pytest.fixture
def client(db, monkeypatch):
    ctx = MagicMock()
    ctx.tmdb_client.get_cached_by_id.return_value = None
    monkeypatch.setattr(web, "_get_context", lambda: ctx)
    monkeypatch.setattr(web, "_plex_client", None)
    # Routes set this flag for the test's database; restore it for later test files.
    monkeypatch.setattr(web, "_user_store_ready", False)
    web._clear_plex_library()
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret"
    client = app.test_client()
    client.ctx = ctx
    yield client
    web._clear_plex_library()


def _cards(client) -> dict[str, str]:
    """Each watchlist card's HTML, by title, whatever order the cards render in."""
    html = client.get("/watchlist").get_data(as_text=True)
    parts = html.split('<h3 class="wl-title">')[1:]
    return {part.split("<", 1)[0]: part for part in parts}


def _with_cached_metadata(client, monkeypatch):
    meta = MagicMock(rating=7.0, rating_source="tmdb", genres=["Drama"])
    tmdb = client.ctx.tmdb_client
    tmdb.get_cached_by_id.return_value = meta
    tmdb._load_cache.return_value = {}
    tmdb.get_watch_providers.return_value = ["Netflix", "Plex"]
    monkeypatch.setattr(web, "attach_imdb_ratings", lambda *args, **kwargs: None)
    monkeypatch.setattr(web, "_get_poster_url", lambda *args, **kwargs: None)


def test_watchlist_shows_the_server_name_first_for_a_title_in_the_library_only(client, monkeypatch):
    monkeypatch.setattr(web, "_get_plex_client", lambda: FakeLibraryClient())

    cards = _cards(client)

    assert "Metroplex" in cards["Alpha Film"]
    assert "Metroplex" not in cards["Beta Film"]


def test_a_title_with_cached_metadata_shows_the_server_name_before_its_services(client, monkeypatch):
    _with_cached_metadata(client, monkeypatch)
    monkeypatch.setattr(web, "_get_plex_client", lambda: FakeLibraryClient())

    cards = _cards(client)

    assert "Metroplex  ·  Netflix  ·  Plex" in cards["Alpha Film"]
    assert "Metroplex" not in cards["Beta Film"]
    assert "Netflix  ·  Plex" in cards["Beta Film"]


@pytest.mark.parametrize("cached", [False, True])
def test_without_plex_set_up_no_call_is_made_and_no_card_shows_the_label(client, monkeypatch, cached):
    called = []
    monkeypatch.setattr(plex.PlexClient, "library_tmdb_ids", lambda self: called.append(1))
    monkeypatch.setattr(plex.PlexClient, "server_name", lambda self: called.append(1))
    if cached:
        _with_cached_metadata(client, monkeypatch)

    cards = _cards(client)

    assert called == []
    assert set(cards) == {"Alpha Film", "Beta Film"}
    assert all("Metroplex" not in card for card in cards.values())


def test_library_new_clears_the_remembered_set_and_saves_no_play(client, db, library):
    fake, _ = library
    web._plex_library_ids()
    assert fake.calls == 1

    response = client.post(
        "/plex/webhook?token=secret", data={"payload": json.dumps({"event": "library.new"})},
        content_type="multipart/form-data")

    assert response.status_code == 200
    assert load_events(db, provider="plex") == []
    web._plex_library_ids()
    assert fake.calls == 2
