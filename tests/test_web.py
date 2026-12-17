"""Tests for the web UI contract: jobs, progressive enhancement, settings/rebuild separation."""

import time
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

import pytest
import yaml

from recommender import web
from recommender.jobs import Job, JobRegistry
from recommender.web import app


@pytest.fixture
def client():
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret"
    with app.test_client() as c:
        # Establish a session so CSRF token is available
        with c.session_transaction() as sess:
            sess["csrf_token"] = "test-csrf-token"
        yield c


@pytest.fixture(autouse=True)
def reset_reload_state():
    web._config_reload_pending = False
    yield
    web._config_reload_pending = False


def _csrf_form(**kwargs):
    """Return form data dict with CSRF token included."""
    return {"_csrf_token": "test-csrf-token", **kwargs}


def _csrf_headers():
    return {"X-CSRF-Token": "test-csrf-token"}


def _show_sections():
    return {
        "ready_now": [{
            "tmdb_id": 10,
            "title": "Ready Show",
            "season_number": 3,
            "available_episode_count": 2,
            "latest_aired_episode": 4,
            "next_air_date": None,
            "next_episode_number": None,
            "poster_path": "/ready.jpg",
        }],
        "coming_soon": [],
        "might_be_back": [{
            "tmdb_id": 20,
            "title": "Returning Show",
            "season_number": 2,
            "air_date": "2026-10-01",
            "poster_path": "/returning.jpg",
            "reason": "A new season was announced",
        }],
        "finished": [],
    }


# ── Job registry tests ────────────────────────────────────────────────────────

class TestJobRegistry:
    def test_successful_job(self):
        registry = JobRegistry()
        job_id = registry.submit(lambda: "result", label="test")
        # Wait for completion
        for _ in range(50):
            job = registry.get(job_id)
            if job and job.status in ("done", "error"):
                break
            time.sleep(0.05)
        job = registry.get(job_id)
        assert job.status == "done"
        assert job.result == "result"
        assert job.duration_seconds is not None

    def test_failed_job_surfaces_error(self):
        registry = JobRegistry()
        job_id = registry.submit(lambda: 1 / 0, label="fail-test")
        for _ in range(50):
            job = registry.get(job_id)
            if job and job.status in ("done", "error"):
                break
            time.sleep(0.05)
        job = registry.get(job_id)
        assert job.status == "error"
        assert "division by zero" in job.error
        assert job.finished_at is not None

    def test_system_exit_surfaces_as_error(self):
        def exit_job():
            raise SystemExit(1)

        registry = JobRegistry()
        job_id = registry.submit(exit_job, label="exit-test")
        for _ in range(50):
            job = registry.get(job_id)
            if job and job.status in ("done", "error"):
                break
            time.sleep(0.05)
        job = registry.get(job_id)
        assert job.status == "error"
        assert "exited with status 1" in job.error

    def test_unknown_job_returns_none(self):
        registry = JobRegistry()
        assert registry.get("nonexistent") is None


class TestYourShows:
    def test_page_renders_cached_sections_without_starting_fresh_refresh(self, client, monkeypatch):
        archive = [{"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)
        monkeypatch.setattr(web, "_shows_job_id", None)

        response = client.get("/shows")

        assert response.status_code == 200
        assert b"On Deck" in response.data
        assert b"Ready Show" in response.data
        assert b"Returning Show" in response.data
        assert b"Mark caught up" in response.data
        assert b"Follow" in response.data
        assert b'href="/shows"' in response.data

    def test_page_reuses_one_running_refresh_job(self, client, monkeypatch):
        archive = [{"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: True)
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb-key")
        monkeypatch.setattr(web, "_shows_job_id", None)
        mock_registry = MagicMock()
        mock_registry.submit.return_value = "shows-job"
        mock_registry.get.return_value = MagicMock(status="running")
        monkeypatch.setattr(web, "job_registry", mock_registry)

        first = client.get("/shows")
        second = client.get("/shows")

        assert first.status_code == 200
        assert second.status_code == 200
        mock_registry.submit.assert_called_once()
        assert b"Checking your shows" in second.data

    def test_page_renders_announced_season_and_quiet_caught_up_state(self, client, monkeypatch):
        sections = _show_sections()
        sections["coming_soon"] = [{
            "tmdb_id": 40,
            "title": "Announced Show",
            "season_number": 3,
            "next_air_date": "2026-10-12",
            "next_episode_number": None,
            "poster_path": None,
        }]
        sections["caught_up"] = [{
            "tmdb_id": 50,
            "title": "Caught Up Show",
            "poster_path": None,
        }]
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], sections))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)

        response = client.get("/shows")

        # Season-level, with no episode number invented for it.
        assert b"S3" in response.data
        assert b"S3ENone" not in response.data
        assert b"Caught Up Show" in response.data
        assert b"Caught up" in response.data

    def test_completed_job_is_not_replaced_after_cache_becomes_fresh(self, monkeypatch):
        archive = [{"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"}]
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb-key")
        monkeypatch.setattr(web, "_shows_job_id", "completed-job")
        refresh_due = MagicMock(side_effect=[True, False])
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", refresh_due)
        mock_registry = MagicMock()
        mock_registry.get.return_value = MagicMock(status="done")
        monkeypatch.setattr(web, "job_registry", mock_registry)

        job_id = web._ensure_show_refresh(archive, [])

        assert job_id is None
        mock_registry.submit.assert_not_called()

    def test_follow_derives_title_and_season_from_cached_candidate(self, client, monkeypatch):
        archive = [{"tmdb_id": 20, "title": "Returning Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        response = client.post("/shows/follow", data=_csrf_form(
            tmdb_id="20", title="Untrusted", tracking_from_season="99",
        ))

        assert response.status_code == 303
        follow.assert_called_once_with(
            web.config.EVENT_DB_PATH, "Returning Show", 20, tracking_from_season=2,
        )

    def test_watched_show_can_be_followed_without_a_release_signal(self, client, monkeypatch):
        """The Lynley case: nothing announced, so no card, so no other way in."""
        archive = [{
            "tmdb_id": 274479,
            "title": "A Place of Hiding-Lynley S1",
            "content_type": "tv",
        }]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "load_snapshot", lambda _dir, _id: {
            "title": "Lynley", "seasons": [{"season_number": 1}],
        })
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        response = client.post("/shows/follow-title", data=_csrf_form(
            tmdb_id="274479", title="Untrusted", tracking_from_season="99",
        ))

        assert response.status_code == 303
        assert "/title/274479" in response.headers["Location"]
        # TMDB's name, not the messy archive title that gets stored and displayed.
        follow.assert_called_once_with(
            web.config.EVENT_DB_PATH, "Lynley", 274479, tracking_from_season=2,
        )

    def test_following_from_the_title_page_will_not_overwrite_existing_tracking(
        self, client, monkeypatch,
    ):
        archive = [{"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"}]
        tracking = [{"tmdb_id": 10, "title": "Ready Show", "state": "ignored"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, tracking, _show_sections()))
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        response = client.post("/shows/follow-title", data=_csrf_form(tmdb_id="10"))

        assert response.status_code == 409
        follow.assert_not_called()

    def test_following_from_the_title_page_refuses_movies_and_unwatched_shows(
        self, client, monkeypatch,
    ):
        archive = [{"tmdb_id": 60, "title": "A Movie", "content_type": "movie"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        movie = client.post("/shows/follow-title", data=_csrf_form(tmdb_id="60"))
        unwatched = client.post("/shows/follow-title", data=_csrf_form(tmdb_id="70"))

        assert movie.status_code == 404
        assert unwatched.status_code == 404
        follow.assert_not_called()

    def test_following_from_the_title_page_needs_a_cached_season_to_start_from(
        self, client, monkeypatch,
    ):
        archive = [{"tmdb_id": 80, "title": "Uncached Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "load_snapshot", lambda _dir, _id: None)
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        response = client.post("/shows/follow-title", data=_csrf_form(tmdb_id="80"))

        assert response.status_code == 404
        follow.assert_not_called()

    def test_ignore_candidate_prevents_future_suggestions(self, client, monkeypatch):
        archive = [{"tmdb_id": 20, "title": "Returning Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        ignore = MagicMock()
        monkeypatch.setattr(web.user_store, "ignore_show", ignore)

        response = client.post("/shows/ignore", data=_csrf_form(tmdb_id="20"))

        assert response.status_code == 303
        ignore.assert_called_once_with(
            web.config.EVENT_DB_PATH,
            "Returning Show",
            20,
            tracking_from_season=2,
        )

    def test_mark_caught_up_uses_latest_aired_episode_from_cache(self, client, monkeypatch):
        archive = [{"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        mark = MagicMock()
        monkeypatch.setattr(web.user_store, "mark_show_caught_up", mark)

        response = client.post("/shows/caught-up", data=_csrf_form(
            tmdb_id="10", season_number="99", episode_number="99",
        ))

        assert response.status_code == 303
        mark.assert_called_once_with(web.config.EVENT_DB_PATH, 10, 3, 4)

    def test_unfollow_derives_title_from_durable_tracking_row(self, client, monkeypatch):
        tracking = [{"tmdb_id": 10, "title": "Ready Show", "state": "following"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], tracking, _show_sections()))
        unfollow = MagicMock()
        monkeypatch.setattr(web.user_store, "ignore_show", unfollow)

        response = client.post("/shows/unfollow", data=_csrf_form(tmdb_id="10"))

        assert response.status_code == 303
        unfollow.assert_called_once_with(web.config.EVENT_DB_PATH, "Ready Show", 10)

    def test_ignored_show_can_be_manually_followed_again(self, client, monkeypatch):
        sections = _show_sections()
        sections["ignored"] = [{
            "tmdb_id": 30,
            "title": "Ignored Show",
            "season_number": 4,
            "poster_path": None,
        }]
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], sections))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)
        follow = MagicMock()
        monkeypatch.setattr(web.user_store, "follow_show", follow)

        page = client.get("/shows")
        response = client.post("/shows/refollow", data=_csrf_form(tmdb_id="30"))

        assert b"Follow again" in page.data
        assert response.status_code == 303
        follow.assert_called_once_with(
            web.config.EVENT_DB_PATH, "Ignored Show", 30, tracking_from_season=4,
        )


class TestYourShowsInPlaceActions:
    """Actions swap the acted-on row in place so the page never moves."""

    def _client(self, client, monkeypatch, sections=None):
        sections = sections or _show_sections()
        archive = [
            {"tmdb_id": 10, "title": "Ready Show", "content_type": "tv"},
            {"tmdb_id": 20, "title": "Returning Show", "content_type": "tv"},
        ]
        tracking = [{"tmdb_id": 10, "title": "Ready Show", "state": "following"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, tracking, sections))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)
        return sections

    def test_sections_are_ordered_by_how_much_they_need_from_you(self, client, monkeypatch):
        self._client(client, monkeypatch)

        body = client.get("/shows").get_data(as_text=True)

        assert body.index("Ready now") < body.index("Worth following?") < body.index("Coming soon")

    def test_state_bar_reports_totals_before_any_scrolling(self, client, monkeypatch):
        self._client(client, monkeypatch)

        body = client.get("/shows").get_data(as_text=True)

        assert 'id="shows-tally"' in body
        assert "<strong>1</strong> ready" in body
        assert "<strong>1</strong> decision" in body
        # Stated once, in the state bar, not repeated in the section heading.
        assert body.count('id="count-ready"') == 0

    def test_htmx_follow_removes_the_row_rather_than_settling_it(self, client, monkeypatch):
        self._client(client, monkeypatch)
        monkeypatch.setattr(web.user_store, "follow_show", MagicMock())

        response = client.post(
            "/shows/follow",
            data=_csrf_form(tmdb_id="20"),
            headers={"HX-Request": "true"},
        )
        body = response.get_data(as_text=True)

        assert response.status_code == 200
        # No replacement row comes back, so HTMX drops the target and the
        # list closes up. Only the counters return.
        assert "<article" not in body
        assert "Returning Show" not in body
        assert 'id="count-decisions"' in body

    def test_htmx_ignore_also_removes_the_row(self, client, monkeypatch):
        self._client(client, monkeypatch)
        monkeypatch.setattr(web.user_store, "ignore_show", MagicMock())

        body = client.post(
            "/shows/ignore",
            data=_csrf_form(tmdb_id="20"),
            headers={"HX-Request": "true"},
        ).get_data(as_text=True)

        assert "<article" not in body
        assert 'hx-swap-oob="true"' in body

    def test_rows_fade_before_they_are_removed(self, client, monkeypatch):
        self._client(client, monkeypatch)

        body = client.get("/shows").get_data(as_text=True)

        assert 'hx-swap="outerHTML swap:340ms"' in body

    def test_action_resends_counts_out_of_band(self, client, monkeypatch):
        self._client(client, monkeypatch)
        monkeypatch.setattr(web.user_store, "follow_show", MagicMock())

        body = client.post(
            "/shows/follow",
            data=_csrf_form(tmdb_id="20"),
            headers={"HX-Request": "true"},
        ).get_data(as_text=True)

        # The queue counter and the state bar. Ready now no longer carries its
        # own count, since the state bar already states it.
        assert body.count('hx-swap-oob="true"') == 2
        assert 'id="count-decisions"' in body
        assert 'id="shows-tally"' in body

    def test_plain_post_still_redirects_for_the_no_javascript_path(self, client, monkeypatch):
        self._client(client, monkeypatch)
        monkeypatch.setattr(web.user_store, "follow_show", MagicMock())

        response = client.post("/shows/follow", data=_csrf_form(tmdb_id="20"))

        assert response.status_code == 303

    def test_coming_soon_is_dated_and_undated_shows_sort_last(self, client, monkeypatch):
        sections = _show_sections()
        sections["coming_soon"] = [
            {"tmdb_id": 41, "title": "Later Show", "season_number": 2,
             "next_air_date": "2026-11-02", "next_episode_number": 1, "poster_path": None},
            {"tmdb_id": 42, "title": "Undated Show", "season_number": 4,
             "next_air_date": None, "next_episode_number": None, "poster_path": None},
            {"tmdb_id": 40, "title": "Sooner Show", "season_number": 5,
             "next_air_date": "2026-09-24", "next_episode_number": 1, "poster_path": None},
        ]
        self._client(client, monkeypatch, sections)

        body = client.get("/shows").get_data(as_text=True)

        assert body.index("Sooner Show") < body.index("Later Show") < body.index("Undated Show")

    def test_empty_decision_queue_collapses_to_one_line(self, client, monkeypatch):
        sections = _show_sections()
        sections["might_be_back"] = []
        self._client(client, monkeypatch, sections)

        body = client.get("/shows").get_data(as_text=True)

        assert "shows-decisions-clear" in body
        assert '<div class="shows-decisions-list">' not in body


class TestWatchlistDecisionFacts:
    """The two facts that let a saved title be rejected quickly."""

    @pytest.mark.parametrize("content_type,raw,label,minutes", [
        ("movie", {"runtime": 109}, "109 min", 109),
        ("movie", {"runtime": 0}, "", 0),
        ("movie", {}, "", 0),
        ("tv", {"number_of_seasons": 1, "number_of_episodes": 8,
                "episode_run_time": [45]}, "1 season · 8 episodes", 360),
        ("tv", {"number_of_seasons": 5, "number_of_episodes": 62,
                "episode_run_time": [30]}, "5 seasons · 62 episodes", 1860),
        ("tv", {}, "", 0),
    ])
    def test_length_of(self, content_type, raw, label, minutes):
        assert web._length_of(content_type, raw) == (label, minutes)

    def test_series_without_runtime_falls_back_to_an_estimate(self):
        """A missing episode_run_time must not make a series look free."""
        label, minutes = web._length_of("tv", {
            "number_of_seasons": 2, "number_of_episodes": 10,
        })
        assert label == "2 seasons · 10 episodes"
        assert minutes == 450

    @pytest.mark.parametrize("days_ago,expected", [
        (0, "saved today"),
        (1, "saved yesterday"),
        (3, "saved 3 days ago"),
        (14, "saved 2 weeks ago"),
        (200, "saved 6 months ago"),
        (900, "saved 2 years ago"),
    ])
    def test_waiting_label(self, days_ago, expected):
        saved = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        label, days = web._waiting_label(saved)
        assert label == expected
        assert days == days_ago

    @pytest.mark.parametrize("value", ["", None, "not-a-date"])
    def test_waiting_label_tolerates_bad_input(self, value):
        assert web._waiting_label(value) == ("", 0)


class TestHumanDates:
    """Prose gets readable dates; the calendar column keeps ISO."""

    @pytest.mark.parametrize("value,expected", [
        ("2026-01-14", "14 Jan 2026"),
        ("2026-12-04T00:00:00", "4 Dec 2026"),
        ("", ""),
        (None, ""),
        ("not-a-date", "not-a-date"),
    ])
    def test_human_date(self, value, expected):
        assert web._human_date(value) == expected

    def test_calendar_column_stays_iso_for_alignment(self, client, monkeypatch):
        sections = _show_sections()
        sections["coming_soon"] = [{
            "tmdb_id": 40, "title": "Dated Show", "season_number": 5,
            "next_air_date": "2026-09-24", "next_episode_number": 1, "poster_path": None,
        }]
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], sections))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)

        body = client.get("/shows").get_data(as_text=True)

        assert '<span class="soon-date mono">2026-09-24</span>' in body

    def test_decision_reason_uses_a_readable_date(self, client, monkeypatch):
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)

        body = client.get("/shows").get_data(as_text=True)

        assert "1 Oct 2026" in body
        assert "2026-10-01" not in body


class TestComingSoonGroupingAndSort:
    """Dated shows form a sortable calendar; undated ones are grouped apart."""

    def _sections(self, dated=3, undated=0):
        sections = _show_sections()
        sections["coming_soon"] = [
            {"tmdb_id": 400 + i, "title": f"Dated {i}", "season_number": 2,
             "next_air_date": f"2026-1{i}-05", "next_episode_number": 1, "poster_path": None}
            for i in range(1, dated + 1)
        ] + [
            {"tmdb_id": 500 + i, "title": f"Undated {i}", "season_number": 3,
             "next_air_date": None, "next_episode_number": None, "poster_path": None}
            for i in range(1, undated + 1)
        ]
        return sections

    def _install(self, monkeypatch, sections):
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], sections))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)

    def test_split_puts_undated_in_its_own_group(self):
        rows = [
            {"title": "B", "next_air_date": "2026-10-02"},
            {"title": "A", "next_air_date": None},
            {"title": "C", "next_air_date": "2026-09-24"},
        ]
        dated, undated = web._split_coming_soon(rows, "soonest")
        assert [r["title"] for r in dated] == ["C", "B"]
        assert [r["title"] for r in undated] == ["A"]

    def test_latest_sort_reverses_only_the_dated_shows(self):
        rows = [
            {"title": "B", "next_air_date": "2026-10-02"},
            {"title": "C", "next_air_date": "2026-09-24"},
            {"title": "A", "next_air_date": None},
        ]
        dated, undated = web._split_coming_soon(rows, "latest")
        assert [r["title"] for r in dated] == ["B", "C"]
        assert [r["title"] for r in undated] == ["A"]

    def test_soonest_sort_uses_the_release_moment_when_known(self):
        rows = [
            # Listed Oct 21, but out at 8 PM Central on Oct 20.
            {"title": "Apple", "next_air_date": "2026-10-21", "next_released_at": "2026-10-20T20:00:00-05:00"},
            {"title": "Untimed", "next_air_date": "2026-10-20"},
            {"title": "Broadcast", "next_air_date": "2026-10-20", "next_released_at": "2026-10-20T22:00:00-05:00"},
        ]
        dated, _ = web._split_coming_soon(rows, "soonest")
        assert [r["title"] for r in dated] == ["Untimed", "Apple", "Broadcast"]

    def test_undated_shows_sort_by_title_for_a_stable_order(self):
        rows = [{"title": "zeta", "next_air_date": None}, {"title": "Alpha", "next_air_date": None}]
        _, undated = web._split_coming_soon(rows, "soonest")
        assert [r["title"] for r in undated] == ["Alpha", "zeta"]

    def test_unknown_sort_value_falls_back_to_soonest(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=2))

        body = client.get("/shows?soon=sideways").get_data(as_text=True)

        assert body.index("Dated 1") < body.index("Dated 2")
        assert "Soonest first" in body

    def test_sort_control_offers_the_other_direction(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=2))

        soonest = client.get("/shows?soon=soonest").get_data(as_text=True)
        latest = client.get("/shows?soon=latest").get_data(as_text=True)

        assert "soon=latest" in soonest
        assert "soon=soonest" in latest
        assert latest.index("Dated 2") < latest.index("Dated 1")

    def test_sort_control_is_hidden_when_there_is_nothing_to_reorder(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=1, undated=4))

        body = client.get("/shows").get_data(as_text=True)

        assert 'class="soon-sort mono"' not in body

    def test_undated_group_shows_five_and_collapses_the_rest(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=1, undated=8))

        body = client.get("/shows").get_data(as_text=True)

        assert "No date announced" in body
        assert "Show 3 more" in body
        rest = body[body.index("Show 3 more"):]
        # "Show fewer" comes after the folded rows, at the bottom of the list.
        assert rest.index("Undated") < rest.index('class="more-list-fewer')
        assert body.count("Undated") >= 8

    def test_small_undated_group_needs_no_expander(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=1, undated=3))

        body = client.get("/shows").get_data(as_text=True)

        assert "No date announced" in body
        assert '<details class="soon-undated-rest">' not in body

    def test_undated_group_is_absent_when_every_show_has_a_date(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=3))

        body = client.get("/shows").get_data(as_text=True)

        assert "No date announced" not in body

    def test_partial_route_returns_only_the_section(self, client, monkeypatch):
        self._install(monkeypatch, self._sections(dated=2, undated=1))

        body = client.get("/shows/coming-soon?soon=latest").get_data(as_text=True)

        assert "shows-section--soon" in body
        assert "Ready now" not in body
        assert body.index("Dated 2") < body.index("Dated 1")


class TestYourShowsRefreshProgress:
    def test_running_refresh_renders_a_determinate_bar(self, client, monkeypatch):
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], _show_sections()))
        job = MagicMock(status="running", progress=(4, 12))
        registry = MagicMock()
        registry.get.return_value = job
        monkeypatch.setattr(web, "job_registry", registry)

        body = client.get("/shows/jobs/some-job/poll").get_data(as_text=True)

        assert "Checking 4 of 12" in body
        assert 'aria-valuenow="4"' in body
        assert 'aria-valuemax="12"' in body
        assert "width: 33.3%" in body

    def test_refresh_without_a_count_falls_back_to_an_indeterminate_bar(self, client, monkeypatch):
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], _show_sections()))
        job = MagicMock(status="running", progress=None)
        registry = MagicMock()
        registry.get.return_value = job
        monkeypatch.setattr(web, "job_registry", registry)

        body = client.get("/shows/jobs/some-job/poll").get_data(as_text=True)

        assert "Checking your shows" in body
        assert "shows-progress-fill--indeterminate" in body

    @pytest.mark.parametrize("value", [None, (1,), "4/12", (4, 0), ("a", "b"), MagicMock()])
    def test_unusable_progress_values_are_ignored(self, value):
        assert web._normalize_progress(value) is None

    def test_progress_is_clamped_to_the_reported_total(self):
        assert web._normalize_progress((99, 12)) == (12, 12)

    def test_refresh_job_reports_progress_onto_the_job(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(web, "TmdbClient", MagicMock())
        monkeypatch.setattr(
            web.show_tracker,
            "refresh_release_cache",
            lambda *a, progress=None, **kw: (progress(3, 7), captured.update(done=True))[1],
        )
        job = Job(id="j", label="refresh", status="running", started_at=0.0)

        web._run_show_refresh([], [], job=job)

        assert job.progress == (3, 7)


class TestDeferredConfigReload:
    @patch("recommender.web.importlib.reload")
    @patch("recommender.web.job_registry.running_jobs")
    def test_reload_defers_while_jobs_running(self, mock_running_jobs, mock_reload):
        mock_running_jobs.return_value = [MagicMock(label="rebuilding taste profile")]

        applied = web._reload_app_config()

        assert applied is False
        assert web._config_reload_pending is True
        mock_reload.assert_not_called()

    @patch("recommender.web.importlib.reload")
    @patch("recommender.web.job_registry.running_jobs")
    def test_deferred_reload_applies_after_jobs_finish(self, mock_running_jobs, mock_reload):
        web._config_reload_pending = True
        mock_running_jobs.return_value = []

        web._maybe_apply_deferred_reload()

        mock_reload.assert_called_once_with(web.config)
        assert web._config_reload_pending is False


class TestStatusObservability:
    def test_build_context_does_not_parse_zips(self, tmp_path, monkeypatch):
        """_build_context should not call any zip parsers; events come from the DB lazily."""
        index_path = tmp_path / "watch_index.json"
        profile_path = tmp_path / "profile.txt"
        index_path.write_text("[]")
        profile_path.write_text("taste profile")

        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(index_path))
        monkeypatch.setattr(web.config, "TASTE_PROFILE_PATH", str(profile_path))
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb")
        monkeypatch.setattr(web.config, "CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setattr(web.config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrich"))
        monkeypatch.setattr(web.config, "PROVIDERS_CACHE_DIR", str(tmp_path / "providers"))
        monkeypatch.setattr(web.config, "WATCH_REGION", "US")
        monkeypatch.setattr(web.config, "STREAMING_PLATFORMS", [])
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "events.db"))

        monkeypatch.setattr(web.wi, "load", lambda _path: MagicMock(entries=[]))
        monkeypatch.setattr(web, "TmdbClient", lambda **_kwargs: object())
        monkeypatch.setattr(web, "create_client", lambda: object())
        monkeypatch.setattr(web, "load_events", lambda _path: [])

        ctx = web._build_context()

        # Context is built without errors; events loader is set lazily
        assert ctx is not None

    def test_build_context_fallback_does_not_recreate_db(self, tmp_path, monkeypatch):
        """Touching ctx.events with no DB should use a read-only fallback."""
        import json
        from datetime import datetime, timedelta
        import recommender.setup as setup_module
        from recommender.ingestion.base import WatchEvent

        index_path = tmp_path / "watch_index.json"
        profile_path = tmp_path / "profile.txt"
        index_path.write_text(json.dumps([{"tmdb_id": 1, "title": "ted lasso", "content_type": "tv"}]))
        profile_path.write_text("taste profile")
        db_path = tmp_path / "events.db"

        monkeypatch.setattr(web.config, "PLATFORM_PATHS", {"netflix": ["/tmp/export.zip"], "prime": [], "apple_tv": []})
        monkeypatch.setattr(web.config, "MANUAL_TV_PATH", None)
        monkeypatch.setattr(web.config, "MANUAL_MOVIES_PATH", None)
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(index_path))
        monkeypatch.setattr(web.config, "TASTE_PROFILE_PATH", str(profile_path))
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb")
        monkeypatch.setattr(web.config, "CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setattr(web.config, "ENRICHMENT_CACHE_DIR", str(tmp_path / "enrich"))
        monkeypatch.setattr(web.config, "PROVIDERS_CACHE_DIR", str(tmp_path / "providers"))
        monkeypatch.setattr(web.config, "WATCH_REGION", "US")
        monkeypatch.setattr(web.config, "STREAMING_PLATFORMS", [])
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(db_path))

        monkeypatch.setattr(web.wi, "load", lambda _path: MagicMock(entries=[]))
        monkeypatch.setattr(web, "TmdbClient", lambda **_kwargs: object())
        monkeypatch.setattr(web, "create_client", lambda: object())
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

        ctx = web._build_context()

        assert [event.series_name for event in ctx.events] == ["Ted Lasso"]
        assert not db_path.exists()

    @patch("recommender.web.job_registry")
    @patch("recommender.web._get_context")
    def test_status_is_always_ok(self, mock_get_context, mock_jobs, client):
        """Status should always be 'ok' — event store missing is informational, not degraded."""
        mock_get_context.return_value = MagicMock(watch_index=MagicMock(entries=[]))
        mock_jobs.running_jobs.return_value = []
        mock_jobs.recent_jobs.return_value = []

        with patch("recommender.web.event_store") as mock_es:
            mock_es.get_import_info.return_value = {}
            resp = client.get("/status")

        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["status"] == "ok"
        assert "ingestion_errors" not in payload


class TestStreamingServices:
    """On Deck and the title page say where a show streams, from the providers cache."""

    def _cache_providers(self, tmdb_id, names):
        import json
        from pathlib import Path
        path = Path(web.config.PROVIDERS_CACHE_DIR) / "tv" / web.config.WATCH_REGION / f"{tmdb_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"providers": names}))

    def _on_deck(self, monkeypatch, tmp_path):
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb")
        monkeypatch.setattr(web.config, "CACHE_DIR", str(tmp_path / "tmdb"))
        monkeypatch.setattr(web, "_show_page_data", lambda: ([], [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "refresh_is_due", lambda *_args: False)

    def test_on_deck_cards_show_cached_services_with_no_tmdb_call(self, client, monkeypatch, tmp_path):
        self._on_deck(monkeypatch, tmp_path)
        self._cache_providers(10, ["Apple TV", "Apple TV Amazon Channel"])
        self._cache_providers(20, ["Netflix"])
        tmdb_get = MagicMock(side_effect=AssertionError("TMDB called"))
        monkeypatch.setattr(web.TmdbClient, "_get", tmdb_get)

        body = client.get("/shows").get_data(as_text=True)

        assert '<p class="show-where mono">Apple TV+</p>' in body
        assert '<p class="show-where mono">Netflix</p>' in body
        assert 'shows-credit--justwatch' in body
        tmdb_get.assert_not_called()

    def test_show_with_no_services_says_nothing(self, client, monkeypatch, tmp_path):
        self._on_deck(monkeypatch, tmp_path)
        self._cache_providers(10, [])
        self._cache_providers(20, [])
        monkeypatch.setattr(web.TmdbClient, "_get", MagicMock(side_effect=AssertionError("TMDB called")))

        body = client.get("/shows").get_data(as_text=True)

        assert 'class="show-where' not in body
        assert "justwatch.com" not in body
        assert "not available" not in body.lower()

    def test_uncached_show_is_looked_up_once_then_read_from_cache(self, client, monkeypatch, tmp_path):
        self._on_deck(monkeypatch, tmp_path)
        self._cache_providers(20, [])
        tmdb_get = MagicMock(return_value={"results": {"US": {"flatrate": [{"provider_name": "Apple TV"}]}}})
        monkeypatch.setattr(web.TmdbClient, "_get", tmdb_get)

        first = client.get("/shows").get_data(as_text=True)
        second = client.get("/shows").get_data(as_text=True)

        assert tmdb_get.call_count == 1
        assert '<p class="show-where mono">Apple TV+</p>' in first
        assert '<p class="show-where mono">Apple TV+</p>' in second

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_title_page_shows_services_and_credit(
        self, mock_ctx, mock_user_state, _mock_enrichments, client, monkeypatch
    ):
        from recommender.tmdb_client import TmdbMetadata

        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb")
        monkeypatch.setattr(web, "_title_tracking_state", lambda *_args: {
            "state": None, "from_season": None, "can_follow": False})
        user_state = MagicMock()
        user_state.is_manually_watched.return_value = False
        user_state.is_in_watchlist.return_value = False
        user_state.is_dismissed.return_value = False
        user_state.get_rating.return_value = None
        mock_user_state.return_value = user_state
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.return_value = TmdbMetadata(tmdb_id=10, content_type="tv", title="Ready Show")
        tmdb_client.get_watch_providers.return_value = ["Apple TV"]
        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(tmdb_keys=set()),
        )

        html = client.get("/title/10?type=tv").get_data(as_text=True)

        assert '<p class="tp-providers mono">Apple TV+</p>' in html
        assert 'class="justwatch-credit mono"' in html

        tmdb_client.get_watch_providers.return_value = []
        html = client.get("/title/10?type=tv").get_data(as_text=True)

        assert 'class="tp-providers' not in html
        assert "justwatch.com" not in html


class TestTitleDetailFallback:
    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_title_detail_rejects_unrelated_alternate_type_cache(
        self, mock_ctx, mock_user_state, _mock_enrichments, client
    ):
        from recommender.tmdb_client import TmdbMetadata

        user_state = MagicMock()
        user_state.is_manually_watched.return_value = False
        user_state.is_in_watchlist.return_value = False
        user_state.is_dismissed.return_value = False
        user_state.get_rating.return_value = None
        mock_user_state.return_value = user_state

        alt_meta = TmdbMetadata(
            tmdb_id=55063,
            content_type="tv",
            title="Man on the Moon: The Epic Journey of Apollo 11",
        )
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.side_effect = lambda tmdb_id, ct: alt_meta if ct == "tv" else None

        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(
                tmdb_ids={55063},
                tmdb_keys={("movie", 55063)},
                entries=[{"tmdb_id": 55063, "title": "Apollo 11", "content_type": "movie"}],
            ),
        )

        resp = client.get("/title/55063?type=movie")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Title not found in cache" in html
        assert "Man on the Moon" not in html

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_title_detail_accepts_episode_title_alternate_type_cache(
        self, mock_ctx, mock_user_state, _mock_enrichments, client
    ):
        from recommender.tmdb_client import TmdbMetadata

        user_state = MagicMock()
        user_state.is_manually_watched.return_value = False
        user_state.is_in_watchlist.return_value = False
        user_state.is_dismissed.return_value = False
        user_state.get_rating.return_value = None
        mock_user_state.return_value = user_state

        alt_meta = TmdbMetadata(tmdb_id=66732, content_type="tv", title="Stranger Things")
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.side_effect = lambda tmdb_id, ct: alt_meta if ct == "tv" else None

        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(
                tmdb_ids={66732},
                tmdb_keys={("movie", 66732)},
                entries=[{
                    "tmdb_id": 66732,
                    "title": "Stranger Things: Stranger Things 4: Chapter One: The Hellfire Club (Episode 1)",
                    "content_type": "movie",
                }],
            ),
        )

        resp = client.get("/title/66732?type=movie")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Stranger Things" in html
        assert "Title not found in cache" not in html

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_title_detail_accepts_exact_short_title_alternate_type_cache(
        self, mock_ctx, mock_user_state, _mock_enrichments, client
    ):
        from recommender.tmdb_client import TmdbMetadata

        user_state = MagicMock()
        user_state.is_manually_watched.return_value = False
        user_state.is_in_watchlist.return_value = False
        user_state.is_dismissed.return_value = False
        user_state.get_rating.return_value = None
        mock_user_state.return_value = user_state

        alt_meta = TmdbMetadata(tmdb_id=11, content_type="tv", title="Up")
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.side_effect = lambda tmdb_id, ct: alt_meta if ct == "tv" else None

        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(
                tmdb_ids={11},
                tmdb_keys={("movie", 11)},
                entries=[{"tmdb_id": 11, "title": "Up", "content_type": "movie"}],
            ),
        )

        resp = client.get("/title/11?type=movie")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Up" in html
        assert "Title not found in cache" not in html


class TestTitleDetailFetchOnMiss:
    @staticmethod
    def _user_state():
        state = MagicMock()
        state.is_manually_watched.return_value = False
        state.is_in_watchlist.return_value = False
        state.is_dismissed.return_value = False
        state.get_rating.return_value = None
        return state

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_miss_fetches_from_tmdb_and_caches(
        self, mock_ctx, mock_user_state, _enrich, client, monkeypatch
    ):
        from recommender.tmdb_client import TmdbMetadata

        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb-key")
        mock_user_state.return_value = self._user_state()
        meta = TmdbMetadata(tmdb_id=454639, content_type="movie", title="Masters of the Universe")
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.side_effect = [None, None, meta]
        tmdb_client._fetch_details.return_value = {"id": 454639}
        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(tmdb_ids=set(), tmdb_keys=set(), entries=[]),
        )

        resp = client.get("/title/454639?type=movie")

        html = resp.data.decode()
        assert resp.status_code == 200
        tmdb_client._fetch_details.assert_called_once_with(454639, "movie")
        tmdb_client._save_cache.assert_called_once_with("movie", 454639, {"id": 454639})
        assert "Masters of the Universe" in html
        assert "Title not found in cache" not in html

    @pytest.mark.parametrize("failure", [None, "error"])
    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_miss_with_nothing_from_tmdb_shows_not_found(
        self, mock_ctx, mock_user_state, _enrich, failure, client, monkeypatch
    ):
        import requests

        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb-key")
        mock_user_state.return_value = self._user_state()
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.return_value = None
        if failure == "error":
            tmdb_client._fetch_details.side_effect = requests.ConnectionError("timed out")
        else:
            tmdb_client._fetch_details.return_value = {}
            tmdb_client._save_cache.side_effect = AssertionError("empty result was cached")
        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(tmdb_ids=set(), tmdb_keys=set(), entries=[]),
        )

        resp = client.get("/title/999999?type=movie")

        assert resp.status_code == 200
        assert "Title not found in cache" in resp.data.decode()

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_invalid_type_neither_fetches_nor_writes(
        self, mock_ctx, mock_user_state, _enrich, client, monkeypatch
    ):
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "tmdb-key")
        mock_user_state.return_value = self._user_state()
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.return_value = None
        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(tmdb_ids=set(), tmdb_keys=set(), entries=[]),
        )

        resp = client.get("/title/1?type=../releases/shows")

        assert resp.status_code == 200
        tmdb_client._fetch_details.assert_not_called()
        tmdb_client._save_cache.assert_not_called()
        assert "Title not found in cache" in resp.data.decode()

    @patch("recommender.web._load_enrichments", return_value={})
    @patch("recommender.web._load_user_state")
    @patch("recommender.web._get_context")
    def test_miss_without_api_key_does_not_fetch(
        self, mock_ctx, mock_user_state, _enrich, client, monkeypatch
    ):
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "")
        mock_user_state.return_value = self._user_state()
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.return_value = None
        mock_ctx.return_value = MagicMock(
            tmdb_client=tmdb_client,
            watch_index=MagicMock(tmdb_ids=set(), tmdb_keys=set(), entries=[]),
        )

        resp = client.get("/title/999999?type=movie")

        assert resp.status_code == 200
        tmdb_client._fetch_details.assert_not_called()
        assert "Title not found in cache" in resp.data.decode()


# ── /recommend progressive enhancement ────────────────────────────────────────

class TestRecommendProgressive:
    @patch("recommender.web._get_context")
    def test_post_without_htmx_returns_full_page(self, mock_ctx, client):
        """Non-HTMX POST to /recommend should return a full HTML page, not a fragment."""
        mock_context = MagicMock()
        mock_context.llm = MagicMock()
        mock_context.llm.provider = "anthropic"
        mock_context.llm.usage = MagicMock()
        mock_context.llm.usage.summary.return_value = {}
        mock_context.tmdb_client = MagicMock()
        mock_context.tmdb_client.get_metadata.return_value = None
        mock_ctx.return_value = mock_context

        with patch("recommender.web.ask", return_value=[]):
            resp = client.post("/recommend", data=_csrf_form(query="test query"))

        assert resp.status_code == 200
        html = resp.data.decode()
        # Full page should have the base template structure
        assert "<!DOCTYPE html>" in html or "<html" in html
        assert "Discover" in html

    @patch("recommender.web._get_job_context")
    def test_post_without_htmx_survives_sqlite_history_failure(self, mock_ctx, client):
        """A history write against a busy shared database must not replace
        finished results with an error page."""
        import sqlite3

        mock_context = MagicMock()
        mock_context.llm.provider = "anthropic"
        mock_context.llm.usage.summary.return_value = {}
        mock_context.tmdb_client.get_metadata.return_value = None
        mock_ctx.return_value = mock_context

        with patch("recommender.web.ask", return_value=[]), \
             patch.object(web.query_history, "record",
                          side_effect=sqlite3.OperationalError("database is locked")):
            resp = client.post("/recommend", data=_csrf_form(query="test query"))

        assert resp.status_code == 200
        html = resp.data.decode()
        assert "database is locked" not in html

    def test_post_without_htmx_empty_query_returns_page(self, client):
        """Empty query without HTMX should return the full recommend page."""
        resp = client.post("/recommend", data=_csrf_form(query=""))
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "Discover" in html

    @patch("recommender.web._run_recommend_job")
    @patch("recommender.web.job_registry")
    def test_post_with_htmx_returns_polling_fragment(self, mock_registry, mock_job, client):
        """HTMX POST should return a polling fragment, not a full page."""
        mock_registry.submit.return_value = "test-job-id"
        resp = client.post(
            "/recommend",
            data=_csrf_form(query="test query"),
            headers={**_csrf_headers(), "HX-Request": "true"},
        )
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "test-job-id" in html
        # Should NOT be a full page
        assert "<!DOCTYPE html>" not in html


# ── Keys on the Settings page ──────────────────────────────────────────────────

class TestSettingsKeys:
    @pytest.fixture
    def keys_path(self, tmp_path, monkeypatch):
        path = tmp_path / "data" / "keys.env"
        monkeypatch.setattr(web.config, "KEYS_PATH", path)
        for name in web.config.SETTINGS_KEY_NAMES:
            monkeypatch.delenv(name, raising=False)
        return path

    @patch("recommender.web._reload_app_config", return_value=True)
    def test_saving_a_key_writes_an_owner_only_file_and_reloads(self, mock_reload, client, keys_path):
        resp = client.post("/settings/keys", data=_csrf_form(key_TMDB_API_KEY="  tmdb-secret-1234 "))

        assert resp.status_code == 302
        assert "keys_saved=1" in resp.headers["Location"]
        assert web.config.read_keys_file(keys_path) == {"TMDB_API_KEY": "tmdb-secret-1234"}
        assert keys_path.stat().st_mode & 0o777 == 0o600
        mock_reload.assert_called_once()

    @patch("recommender.web._reload_app_config", return_value=True)
    def test_blank_field_keeps_the_key_and_clear_removes_it(self, mock_reload, client, keys_path):
        keys_path.parent.mkdir(parents=True)
        keys_path.write_text("TMDB_API_KEY=keep-me-1234\nTVDB_API_KEY=drop-me-1234\n")

        client.post("/settings/keys", data=_csrf_form(key_TMDB_API_KEY="", clear_TVDB_API_KEY="1"))

        assert web.config.read_keys_file(keys_path) == {"TMDB_API_KEY": "keep-me-1234"}

    @patch("recommender.web._reload_app_config", return_value=True)
    def test_a_value_cannot_add_a_second_line(self, mock_reload, client, keys_path):
        client.post("/settings/keys", data=_csrf_form(key_TMDB_API_KEY="abc\nSTREAMLINE_PASSWORD=x"))

        assert keys_path.read_text().count("\n") == 2  # header and one key

    def test_page_shows_where_a_key_comes_from_but_never_the_secret(self, client, keys_path, monkeypatch):
        keys_path.parent.mkdir(parents=True)
        keys_path.write_text("TMDB_API_KEY=settings-secret-wxyz\n")
        monkeypatch.setenv("TVDB_API_KEY", "environment-secret-abcd")
        monkeypatch.setenv("PLEX_URL", "http://plex.local:32400")

        rows = {row["name"]: row for row in web._settings_keys()}

        assert rows["TMDB_API_KEY"]["source"] == "settings"
        assert rows["TMDB_API_KEY"]["shown"] == "wxyz"
        assert rows["TVDB_API_KEY"]["source"] == "environment"
        assert rows["TVDB_API_KEY"]["shown"] == "abcd"
        assert rows["PLEX_URL"]["shown"] == "http://plex.local:32400"
        assert rows["PLEX_TOKEN"]["source"] is None
        html = client.get("/settings").data.decode()
        assert "settings-secret" not in html
        assert "environment-secret" not in html


class TestSettingsArrPage:
    def test_full_page_renders_each_services_saved_pickers(self, client, monkeypatch):
        destinations = {
            "radarr": {"root_folder": "/movies", "quality_profile": "Movie HD"},
            "sonarr": {"root_folder": "/shows", "quality_profile": "TV HD"},
        }
        monkeypatch.setattr(web.config, "ARR_SETTINGS", destinations)

        response = client.get("/settings")

        assert response.status_code == 200
        html = response.get_data(as_text=True)
        for service, settings in destinations.items():
            assert html.count(f'id="arr-{service}-choices"') == 1
            assert f'hx-target="#arr-{service}-choices"' in html
            for field, value in settings.items():
                picker = html.split(f'name="{service}_{field}"', 1)[1].split("</select>", 1)[0]
                assert f'<option value="{value}" selected>' in picker

    def test_save_reports_a_deferred_reload(self, client, monkeypatch):
        monkeypatch.setattr(web, "_save_config_yaml", MagicMock())
        monkeypatch.setattr(web, "_reload_app_config", lambda: False)

        response = client.post("/settings/arr", data=_csrf_form(), follow_redirects=True)

        assert response.status_code == 200
        assert "The new destinations apply once the current background jobs finish." in response.get_data(as_text=True)


# ── Watch-history exports and other fields on the Settings page ───────────────

class TestSettingsExports:
    HBO = {"provider": "hbo", "label": "Max (HBO)", "paths": ["data/Max"], "missing": [], "event_count": 412}

    def _post(self, client, rows, **fields):
        # The saved paths, not the owner's config.local.yaml, so a fresh checkout behaves the same.
        saved = {row["provider"]: [str(web._APP_HOME / path) for path in row["paths"]] for row in rows}
        with patch("recommender.web._settings_exports", return_value=rows), \
                patch("config.PLATFORM_PATHS", saved), \
                patch("recommender.web._load_config_yaml", return_value={}), \
                patch("recommender.web._save_config_yaml") as save, \
                patch("recommender.web._reload_app_config", return_value=True):
            resp = client.post("/settings", data=_csrf_form(**fields))
        return resp, save

    def test_turning_off_a_provider_with_saved_events_is_refused(self, client):
        resp, save = self._post(client, [self.HBO], export_hbo="  ")

        assert resp.status_code == 200
        assert "412 saved watch events" in resp.data.decode()
        save.assert_not_called()

    def test_an_export_that_does_not_exist_is_refused(self, client):
        resp, save = self._post(client, [self.HBO], export_hbo="data/nowhere.zip")

        assert "export not found" in resp.data.decode()
        save.assert_not_called()

    def test_an_unchanged_missing_export_does_not_block_other_settings(self, client, monkeypatch):
        monkeypatch.setitem(web.config.PLATFORM_PATHS, "prime", [str(web._APP_HOME / "data/gone.zip")])
        prime = {"provider": "prime", "label": "Prime Video", "paths": ["data/gone.zip"],
                 "missing": ["data/gone.zip"], "event_count": 0}
        resp, save = self._post(client, [prime], export_prime="data/gone.zip", wizard_max_questions="6")

        assert resp.status_code == 302
        assert "prime" not in save.call_args.args[0].get("platform_paths", {})

    def test_an_export_outside_the_data_folder_is_refused(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web, "_APP_HOME", tmp_path)
        (tmp_path / "data").mkdir()
        resp, save = self._post(client, [self.HBO], export_hbo="data/../config.local.yaml\n/etc/passwd")

        assert "must be inside the data folder" in resp.data.decode()
        save.assert_not_called()

    def test_a_new_export_path_is_saved_and_asks_for_a_data_refresh(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web, "_APP_HOME", tmp_path)
        (tmp_path / "data" / "max-export").mkdir(parents=True)
        resp, save = self._post(client, [self.HBO], export_hbo="data/max-export\n", disney_profiles="Abhishek, Kids")

        saved = save.call_args.args[0]
        assert saved["platform_paths"] == {"hbo": "data/max-export"}
        assert saved["disney_profiles"] == ["Abhishek", "Kids"]
        assert "refresh-data" in resp.headers["Location"]

    def test_netflix_profiles_are_saved_and_ask_for_a_data_refresh(self, client, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(web, "_APP_HOME", tmp_path)
        (tmp_path / "data" / "Max").mkdir(parents=True)
        monkeypatch.setattr(config, "NETFLIX_PROFILES", [])
        # The Max path stays as saved, so only the Netflix field can ask for the refresh.
        resp, save = self._post(client, [self.HBO], export_hbo="data/Max",
                                netflix_profiles="Ratna, Abhishek")

        assert save.call_args.args[0]["netflix_profiles"] == ["Ratna", "Abhishek"]
        assert "refresh-data" in resp.headers["Location"]

    def test_settings_shows_the_netflix_profiles_field(self, client, monkeypatch):
        import config
        monkeypatch.setattr(config, "NETFLIX_PROFILES", ["Ratna", "Abhishek"])

        page = client.get("/settings").data.decode()

        assert 'name="netflix_profiles"' in page
        assert 'value="Ratna, Abhishek"' in page

    def test_a_config_local_folder_shows_how_to_fix_it(self, client, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "LOCAL_CONFIG_PATH", tmp_path / "config.local.yaml")
        (tmp_path / "config.local.yaml").mkdir()

        assert client.get("/settings").status_code == 200
        resp, save = self._post(client, [self.HBO])
        assert "config.local.yaml is a folder" in resp.data.decode()
        save.assert_not_called()

    def test_before_the_first_build_saving_exports_asks_for_no_rebuild(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web, "_APP_HOME", tmp_path)
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(tmp_path / "watch_index.json"))
        (tmp_path / "data" / "max-export").mkdir(parents=True)
        resp, save = self._post(client, [self.HBO], export_hbo="data/max-export\n")

        save.assert_called_once()
        assert "refresh" not in resp.headers["Location"]

    def test_wizard_and_returning_show_fields_are_saved(self, client):
        resp, save = self._post(
            client, [], wizard_max_questions="6", wizard_min_questions="3", wizard_max_tokens="2500",
            returning_shows_lookback_days="365",
        )

        saved = save.call_args.args[0]
        assert saved["wizard"] == {"max_questions": 6, "min_questions": 3, "max_tokens": 2500}
        assert saved["returning_shows_lookback_days"] == 365
        assert "refresh" not in resp.headers["Location"]


# ── Settings save without rebuild ──────────────────────────────────────────────

class TestSettingsSaveRebuild:
    @patch("recommender.web._reload_app_config")
    @patch("recommender.web._save_config_yaml")
    @patch("recommender.web._load_config_yaml")
    def test_save_settings_does_not_trigger_rebuild(self, mock_load, mock_save, mock_reload, client):
        """Saving settings should never auto-trigger a rebuild job."""
        mock_reload.return_value = True
        mock_load.return_value = {
            "provider": "anthropic",
            "models": {
                "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-4-6"},
                "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
                "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
            },
            "llm": {
                "timeout_fast": 30, "timeout_reason": 60,
                "timeout_profile_batch": 60, "timeout_profile_merge": 300,
                "tokens_fast": 200, "tokens_intent": 400, "tokens_ranking": 1000,
                "tokens_suggestions": 300, "tokens_profile_batch": 800,
                "tokens_profile_merge": 4000, "tokens_abandoned": 300,
                "profile_batch_size": 200, "rate_limit_wait": 65,
            },
            "scoring": {
                "weight_completion": 0.5, "weight_rewatch": 0.3, "weight_recency": 0.2,
                "default_tv_runtime": 45, "default_movie_runtime": 90, "rewatch_saturation": 5,
            },
            "default_top_n": 3, "min_vote_count": 20, "min_rating": 0, "min_year": 0,
            "recency_half_life_days": 90, "watch_region": "US", "streaming_platforms": [],
            "manual": {"timestamp": "now", "tv_duration_minutes": 45, "movie_duration_minutes": 120},
            "log_level": "WARNING",
        }

        with patch("recommender.web.job_registry") as mock_jobs:
            # Change only a runtime setting (provider)
            resp = client.post("/settings", data=_csrf_form(
                provider="gemini",
                weight_completion="0.5", weight_rewatch="0.3", weight_recency="0.2",
                default_top_n="3", min_vote_count="20", min_rating="0", min_year="0",
                recency_half_life_days="90",
                watch_region="US", streaming_platforms="",
                log_level="WARNING",
                manual_timestamp_mode="now",
                manual_tv_duration="45", manual_movie_duration="120",
            ))

            # Should redirect to saved, no rebuild
            assert resp.status_code == 302
            assert "saved=1" in resp.headers["Location"]
            assert "refresh-profile" not in resp.headers["Location"]
            assert "refresh-data" not in resp.headers["Location"]
            # No jobs submitted
            mock_jobs.submit.assert_not_called()

    @patch("recommender.web._reload_app_config")
    @patch("recommender.web._save_config_yaml")
    @patch("recommender.web._load_config_yaml")
    def test_save_rebuild_required_settings_shows_cli_command(self, mock_load, mock_save, mock_reload, client):
        """Changing scoring weights should show the profile rebuild CLI command."""
        mock_reload.return_value = True
        mock_load.return_value = {
            "provider": "anthropic",
            "models": {
                "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-4-6"},
                "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
                "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
            },
            "llm": {
                "timeout_fast": 30, "timeout_reason": 60,
                "timeout_profile_batch": 60, "timeout_profile_merge": 300,
                "tokens_fast": 200, "tokens_intent": 400, "tokens_ranking": 1000,
                "tokens_suggestions": 300, "tokens_profile_batch": 800,
                "tokens_profile_merge": 4000, "tokens_abandoned": 300,
                "profile_batch_size": 200, "rate_limit_wait": 65,
            },
            "scoring": {
                "weight_completion": 0.5, "weight_rewatch": 0.3, "weight_recency": 0.2,
                "default_tv_runtime": 45, "default_movie_runtime": 90, "rewatch_saturation": 5,
            },
            "default_top_n": 3, "min_vote_count": 20, "min_rating": 0, "min_year": 0,
            "recency_half_life_days": 90, "watch_region": "US", "streaming_platforms": [],
            "manual": {"timestamp": "now", "tv_duration_minutes": 45, "movie_duration_minutes": 120},
            "log_level": "WARNING",
        }

        with patch("recommender.web.job_registry") as mock_jobs:
            # Change a scoring weight (requires rebuild)
            resp = client.post("/settings", data=_csrf_form(
                provider="anthropic",
                weight_completion="0.6", weight_rewatch="0.2", weight_recency="0.2",
                default_top_n="3", min_vote_count="20", min_rating="0", min_year="0",
                recency_half_life_days="90",
                default_tv_runtime="45", default_movie_runtime="90", rewatch_saturation="5",
                watch_region="US", streaming_platforms="",
                log_level="WARNING",
                manual_timestamp_mode="now",
                manual_tv_duration="45", manual_movie_duration="120",
            ))

            assert resp.status_code == 302
            location = resp.headers["Location"]
            assert "saved=1" in location
            assert "rebuild_command" in location
            assert "refresh-profile" in location
            # No rebuild job auto-submitted
            mock_jobs.submit.assert_not_called()

    @patch("recommender.web._reload_app_config")
    @patch("recommender.web._save_config_yaml")
    @patch("recommender.web._load_config_yaml")
    def test_save_manual_settings_shows_data_rebuild_command(self, mock_load, mock_save, mock_reload, client):
        """Changing manual-title scoring inputs should show the data rebuild CLI command."""
        mock_reload.return_value = True
        mock_load.return_value = {
            "provider": "anthropic",
            "models": {
                "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-4-6"},
                "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
                "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
            },
            "llm": {
                "timeout_fast": 30, "timeout_reason": 60,
                "timeout_profile_batch": 60, "timeout_profile_merge": 300,
                "tokens_fast": 200, "tokens_intent": 400, "tokens_ranking": 1000,
                "tokens_suggestions": 300, "tokens_profile_batch": 800,
                "tokens_profile_merge": 4000, "tokens_abandoned": 300,
                "profile_batch_size": 200, "rate_limit_wait": 65,
            },
            "scoring": {
                "weight_completion": 0.5, "weight_rewatch": 0.3, "weight_recency": 0.2,
                "default_tv_runtime": 45, "default_movie_runtime": 90, "rewatch_saturation": 5,
            },
            "default_top_n": 3, "min_vote_count": 20, "min_rating": 0, "min_year": 0,
            "recency_half_life_days": 90, "watch_region": "US", "streaming_platforms": [],
            "manual": {"timestamp": "now", "tv_duration_minutes": 45, "movie_duration_minutes": 120},
            "log_level": "WARNING",
        }

        with patch("recommender.web.job_registry") as mock_jobs:
            resp = client.post("/settings", data=_csrf_form(
                provider="anthropic",
                weight_completion="0.5", weight_rewatch="0.3", weight_recency="0.2",
                default_top_n="3", min_vote_count="20", min_rating="0", min_year="0",
                recency_half_life_days="90",
                default_tv_runtime="45", default_movie_runtime="90", rewatch_saturation="5",
                watch_region="US", streaming_platforms="",
                log_level="WARNING",
                manual_timestamp_mode="fixed",
                manual_timestamp_date="2024-01-01",
                manual_tv_duration="45", manual_movie_duration="120",
            ))

            assert resp.status_code == 302
            location = resp.headers["Location"]
            assert "saved=1" in location
            assert "rebuild_command" in location
            assert "refresh-data" in location
            mock_jobs.submit.assert_not_called()

    @patch("recommender.web._reload_app_config")
    @patch("recommender.web._save_config_yaml")
    @patch("recommender.web._load_config_yaml")
    def test_save_marks_reload_deferred_when_jobs_are_running(self, mock_load, mock_save, mock_reload, client):
        """Saving while a background job is running should defer the runtime reload explicitly."""
        mock_reload.return_value = False
        mock_load.return_value = {
            "provider": "anthropic",
            "models": {
                "anthropic": {"fast": "claude-haiku-4-5-20251001", "reason": "claude-sonnet-4-6"},
                "gemini": {"fast": "gemini-2.5-flash", "reason": "gemini-2.5-flash"},
                "openai": {"fast": "gpt-4.1-mini", "reason": "gpt-4.1", "base_url": None},
            },
            "llm": {
                "timeout_fast": 30, "timeout_reason": 60,
                "timeout_profile_batch": 60, "timeout_profile_merge": 300,
                "tokens_fast": 200, "tokens_intent": 400, "tokens_ranking": 1000,
                "tokens_suggestions": 300, "tokens_profile_batch": 800,
                "tokens_profile_merge": 4000, "tokens_abandoned": 300,
                "profile_batch_size": 200, "rate_limit_wait": 65,
            },
            "scoring": {
                "weight_completion": 0.5, "weight_rewatch": 0.3, "weight_recency": 0.2,
                "default_tv_runtime": 45, "default_movie_runtime": 90, "rewatch_saturation": 5,
            },
            "default_top_n": 3, "min_vote_count": 20, "min_rating": 0, "min_year": 0,
            "recency_half_life_days": 90, "watch_region": "US", "streaming_platforms": [],
            "manual": {"timestamp": "now", "tv_duration_minutes": 45, "movie_duration_minutes": 120},
            "log_level": "WARNING",
        }

        resp = client.post("/settings", data=_csrf_form(
            provider="gemini",
            weight_completion="0.5", weight_rewatch="0.3", weight_recency="0.2",
            default_top_n="3", min_vote_count="20", min_rating="0", min_year="0",
            recency_half_life_days="90",
            watch_region="US", streaming_platforms="",
            log_level="WARNING",
            manual_timestamp_mode="now",
            manual_tv_duration="45", manual_movie_duration="120",
        ))

        assert resp.status_code == 302
        assert "saved=1" in resp.headers["Location"]
        assert "reload_deferred=1" in resp.headers["Location"]


class TestSettingsTollfreeProvider:
    """tollfree must be a choice on the page: with no matching option, saving any
    setting would submit the first one, Anthropic, and switch to the paid API."""

    TOLLFREE_CFG = {
        "provider": "tollfree",
        "models": {"tollfree": {"fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5",
                                "base_url": "http://127.0.0.1:8096/v1"}},
    }

    def test_settings_page_shows_tollfree_selected(self, client):
        with patch("recommender.web._load_config_yaml", return_value=deepcopy(self.TOLLFREE_CFG)):
            page = client.get("/settings").data.decode()

        assert '<option value="tollfree" selected>' in page
        assert 'name="tollfree_fast" value="claude/haiku-5-5"' in page
        assert 'placeholder="TOLLFREE_API_KEY"' in page

    @patch("recommender.web._reload_app_config", return_value=True)
    @patch("recommender.web._save_config_yaml")
    def test_saving_with_tollfree_keeps_it_and_its_models(self, mock_save, _reload, client):
        with patch("recommender.web._load_config_yaml", return_value=deepcopy(self.TOLLFREE_CFG)):
            resp = client.post("/settings", data=_csrf_form(
                provider="tollfree", tollfree_fast="claude/haiku-5-5", tollfree_reason="claude/sonnet-5-5",
                weight_completion="0.5", weight_rewatch="0.3", weight_recency="0.2",
                log_level="WARNING", manual_timestamp_mode="now",
            ))

        assert resp.status_code == 302
        saved = mock_save.call_args[0][0]
        assert saved["provider"] == "tollfree"
        assert saved["models"]["tollfree"] == {"fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5"}


# ── Browser rebuild route removed ─────────────────────────────────────────────

class TestRebuildRouteRemoved:
    def test_rebuild_route_returns_404_or_405(self, client):
        """POST /rebuild should no longer exist."""
        resp = client.post("/rebuild", data=_csrf_form(refresh_profile="1"))
        assert resp.status_code in (404, 405)


# ── CSRF enforcement ──────────────────────────────────────────────────────────

class TestCSRF:
    def test_post_without_csrf_rejected(self, client):
        """POST without CSRF token should be rejected with 403."""
        resp = client.post("/recommend", data={"query": "test"})
        assert resp.status_code == 403


class TestEventStoreStatus:
    @patch("recommender.web.job_registry")
    @patch("recommender.web._get_context")
    def test_status_includes_event_store_fields(self, mock_get_context, mock_jobs, client):
        mock_get_context.return_value = MagicMock(watch_index=MagicMock(entries=[]))
        mock_jobs.running_jobs.return_value = []
        mock_jobs.recent_jobs.return_value = []

        with patch("recommender.web.event_store") as mock_es:
            mock_es.get_import_info.return_value = {
                "netflix": {"event_count": 100, "source_path": "/nf.zip",
                            "source_sha256": "abc", "imported_at": "2026-01-01"},
            }
            resp = client.get("/status")

        payload = resp.get_json()
        assert payload["status"] == "ok"
        assert payload["event_store_ready"] is True
        assert payload["event_store_import_count"] == 1
        assert "event_store_path" in payload

    @patch("recommender.web.job_registry")
    @patch("recommender.web._get_context")
    def test_status_ok_when_event_store_missing(self, mock_get_context, mock_jobs, client):
        mock_get_context.return_value = MagicMock(watch_index=MagicMock(entries=[]))
        mock_jobs.running_jobs.return_value = []
        mock_jobs.recent_jobs.return_value = []

        with patch("recommender.web.event_store") as mock_es:
            mock_es.get_import_info.return_value = {}
            resp = client.get("/status")

        payload = resp.get_json()
        assert payload["status"] == "ok"
        assert payload["event_store_ready"] is False
        assert payload["event_store_import_count"] == 0


class TestWatchlistRoutes:

    def test_save_to_watchlist(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, list_saved_titles

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/watchlist/save", data={
            **_csrf_form(),
            "title": "Breaking Bad",
            "content_type": "tv",
        })
        assert resp.status_code == 200
        items = list_saved_titles(db, status="watchlist")
        assert len(items) == 1

    def test_dismiss_title(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title, list_saved_titles

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "Bad Show", "tv")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/watchlist/dismiss", data={
            **_csrf_form(),
            "title": "Bad Show",
            "content_type": "tv",
        })
        assert resp.status_code == 200
        assert len(list_saved_titles(db, status="dismissed")) == 1

    def test_remove_from_watchlist(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title, list_saved_titles

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "Some Show", "tv")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/watchlist/remove", data={
            **_csrf_form(),
            "title": "Some Show",
            "content_type": "tv",
        })
        assert resp.status_code == 200
        assert list_saved_titles(db) == []

    def test_mark_watched_returns_rating_prompt(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "The Wire", "tv")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/watchlist/watched", data={
            **_csrf_form(),
            "title": "The Wire",
            "content_type": "tv",
        })
        assert resp.status_code == 200
        assert len(list_manual_archive(db)) == 1
        # Response should contain the rating prompt, in its own words
        assert b"More like this" in resp.data
        assert b"It was fine" in resp.data
        assert b"Less like this" in resp.data


class TestWatchlistRedirectFallback:
    def test_save_with_redirect_returns_to_the_find_page(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "s.db"))
        web._user_store_ready = False
        resp = client.post("/watchlist/save", data=_csrf_form(
            title="Some Film", content_type="movie", tmdb_id="77", mode="toggle",
            target_id="find-wl-movie-77", redirect="/find?period=1y&sort=newest"))
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/find?period=1y&sort=newest")
        from recommender import user_store
        assert any(i["tmdb_id"] == 77 for i in user_store.list_saved_titles(str(tmp_path / "s.db"), status="watchlist"))

    def test_unsave_with_redirect_returns_to_the_find_page(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "s.db"))
        web._user_store_ready = False
        resp = client.post("/watchlist/unsave", data=_csrf_form(
            title="Some Film", content_type="movie", tmdb_id="77",
            target_id="find-wl-movie-77", redirect="/find"))
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/find")

    def test_htmx_request_ignores_redirect_and_returns_the_fragment(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "s.db"))
        web._user_store_ready = False
        resp = client.post("/watchlist/save", headers={"HX-Request": "true"}, data=_csrf_form(
            title="Some Film", content_type="movie", tmdb_id="77", mode="toggle",
            target_id="find-wl-movie-77", redirect="/find"))
        assert resp.status_code == 200
        assert "Saved" in resp.get_data(as_text=True)

    def test_redirect_must_be_a_local_path(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "s.db"))
        web._user_store_ready = False
        for bad in ("https://evil.example/", "//evil.example/", "find", "/\\evil.example", "/find\\..", "/find?x=\\y", "/fi\nnd", " "):
            resp = client.post("/watchlist/save", data=_csrf_form(
                title="Some Film", content_type="movie", tmdb_id="77", redirect=bad))
            assert resp.status_code == 200, bad


class TestManualWatchlistAdd:
    @pytest.fixture(autouse=True)
    def configure_watchlist(self, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "EVENT_DB_PATH", str(tmp_path / "watchlist.db"))
        monkeypatch.setattr(web.config, "FEEDBACK_PATH", str(tmp_path / "feedback.json"))
        monkeypatch.setattr(web.config, "CACHE_DIR", str(tmp_path / "tmdb"))
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "test-tmdb-key")
        monkeypatch.setattr(web, "_user_store_ready", False)
        monkeypatch.setattr(web, "_ensure_imdb_refresh", lambda: None)

    @pytest.fixture
    def fake_tmdb(self, monkeypatch):
        """TMDB answers for two films called Sabrina; TV search finds nothing."""
        films = {
            11: {"id": 11, "title": "Sabrina", "release_date": "1954-09-03", "poster_path": "/old.jpg"},
            22: {"id": 22, "title": "Sabrina", "release_date": "1995-12-15", "poster_path": "/new.jpg"},
        }
        searches = []

        def tmdb_get(self, endpoint, params=None):
            if endpoint.startswith("search/"):
                searches.append(endpoint)
                return {"results": list(films.values()) if endpoint == "search/movie" else []}
            if endpoint.endswith("/watch/providers"):
                return {"results": {}}
            if endpoint.startswith("movie/"):
                return films[int(endpoint.split("/")[1])]
            raise AssertionError(endpoint)

        monkeypatch.setattr(web.TmdbClient, "_get", tmdb_get)
        tmdb = web.TmdbClient(web.config.TMDB_API_KEY, web.config.CACHE_DIR)
        monkeypatch.setattr(web, "_get_context", lambda: MagicMock(tmdb_client=tmdb))
        return searches

    def _resolve(self, client, title="Sabrina", content_type="movie"):
        return client.post("/watchlist/resolve", data=_csrf_form(title=title, content_type=content_type))

    def _confirm(self, client, **fields):
        data = {"title": "Sabrina", "content_type": "movie", "resolution": "add", "tmdb_id": "22", **fields}
        return client.post("/watchlist/confirm", data=_csrf_form(**data))

    def test_add_title_uses_the_archive_picker_and_saves_to_the_watchlist(self, client, fake_tmdb):
        empty = client.get("/watchlist").get_data(as_text=True)
        assert "Nothing saved yet" in empty
        assert "+ Add Title" in empty
        assert 'hx-post="/watchlist/resolve"' in empty
        assert fake_tmdb == []

        picker = self._resolve(client).get_data(as_text=True)
        assert sorted(fake_tmdb) == ["search/movie", "search/tv"]
        assert "(1954)" in picker and "(1995)" in picker
        assert "https://image.tmdb.org/t/p/w185/new.jpg" in picker
        assert 'hx-post="/watchlist/confirm"' in picker
        assert "/archive/" not in picker
        assert web.user_store.list_saved_titles(web.config.EVENT_DB_PATH) == []

        saved = self._confirm(client)
        assert saved.status_code == 200
        assert saved.headers["HX-Refresh"] == "true"
        page = client.get("/watchlist").get_data(as_text=True)
        assert "https://www.themoviedb.org/movie/22" in page
        assert "Not on your services" in page
        assert client.get("/watchlist/export").get_data(as_text=True).count("Sabrina,movie,22,") == 1

        again = self._resolve(client).get_data(as_text=True)
        assert again.count("Already on your watchlist") == 1
        assert again.count('name="resolution" value="add"') == 1
        assert 'value="mark_watched"' not in again

        self._confirm(client, tmdb_id="11")
        items = web.user_store.list_saved_titles(web.config.EVENT_DB_PATH, status="watchlist")
        assert sorted(item["tmdb_id"] for item in items) == [11, 22]
        assert web.user_store.list_manual_archive(web.config.EVENT_DB_PATH) == []

    def test_none_of_these_saves_the_typed_title_unmatched(self, client, fake_tmdb):
        picker = self._resolve(client, title="Home Movie").get_data(as_text=True)
        assert 'hx-post="/watchlist/confirm" hx-target="#archive-modal" hx-swap="innerHTML" class="unmatched-form"' in picker
        assert 'hx-post="/watchlist/resolve" hx-target="#archive-modal" hx-swap="innerHTML" class="retry-form"' in picker

        resp = self._confirm(client, title="Home Movie", resolution="unmatched", tmdb_id="")
        assert resp.headers["HX-Refresh"] == "true"
        items = web.user_store.list_saved_titles(web.config.EVENT_DB_PATH, status="watchlist")
        assert [(i["title"], i["tmdb_id"]) for i in items] == [("Home Movie", None)]

    def test_missing_title_tmdb_id_or_resolution_is_rejected(self, client):
        assert self._resolve(client, title="").status_code == 400
        assert self._confirm(client, title="").status_code == 400
        assert self._confirm(client, tmdb_id="").status_code == 400
        assert self._confirm(client, resolution="bogus").status_code == 400

    def test_archive_picker_still_saves_to_the_archive(self, client, fake_tmdb):
        picker = client.post("/archive/resolve", data=_csrf_form(title="Sabrina", content_type="movie"))
        html = picker.get_data(as_text=True)
        assert 'hx-post="/archive/confirm"' in html
        assert 'hx-post="/archive/resolve"' in html
        assert "/watchlist/" not in html


class TestArchiveRoutes:

    def test_add_to_archive(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/archive/add", data={
            **_csrf_form(),
            "title": "The Bear",
            "content_type": "tv",
        })
        assert resp.status_code == 200
        assert len(list_manual_archive(db)) == 1

    def test_rate_archive_title(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, load_ratings

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/archive/rate", data={
            **_csrf_form(),
            "title": "Breaking Bad",
            "content_type": "tv",
            "rating": "more",
        })
        assert resp.status_code == 200
        ratings = load_ratings(db)
        assert len(ratings) == 1
        assert ratings[0]["rating"] == "more"

    def test_same_name_titles_get_separate_rating_widgets(self, client, tmp_path, monkeypatch):
        """Fargo the show and Fargo the film can sit on one results page. Their
        rating widgets need different element ids, or a click under one card
        swaps in (and later saves) the other title."""
        import re
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / "stale"))

        def _ids(route, **fields):
            html = client.post(route, data={**_csrf_form(), "title": "Fargo", **fields}).get_data(as_text=True)
            return set(re.findall(r'id="(rating-[^"]+)"', html))

        for route, extra in (("/archive/add", {}), ("/archive/rate", {"rating": "more"})):
            show = _ids(route, content_type="tv", tmdb_id="60622", **extra)
            film = _ids(route, content_type="movie", tmdb_id="275", **extra)
            assert show and film, route
            assert show.isdisjoint(film), route

    def test_clear_rating(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, rate_title, load_ratings

        db = str(tmp_path / "test.db")
        init_db(db)
        rate_title(db, "Breaking Bad", "tv", "more")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.post("/archive/rate", data={
            **_csrf_form(),
            "title": "Breaking Bad",
            "content_type": "tv",
            "rating": "clear",
        })
        assert resp.status_code == 200
        assert load_ratings(db) == []


class TestRenderedState:

    def test_watchlist_badge_count(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "Show A", "tv")
        save_title(db, "Show B", "tv")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.get("/watchlist")
        assert resp.status_code == 200
        # Badge count and items|length both render "2" on the page
        assert b"2" in resp.data

    def test_watchlist_page_renders_items(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "Breaking Bad", "tv")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        resp = client.get("/watchlist")
        assert b"Breaking Bad" in resp.data
        assert b"Mark as watched" in resp.data  # action button present
        assert b"Won&#39;t watch" in resp.data or b"Won't watch" in resp.data

    def test_watchlist_page_renders_cached_metadata(self, client, tmp_path, monkeypatch):
        """A saved title with cached TMDB metadata shows its poster, rating, genres,
        and streaming availability rather than a bare text row."""
        from recommender import web
        from recommender.user_store import init_db, save_title
        from recommender.tmdb_client import TmdbMetadata
        from unittest.mock import MagicMock

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "Calibre", "movie", tmdb_id=474051)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
        monkeypatch.setattr("config.TMDB_API_KEY", "tmdb")

        meta = TmdbMetadata(tmdb_id=474051, content_type="movie", title="Calibre",
                            genres=["Thriller", "Drama"], vote_average=6.9)
        tmdb_client = MagicMock()
        tmdb_client.get_cached_by_id.return_value = meta
        tmdb_client._load_cache.return_value = {"imdb_id": "tt6230738"}
        tmdb_client.get_watch_providers.return_value = ["Netflix"]
        monkeypatch.setattr(web, "_get_context", lambda: MagicMock(tmdb_client=tmdb_client))
        monkeypatch.setattr(web, "_get_poster_url",
                            lambda tid, ct, size="w300": "https://image.tmdb.org/t/p/w300/x.jpg")

        resp = client.get("/watchlist")
        html = resp.data.decode()
        assert resp.status_code == 200
        assert "image.tmdb.org" in html              # poster rendered
        assert "6.9" in html                          # rating shown
        assert "Thriller" in html                     # genres shown
        assert "Netflix" in html                      # streaming availability shown
        assert "tt6230738" in html                    # direct IMDB link from cached id

    def test_archive_rate_shows_thumbs_state(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, rate_title

        db = str(tmp_path / "test.db")
        init_db(db)
        rate_title(db, "Breaking Bad", "tv", "more")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        # Rate endpoint should return the _rating_state partial
        resp = client.post("/archive/rate", data={
            **_csrf_form(),
            "title": "Breaking Bad",
            "content_type": "tv",
            "rating": "more",
        })
        assert resp.status_code == 200
        # The chosen option becomes the one that clears it
        assert b"clear" in resp.data
        assert b"is-set" in resp.data

    def test_history_dedup_does_not_double_show_manual_entry(self, client, tmp_path, monkeypatch):
        """A manual archive entry already in the watch index should not appear twice."""
        from recommender.user_store import init_db, add_to_archive
        from unittest.mock import MagicMock, patch

        db = str(tmp_path / "test.db")
        init_db(db)
        add_to_archive(db, "Duplicate Show", "tv", source="web")
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

        # Simulate watch index already having the same title
        mock_ctx = MagicMock()
        mock_ctx.watch_index.entries = [
            {"title": "Duplicate Show", "content_type": "tv", "tmdb_id": None}
        ]

        with patch("recommender.web._get_context", return_value=mock_ctx):
            resp = client.get("/history")

        assert resp.status_code == 200
        # hist-1 is the uid for the first item; hist-2 would only appear if there are two items
        assert b"Duplicate Show" in resp.data
        assert b"hist-2" not in resp.data  # only one item in the deduped list


def test_history_includes_manual_archive_entries(client, tmp_path, monkeypatch):
    from recommender.user_store import init_db, add_to_archive
    from unittest.mock import MagicMock, patch

    db = str(tmp_path / "test.db")
    init_db(db)
    add_to_archive(db, "Manual Show", "tv", source="web")
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = []

    with patch("recommender.web._get_context", return_value=mock_ctx):
        resp = client.get("/history")

    assert resp.status_code == 200
    assert b"Manual Show" in resp.data


def test_history_provider_filter_and_recent_sort(client, tmp_path, monkeypatch):
    """Issue #37: filter the archive by source provider and sort by recency."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Netflix Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-01-01T00:00:00"},
        {"title": "Prime Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["prime"], "last_watched": "2026-05-01T00:00:00"},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx):
        # Dropdown offers a source filter.
        resp = client.get("/history")
        assert b"All sources" in resp.data

        # Filtering by provider keeps only that source.
        resp = client.get("/history?platform=netflix")
        assert b"Netflix Pick" in resp.data
        assert b"Prime Pick" not in resp.data

        # Recent sort puts the most recently watched first.
        html = client.get("/history?sort=recent").data.decode()
        assert html.index("Prime Pick") < html.index("Netflix Pick")


def test_recent_sort_uses_real_plays_not_the_downloads_list_date(client, tmp_path, monkeypatch):
    """Downloads-list titles carry the setup run's time, which is not when they were watched."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Qlist Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["manual"], "last_watched": "2026-10-06T09:16:43"},
        {"title": "Qboth Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["manual", "prime"], "last_watched": "2026-10-06T09:16:43"},
        {"title": "Qreal Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-05-01T00:00:00"},
    ]
    played = {("Qboth Pick", "movie"): "2026-02-01T00:00:00"}
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web.event_store.last_played", return_value=played):
        html = client.get("/history?sort=recent").data.decode()
    assert html.index("Qreal Pick") < html.index("Qboth Pick") < html.index("Qlist Pick")


def test_archive_shows_no_date_for_a_max_title(client, tmp_path, monkeypatch):
    """A Max watch carries the import time, which can read as tomorrow; only real dates show."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Qmax Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["hbo"], "last_watched": "2026-10-18T01:03:00"},
        {"title": "Qreal Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-05-01T00:00:00"},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web.event_store.last_played", return_value={}):
        html = client.get("/history").data.decode()
    assert "2026-05-01" in html
    assert "2026-10-18" not in html


def test_recent_sort_keeps_types_apart_and_trusts_merged_real_dates(client, tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        # Same name as a show watched in September; this film was watched in January.
        {"title": "Qbreathe Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-01-01T00:00:00"},
        {"title": "Qmay Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-05-01T00:00:00"},
        # Merged aliases: the index holds the later, real date; the lookup only knows the first name.
        {"title": "Qedge Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-09-01T00:00:00"},
    ]
    played = {("Qbreathe Pick", "movie"): "2026-01-01T00:00:00", ("Qbreathe Pick", "tv"): "2026-09-15T00:00:00",
              ("Qmay Pick", "movie"): "2026-05-01T00:00:00", ("Qedge Pick", "movie"): "2026-01-02T00:00:00"}
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web.event_store.last_played", return_value=played):
        html = client.get("/history?sort=recent").data.decode()
    assert html.index("Qedge Pick") < html.index("Qmay Pick") < html.index("Qbreathe Pick")


def test_recent_sort_ignores_the_seen_it_mark_date_on_a_watched_title(client, tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, add_to_archive

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    add_to_archive(db, "Qold Pick", "movie", tmdb_id=None, watched_at="")  # a Seen It mark
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Qold Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2022-01-01T00:00:00"},
        {"title": "Qnew Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-05-01T00:00:00"},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web.event_store.last_played", return_value={}):
        html = client.get("/history?sort=recent").data.decode()
    assert html.index("Qnew Pick") < html.index("Qold Pick")


def test_recent_sort_counts_app_marked_watches_and_puts_undated_marks_last(client, tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, add_to_archive

    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    add_to_archive(db, "Qgrey Pick", "movie", watched_at="2026-09-13T05:39:51+00:00")
    add_to_archive(db, "Qseen Pick", "movie", watched_at="")
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Qmarch Pick", "content_type": "movie", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-03-01T00:00:00"},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web.event_store.last_played", return_value={}):
        html = client.get("/history?sort=recent").data.decode()
    assert html.index("Qgrey Pick") < html.index("Qmarch Pick") < html.index("Qseen Pick")


def test_history_merges_manual_provenance_into_existing_entry(client, tmp_path, monkeypatch):
    """Issue #37 review: a manual watch of an already-indexed title folds its
    'manual' source into the existing row instead of being dropped."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, add_to_archive

    db = str(tmp_path / "test.db")
    init_db(db)
    add_to_archive(db, "Imported Show", "tv", source="web")
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Imported Show", "content_type": "tv", "tmdb_id": None,
         "platforms": ["netflix"], "last_watched": "2026-01-01T00:00:00"},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx):
        # The manual source filter now finds the already-indexed title.
        assert b"Imported Show" in client.get("/history?platform=manual").data
        # The original source is still present (no in-place mutation of the cache).
        resp = client.get("/history?platform=netflix")
        assert b"Imported Show" in resp.data
        # Still a single row, not a duplicate.
        assert resp.data.count(b"hist-2") == 0


def test_history_keeps_distinct_manual_entries_with_different_tmdb_ids(client, tmp_path, monkeypatch):
    """Review fix: two manual rows sharing a title/type but with different TMDB
    ids (e.g. remakes) must stay distinct, not collapse via a title-only key."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, add_to_archive

    db = str(tmp_path / "test.db")
    init_db(db)
    add_to_archive(db, "The Office", "tv", tmdb_id=2316)   # US
    add_to_archive(db, "The Office", "tv", tmdb_id=2996)   # UK remake
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = []
    with patch("recommender.web._get_context", return_value=mock_ctx):
        resp = client.get("/history?platform=manual&per_page=120")
        # Two separate list rows (hist-2 only appears with a second item)...
        assert b"hist-2" in resp.data
        # ...and not a spurious third.
        assert b"hist-3" not in resp.data


def test_consolidate_providers_groups_variants():
    """Issue #36: granular TMDB provider names collapse to one entry per brand."""
    from recommender.web import _consolidate_providers

    out = _consolidate_providers([
        "Netflix", "Netflix Standard with Ads",
        "Amazon Prime Video", "Amazon Prime Video with Ads", "Freevee Amazon Channel",
        "Paramount+ Amazon Channel", "Apple TV+",
    ])
    assert out == ["Netflix", "Amazon Prime Video", "Freevee", "Paramount+", "Apple TV+"]


def test_history_rating_filter(client, tmp_path, monkeypatch):
    """Issue #36: filter the archive by rating status."""
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, rate_title

    db = str(tmp_path / "test.db")
    init_db(db)
    rate_title(db, "Liked Movie", "movie", "liked")
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Liked Movie", "content_type": "movie", "tmdb_id": None,
         "platforms": [], "last_watched": ""},
        {"title": "Unrated Movie", "content_type": "movie", "tmdb_id": None,
         "platforms": [], "last_watched": ""},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx):
        resp = client.get("/history?rating=liked")
        assert b"Liked Movie" in resp.data
        assert b"Unrated Movie" not in resp.data

        resp = client.get("/history?rating=unrated")
        assert b"Unrated Movie" in resp.data
        assert b"Liked Movie" not in resp.data


def test_history_pagination_url_encodes_query(client):
    from unittest.mock import MagicMock, patch

    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": f"Law & Order Case {i:02d}", "content_type": "tv", "tmdb_id": None}
        for i in range(61)
    ]

    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web._load_user_state") as mock_user_state, \
         patch("recommender.web.user_store.list_manual_archive", return_value=[]):
        user_state = MagicMock()
        user_state.get_rating.return_value = None
        mock_user_state.return_value = user_state
        resp = client.get("/history?q=law+%26+order&per_page=30")

    assert resp.status_code == 200
    assert b"page=2" in resp.data
    assert b"q=law+%26+order" in resp.data


class TestArchiveAdd:
    """Manual archive add: TMDB resolution and stale-flag behavior."""

    def _post(self, client, title: str, content_type: str = "tv"):
        return client.post("/archive/add", data={
            **_csrf_form(),
            "title": title,
            "content_type": content_type,
        })

    def test_strong_match_stores_tmdb_id(self, client, tmp_path, monkeypatch):
        """When TMDB resolves with high confidence, tmdb_id is persisted."""
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.resolve_title_confident.return_value = (12345, "tv")
            resp = self._post(client, "Next Gen Chef")

        assert resp.status_code == 200
        entries = list_manual_archive(db)
        assert len(entries) == 1
        assert entries[0]["tmdb_id"] == 12345

    def test_weak_match_succeeds_without_bad_tmdb_id(self, client, tmp_path, monkeypatch):
        """When TMDB returns no confident match, the entry is saved without a tmdb_id."""
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.resolve_title_confident.return_value = (None, "tv")
            resp = self._post(client, "Ambiguous Title")

        assert resp.status_code == 200
        entries = list_manual_archive(db)
        assert len(entries) == 1
        assert entries[0]["tmdb_id"] is None

    def test_tmdb_error_still_saves_entry(self, client, tmp_path, monkeypatch):
        """A TMDB API failure is swallowed; the entry is saved without a tmdb_id."""
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.resolve_title_confident.side_effect = RuntimeError("network error")
            resp = self._post(client, "Some Show")

        assert resp.status_code == 200
        entries = list_manual_archive(db)
        assert len(entries) == 1
        assert entries[0]["tmdb_id"] is None

    def test_stale_flag_is_set_after_add(self, client, tmp_path, monkeypatch):
        """Profile stale flag is touched after any manual archive add."""
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        stale_flag = tmp_path / ".profile_stale"
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(stale_flag))

        resp = self._post(client, "Any Show")

        assert resp.status_code == 200
        assert stale_flag.exists()

    def test_strong_match_fetches_and_caches_detail_json(self, client, tmp_path, monkeypatch):
        """After a strong TMDB match, detail JSON is fetched and cached for immediate overview/poster use."""
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        cache_dir = tmp_path / "tmdb"
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")
        monkeypatch.setattr("config.CACHE_DIR", str(cache_dir))
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        detail_data = {"overview": "A cooking competition.", "poster_path": "/abc.jpg"}

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            instance = MockClient.return_value
            instance.resolve_title_confident.return_value = (12345, "tv")
            instance._load_cache.return_value = None
            instance._fetch_details.return_value = detail_data
            self._post(client, "Next Gen Chef")
            instance._fetch_details.assert_called_once_with(12345, "tv")
            instance._save_cache.assert_called_once_with("tv", 12345, detail_data)

    def test_no_llm_called_from_archive_add(self, client, tmp_path, monkeypatch):
        """No LLM enrichment is triggered from the archive add request path."""
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        with patch("recommender.llm.create_client") as mock_llm:
            self._post(client, "Some Show")

        mock_llm.assert_not_called()


class TestArchiveResolve:
    def _post(self, client, title="The Bear", content_type="tv"):
        return client.post("/archive/resolve", data={
            **_csrf_form(),
            "title": title,
            "content_type": content_type,
        })

    def test_missing_title_returns_400(self, client):
        resp = self._post(client, title="")
        assert resp.status_code == 400

    def test_no_api_key_renders_unmatched_only_state(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")

        resp = self._post(client)
        assert resp.status_code == 200
        assert b"no API key configured" in resp.data

    def test_renders_candidates_with_watchlist_conflict(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title
        from recommender.tmdb_client import DisambiguationCandidate, DisambiguationResult

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "The Bear", "tv", tmdb_id=194583)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.get_disambiguation_candidates.return_value = DisambiguationResult(
                candidates=[DisambiguationCandidate(
                    tmdb_id=194583, content_type="tv", title="The Bear",
                    year=2022, poster_path=None, score=90.0,
                )],
            )
            resp = self._post(client)

        assert resp.status_code == 200
        assert b"Already on your watchlist" in resp.data

    def test_candidate_carries_the_fields_that_separate_lookalikes(self, client, tmp_path, monkeypatch):
        """A title and a year cannot tell two Drishyams apart; language, the
        original title and the overview can."""
        from recommender.user_store import init_db
        from recommender.tmdb_client import DisambiguationCandidate, DisambiguationResult

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.get_disambiguation_candidates.return_value = DisambiguationResult(
                candidates=[DisambiguationCandidate(
                    tmdb_id=302156, content_type="movie", title="Drishyam",
                    year=2015, poster_path="/x.jpg", score=90.0,
                    overview="A commoner channels his knowledge of action films.",
                    original_title="दृश्यम्",
                    original_language="hi", vote_average=7.5, vote_count=507,
                )],
            )
            resp = self._post(client)

        assert resp.status_code == 200
        body = resp.data.decode()
        assert "A commoner channels his knowledge of action films." in body
        assert "दृश्यम्" in body
        assert "HI" in body
        assert "themoviedb.org/movie/302156" in body

    def test_original_title_is_omitted_when_it_matches_the_display_title(self, client, tmp_path, monkeypatch):
        """Otherwise every English-language row prints its own name twice."""
        from recommender.user_store import init_db
        from recommender.tmdb_client import DisambiguationCandidate, DisambiguationResult

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.get_disambiguation_candidates.return_value = DisambiguationResult(
                candidates=[DisambiguationCandidate(
                    tmdb_id=194583, content_type="tv", title="The Bear",
                    year=2022, poster_path=None, score=90.0,
                    original_title="The Bear", original_language="en",
                )],
            )
            resp = self._post(client)

        assert resp.status_code == 200
        assert resp.data.decode().count("candidate-original") == 0

    def test_renders_candidates_already_in_watch_history(self, client, tmp_path, monkeypatch):
        """A title already present in the ingested watch_index (not the SQL
        tables) must still be flagged, or the modal misses most real
        already-watched titles from platform ingestion/rebuilds."""
        from recommender.user_store import init_db
        from recommender.tmdb_client import DisambiguationCandidate, DisambiguationResult

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")

        mock_ctx = MagicMock()
        mock_ctx.watch_index.entries = [
            {"title": "1917", "content_type": "movie", "tmdb_id": 530915, "platforms": ["manual"]},
        ]

        with patch("recommender.tmdb_client.TmdbClient") as MockClient, \
             patch("recommender.web._get_context", return_value=mock_ctx):
            MockClient.return_value.get_disambiguation_candidates.return_value = DisambiguationResult(
                candidates=[DisambiguationCandidate(
                    tmdb_id=530915, content_type="movie", title="1917",
                    year=2019, poster_path=None, score=90.0,
                )],
            )
            resp = self._post(client, title="1917", content_type="movie")

        assert resp.status_code == 200
        assert b"Already in your watch history" in resp.data
        assert b"Add anyway" in resp.data

    def test_both_searches_failing_shows_error_state(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db
        from recommender.tmdb_client import DisambiguationResult

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            MockClient.return_value.get_disambiguation_candidates.return_value = DisambiguationResult(
                candidates=[], hinted_type_failed=True, alternate_type_failed=True,
            )
            resp = self._post(client)

        assert resp.status_code == 200
        assert b"TMDB lookup failed" in resp.data


class TestArchiveConfirm:
    def _post(self, client, **overrides):
        data = {
            **_csrf_form(),
            "title": "The Bear",
            "content_type": "tv",
            "resolution": "add",
            "tmdb_id": "194583",
        }
        data.update(overrides)
        return client.post("/archive/confirm", data=data)

    def test_missing_title_returns_400(self, client):
        resp = self._post(client, title="")
        assert resp.status_code == 400

    def test_add_without_tmdb_id_returns_400(self, client):
        resp = self._post(client, tmdb_id="")
        assert resp.status_code == 400

    def test_invalid_resolution_returns_400(self, client):
        resp = self._post(client, resolution="bogus")
        assert resp.status_code == 400

    def test_unmatched_saves_with_no_tmdb_id(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        resp = self._post(client, resolution="unmatched", tmdb_id="")

        assert resp.status_code == 200
        entries = list_manual_archive(db)
        assert len(entries) == 1
        assert entries[0]["tmdb_id"] is None

    def test_add_fetches_canonical_title_before_saving(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "test-key")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        with patch("recommender.tmdb_client.TmdbClient") as MockClient:
            instance = MockClient.return_value
            instance._load_cache.return_value = None
            instance._fetch_details.return_value = {"name": "The Bear (Canonical)"}
            resp = self._post(client, title="the bear typo")

        assert resp.status_code == 200
        entries = list_manual_archive(db)
        assert len(entries) == 1
        assert entries[0]["title"] == "The Bear (Canonical)"

    def test_mark_watched_moves_from_watchlist_to_archive(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title, list_saved_titles, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "The Bear", "tv", tmdb_id=194583)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".profile_stale"))

        resp = self._post(client, resolution="mark_watched")

        assert resp.status_code == 200
        assert list_saved_titles(db) == []
        assert len(list_manual_archive(db)) == 1

    def test_stale_flag_touched_after_confirm(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db

        db = str(tmp_path / "test.db")
        init_db(db)
        stale_flag = tmp_path / ".profile_stale"
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(stale_flag))

        self._post(client, resolution="unmatched", tmdb_id="")

        assert stale_flag.exists()


class TestHistoryTmdbOverview:
    """Archive/history page shows TMDB overview when enrichment text is absent."""

    def test_tmdb_overview_shown_when_no_enrichment(self, client, tmp_path, monkeypatch):
        import json

        tmdb_id = 99001
        content_type = "tv"
        cache_dir = tmp_path / "tmdb" / content_type
        cache_dir.mkdir(parents=True)
        (cache_dir / f"{tmdb_id}.json").write_text(json.dumps({
            "overview": "A cooking competition for the next generation.",
            "poster_path": None,
        }))
        monkeypatch.setattr("config.CACHE_DIR", str(tmp_path / "tmdb"))

        mock_ctx = MagicMock()
        mock_ctx.watch_index.entries = [{
            "title": "Next Gen Chef",
            "content_type": content_type,
            "tmdb_id": tmdb_id,
        }]

        with patch("recommender.web._get_context", return_value=mock_ctx), \
             patch("recommender.web._load_enrichments", return_value={}), \
             patch("recommender.web._load_user_state") as mock_user_state, \
             patch("recommender.web.user_store.list_manual_archive", return_value=[]):
            user_state = MagicMock()
            user_state.get_rating.return_value = None
            mock_user_state.return_value = user_state
            resp = client.get("/history")

        assert resp.status_code == 200
        assert b"next generation" in resp.data.lower()

    def test_get_tmdb_overview_returns_none_when_no_cache(self, tmp_path, monkeypatch):
        monkeypatch.setattr("config.CACHE_DIR", str(tmp_path / "tmdb"))

        from recommender.web import _get_tmdb_overview
        assert _get_tmdb_overview(99999, "tv") is None

    def test_get_tmdb_overview_returns_none_when_overview_empty(self, tmp_path, monkeypatch):
        import json

        cache_dir = tmp_path / "tmdb" / "tv"
        cache_dir.mkdir(parents=True)
        (cache_dir / "88888.json").write_text(json.dumps({"overview": ""}))
        monkeypatch.setattr("config.CACHE_DIR", str(tmp_path / "tmdb"))

        from recommender.web import _get_tmdb_overview
        assert _get_tmdb_overview(88888, "tv") is None


class TestArchiveDisambiguatePartial:
    def _render(self, **overrides):
        from recommender.web import app
        defaults = dict(
            title="The Bear", content_type="tv",
            api_key_missing=False, both_failed=False,
            hinted_type_failed=False, alternate_type_failed=False,
            candidates=[],
        )
        defaults.update(overrides)
        with app.test_request_context():
            from flask import render_template
            return render_template("_archive_disambiguate.html", **defaults)

    def test_renders_plain_candidate_with_add_button(self):
        html = self._render(candidates=[{
            "tmdb_id": 194583, "content_type": "tv", "title": "The Bear",
            "year": 2022, "poster_path": None, "conflict": None,
        }])
        assert "The Bear" in html
        assert "2022" in html
        assert "value=\"add\"" in html

    def test_only_top_ranked_candidate_gets_primary_emphasis(self):
        """Candidates are already rank-ordered by score; only the top match
        should read as the loud, primary action - the rest are secondary
        so five equally emphasized buttons don't compete for attention."""
        html = self._render(candidates=[
            {"tmdb_id": 1, "content_type": "tv", "title": "First", "year": 2020,
             "poster_path": None, "conflict": None},
            {"tmdb_id": 2, "content_type": "tv", "title": "Second", "year": 2019,
             "poster_path": None, "conflict": None},
            {"tmdb_id": 3, "content_type": "tv", "title": "Third", "year": 2018,
             "poster_path": None, "conflict": None},
        ])
        assert html.count('class="btn-primary"') == 1
        assert html.count('class="btn-ghost"', html.index("candidate-list")) >= 2

    def test_modal_has_scrollable_body_and_pinned_footer(self):
        """Search-again/save-unmatched must live outside the scrollable
        candidate region so they stay reachable in a long candidate list."""
        html = self._render(candidates=[{
            "tmdb_id": 194583, "content_type": "tv", "title": "The Bear",
            "year": 2022, "poster_path": None, "conflict": None,
        }])
        assert "modal-scroll" in html
        assert "modal-footer" in html
        scroll_start = html.index("modal-scroll")
        footer_start = html.index("modal-footer")
        unmatched_start = html.index("save as unmatched")
        assert scroll_start < footer_start < unmatched_start

    def test_renders_watchlist_conflict_with_mark_watched_button(self):
        html = self._render(candidates=[{
            "tmdb_id": 194583, "content_type": "tv", "title": "The Bear",
            "year": 2022, "poster_path": None,
            "conflict": {"source": "watchlist", "title": "The Bear"},
        }])
        assert "Already on your watchlist" in html
        assert "value=\"mark_watched\"" in html

    def test_watchlist_conflict_does_not_offer_add_button(self):
        """A watchlist conflict must only offer mark_watched, never a fresh add -
        clicking Add would leave the same (content_type, tmdb_id) in both
        saved_titles and manual_archive_entries."""
        html = self._render(candidates=[{
            "tmdb_id": 194583, "content_type": "tv", "title": "The Bear",
            "year": 2022, "poster_path": None,
            "conflict": {"source": "watchlist", "title": "The Bear"},
        }])
        assert "value=\"add\"" not in html

    def test_renders_watch_history_conflict_with_add_anyway_label(self):
        html = self._render(candidates=[{
            "tmdb_id": 530915, "content_type": "movie", "title": "1917",
            "year": 2019, "poster_path": None,
            "conflict": {"source": "watched", "title": "1917"},
        }])
        assert "Already in your watch history" in html
        assert "Add anyway" in html
        assert "value=\"mark_watched\"" not in html

    def test_renders_archive_conflict_with_update_watched_date_label(self):
        html = self._render(candidates=[{
            "tmdb_id": 194583, "content_type": "tv", "title": "The Bear",
            "year": 2022, "poster_path": None,
            "conflict": {"source": "archive", "title": "The Bear"},
        }])
        assert "Already in your archive" in html
        assert "Update watched date" in html

    def test_renders_no_api_key_message(self):
        html = self._render(api_key_missing=True)
        assert "no API key configured" in html

    def test_renders_both_failed_message(self):
        html = self._render(both_failed=True)
        assert "TMDB lookup failed" in html

    def test_renders_no_matches_message_when_search_succeeded_with_zero_results(self):
        html = self._render(candidates=[])
        assert "No matches found" in html

    def test_unmatched_button_always_present(self):
        html = self._render()
        assert "value=\"unmatched\"" in html
        assert "save as unmatched" in html


class TestFollowFromTitlePage:
    """The title page is the only place intent can be recorded without a signal."""

    def _page(self, monkeypatch, tracking_rows, snapshot, content_type="tv"):
        from recommender.tmdb_client import TmdbMetadata

        meta = TmdbMetadata(tmdb_id=274479, content_type=content_type, title="Lynley")
        monkeypatch.setattr(web, "_load_enrichments", lambda: {})
        monkeypatch.setattr(web, "_ensure_user_store_once", lambda: None)
        monkeypatch.setattr(web.user_store, "list_show_tracking", lambda _db: tracking_rows)
        monkeypatch.setattr(web.show_tracker, "load_snapshot", lambda _dir, _id: snapshot)
        user_state = MagicMock()
        user_state.is_manually_watched.return_value = True
        user_state.is_in_watchlist.return_value = False
        user_state.is_dismissed.return_value = False
        user_state.get_rating.return_value = None
        monkeypatch.setattr(web, "_load_user_state", lambda: user_state)
        monkeypatch.setattr(web, "_get_context", lambda: MagicMock(
            tmdb_client=MagicMock(get_cached_by_id=lambda tmdb_id, ct: meta),
            watch_index=MagicMock(tmdb_keys={(content_type, 274479)}),
        ))

    def test_untracked_show_offers_the_season_it_would_start_from(self, client, monkeypatch):
        self._page(monkeypatch, [], {"seasons": [{"season_number": 1}]})

        html = client.get("/title/274479?type=tv").get_data(as_text=True)

        assert "+ Follow from S2" in html
        assert "/shows/follow-title" in html

    def test_followed_show_states_it_rather_than_offering_again(self, client, monkeypatch):
        self._page(
            monkeypatch,
            [{"tmdb_id": 274479, "state": "following", "tracking_from_season": 2}],
            {"seasons": [{"season_number": 1}]},
        )

        html = client.get("/title/274479?type=tv").get_data(as_text=True)

        assert "Following from S2" in html
        assert "+ Follow from" not in html

    def test_ignored_show_is_named_as_untracked_without_a_follow_button(
        self, client, monkeypatch,
    ):
        self._page(
            monkeypatch,
            [{"tmdb_id": 274479, "state": "ignored", "tracking_from_season": 2}],
            {"seasons": [{"season_number": 1}]},
        )

        html = client.get("/title/274479?type=tv").get_data(as_text=True)

        assert "Not tracked" in html
        assert "/shows/follow-title" not in html

    def test_no_control_without_a_snapshot_to_derive_a_season_from(self, client, monkeypatch):
        self._page(monkeypatch, [], None)

        html = client.get("/title/274479?type=tv").get_data(as_text=True)

        assert "/shows/follow-title" not in html

    def test_movies_are_never_offered_a_follow_control(self, client, monkeypatch):
        self._page(monkeypatch, [], {"seasons": [{"season_number": 1}]}, content_type="movie")

        html = client.get("/title/274479?type=movie").get_data(as_text=True)

        assert "/shows/follow-title" not in html

    def test_htmx_follow_swaps_the_button_for_the_followed_state(self, client, monkeypatch):
        archive = [{"tmdb_id": 274479, "title": "Lynley S1", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web, "_ensure_user_store_once", lambda: None)
        monkeypatch.setattr(web.show_tracker, "load_snapshot", lambda _dir, _id: {
            "title": "Lynley", "seasons": [{"season_number": 1}],
        })
        monkeypatch.setattr(web.user_store, "follow_show", MagicMock())
        # The row the follow just wrote, as the re-read would see it.
        monkeypatch.setattr(web.user_store, "list_show_tracking", lambda _db: [
            {"tmdb_id": 274479, "state": "following", "tracking_from_season": 2},
        ])

        response = client.post(
            "/shows/follow-title",
            data=_csrf_form(tmdb_id="274479"),
            headers={"HX-Request": "true"},
        )

        html = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Following from S2" in html
        assert "+ Follow from" not in html

    def test_no_javascript_follow_still_lands_back_on_the_title_page(self, client, monkeypatch):
        archive = [{"tmdb_id": 274479, "title": "Lynley S1", "content_type": "tv"}]
        monkeypatch.setattr(web, "_show_page_data", lambda: (archive, [], _show_sections()))
        monkeypatch.setattr(web.show_tracker, "load_snapshot", lambda _dir, _id: {
            "title": "Lynley", "seasons": [{"season_number": 1}],
        })
        monkeypatch.setattr(web.user_store, "follow_show", MagicMock())

        response = client.post("/shows/follow-title", data=_csrf_form(tmdb_id="274479"))

        assert response.status_code == 303
        assert response.headers["Location"].endswith("/title/274479?type=tv")


# ── Find page ─────────────────────────────────────────────────────────────────

class FindTestSupport:
    """Shared builders and the healthy-environment fixture for the Find tests.

    Not a test class: the two Find classes below mix it in instead of
    inheriting from each other, so no test is collected twice.
    """

    @staticmethod
    def _results(criteria, rows=(), **flags):
        from datetime import date
        from recommender.catalog_finder import FindResults
        return FindResults(criteria=criteria, release_start=date(2026, 3, 12),
                           release_end=date(2026, 9, 12), rows=tuple(rows), **flags)

    @staticmethod
    def _row(tmdb_id=1, content_type="movie", in_theaters=False, **overrides):
        from recommender.catalog_finder import FindRow
        from recommender.tmdb_client import CatalogTitle
        fields = dict(tmdb_id=tmdb_id, content_type=content_type, title=f"Title {tmdb_id}", year=2026,
                      poster_path=f"/p{tmdb_id}.jpg", overview=f"Overview {tmdb_id}",
                      vote_average=8.2, vote_count=340)
        fields.update(overrides)
        return FindRow(title=CatalogTitle(**fields), in_theaters=in_theaters)

    @pytest.fixture
    def find_env(self, monkeypatch, tmp_path):
        """Healthy environment: key set, watch index present, finder stubbed and recorded."""
        index_path = tmp_path / "watch_index.json"
        index_path.write_text('[{"tmdb_id": 500, "title": "Seen Film", "content_type": "movie"}]')
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "test-key")
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(index_path))
        monkeypatch.setattr(web.config, "FIND_CACHE_DIR", str(tmp_path / "find"))
        monkeypatch.setattr(web.config, "CACHE_DIR", str(tmp_path / "tmdb"))

        # The Find page must never touch the recommendation pipeline.
        def forbidden(*_a, **_k):
            raise AssertionError("Find must not use the recommendation pipeline")
        monkeypatch.setattr(web, "_get_context", forbidden)
        monkeypatch.setattr(web, "_build_context", forbidden)
        monkeypatch.setattr(web, "create_client", forbidden)
        monkeypatch.setattr(web, "load_structured_profile", forbidden)

        calls = {"finder": [], "wi_load": [], "user_state": 0}
        real_load = web.wi.load

        def recording_load(path):
            calls["wi_load"].append(path)
            return real_load(path)
        monkeypatch.setattr(web.wi, "load", recording_load)

        class _UserState:
            def is_manually_watched(self, meta):
                return False

            def is_in_watchlist(self, meta):
                return False

            def is_dismissed(self, meta):
                return False

        def fake_user_state():
            calls["user_state"] += 1
            return _UserState()
        monkeypatch.setattr(web, "_load_user_state", fake_user_state)

        def fake_finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            calls["finder"].append({
                "tmdb": tmdb, "watch_index": watch_index, "user_state": user_state,
                "criteria": criteria, "cache_dir": cache_dir, **kwargs,
            })
            return self._results(criteria, rows=[self._row(1), self._row(2)], next_cursor="1.12")
        monkeypatch.setattr(web, "find_unwatched_titles", fake_finder)
        return calls


class TestFind(FindTestSupport):
    """GET /find: deterministic, LLM-free, validated criteria, explicit errors."""

    def test_bare_find_uses_movie_last_six_months(self, client, find_env):
        from recommender.catalog_finder import FindCriteria
        resp = client.get("/find")
        assert resp.status_code == 200
        assert len(find_env["finder"]) == 1
        assert find_env["finder"][0]["criteria"] == FindCriteria(content_type="movie", period="6m")

    def test_valid_query_is_passed_through(self, client, find_env):
        from recommender.catalog_finder import FindCriteria
        client.get("/find?type=tv&period=1y&genre=crime&keyword=heist&rating=7.5&sort=newest")
        crit = find_env["finder"][0]["criteria"]
        assert crit == FindCriteria(content_type="tv", period="1y", genre="crime",
                                    keyword="heist", min_rating=7.5, sort="newest")

    def test_every_sort_key_is_accepted_and_unknown_reverts_to_rating(self, client, find_env):
        from recommender.catalog_finder import SORT_OPTIONS
        for key, _label in SORT_OPTIONS:
            client.get(f"/find?sort={key}")
            assert find_env["finder"][-1]["criteria"].sort == key
        client.get("/find?sort=revenue.desc")
        assert find_env["finder"][-1]["criteria"].sort == "rating"

    def test_every_period_and_rating_key_is_accepted(self, client, find_env):
        from recommender.catalog_finder import PERIOD_OPTIONS, RATING_OPTIONS
        for key, _label in PERIOD_OPTIONS:
            client.get(f"/find?period={key}")
            assert find_env["finder"][-1]["criteria"].period == key
        for key, _label, value in RATING_OPTIONS:
            client.get(f"/find?rating={key}")
            assert find_env["finder"][-1]["criteria"].min_rating == value

    def test_unknown_values_revert_to_defaults(self, client, find_env):
        from recommender.catalog_finder import FindCriteria
        client.get("/find?type=anime&period=99y&genre=<script>&rating=9.9&keyword=%20%20")
        assert find_env["finder"][0]["criteria"] == FindCriteria()

    def test_genre_must_be_valid_for_the_selected_type(self, client, find_env):
        client.get("/find?type=movie&genre=kids")        # kids is TV-only
        assert find_env["finder"][0]["criteria"].genre is None
        client.get("/find?type=tv&genre=kids")
        assert find_env["finder"][1]["criteria"].genre == "kids"
        client.get("/find?type=movie&genre=Crime")
        assert find_env["finder"][2]["criteria"].genre == "crime"

    def test_keyword_is_trimmed_and_capped_at_80_characters(self, client, find_env):
        long = "k" * 120
        client.get(f"/find?keyword=%20{long}%20")
        assert find_env["finder"][0]["criteria"].keyword == "k" * 80

    def test_uses_watch_index_and_user_state_directly(self, client, find_env):
        from recommender.tmdb_client import TmdbClient
        client.get("/find")
        assert find_env["wi_load"] == [web.config.WATCH_INDEX_PATH]
        assert find_env["user_state"] == 1
        call = find_env["finder"][0]
        assert call["watch_index"].is_watched(type("M", (), {"tmdb_id": 500, "content_type": "movie", "title": "Seen Film"})())
        assert isinstance(call["tmdb"], TmdbClient)
        assert call["tmdb"].api_key == "test-key"
        assert call["cache_dir"] == web.config.FIND_CACHE_DIR

    def test_missing_watch_index_sends_you_to_first_run_setup(self, client, find_env, monkeypatch, tmp_path):
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(tmp_path / "missing.json"))
        with patch("recommender.tmdb_client.requests.get", side_effect=AssertionError("no TMDB")):
            resp = client.get("/find")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/settings#get-started")
        assert find_env["finder"] == []

    @pytest.mark.parametrize("payload", ["{not json", "{}", "[1, 2]", '{"a": 1}', "null"])
    def test_corrupt_watch_index_says_run_setup(self, client, find_env, monkeypatch, tmp_path, payload):
        bad = tmp_path / "bad.json"
        bad.write_text(payload)
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(bad))
        with patch("recommender.tmdb_client.requests.get", side_effect=AssertionError("no TMDB")):
            resp = client.get("/find")
        assert resp.status_code == 200
        assert "Run ./recommend setup" in resp.get_data(as_text=True)
        assert find_env["finder"] == []

    def test_missing_api_key_is_a_distinct_message(self, client, find_env, monkeypatch):
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "")
        body = client.get("/find").get_data(as_text=True)
        assert "TMDB_API_KEY" in body
        assert "Run ./recommend setup" not in body
        assert find_env["finder"] == []

    def test_unknown_keyword_is_a_distinct_message(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, keyword_missing=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find?keyword=zzzz").get_data(as_text=True)
        assert "zzzz" in body
        assert "No exact TMDB keyword" in body
        assert "No unwatched" not in body

    def test_tmdb_failure_is_a_distinct_message_without_leaking_the_request(self, client, find_env, monkeypatch, caplog):
        import requests

        def finder(*_a, **_k):
            raise requests.ConnectionError("url: /3/discover/movie?api_key=test-key")
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        with caplog.at_level("WARNING", logger="recommender.web"):
            resp = client.get("/find")
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "TMDB request failed" in body
        assert "ConnectionError" in body
        assert "test-key" not in body and "api_key" not in body
        assert "test-key" not in caplog.text and "api_key" not in caplog.text
        assert "Run ./recommend setup" not in body

    def test_tmdb_http_error_reports_status_only(self, client, find_env, monkeypatch):
        import requests
        response = requests.Response()
        response.status_code = 503

        def finder(*_a, **_k):
            raise requests.HTTPError("TMDB HTTP 503 for discover/movie", response=response)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert "TMDB request failed" in body and "503" in body

    def test_tmdb_rate_limit_on_discover_is_a_distinct_message(self, client, find_env, monkeypatch):
        from recommender.tmdb_client import TmdbRateLimitError

        def finder(*_a, **_k):
            raise TmdbRateLimitError(12.0)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert "TMDB rate limit" in body
        assert "TMDB request failed" not in body

    def test_empty_results_is_a_distinct_message(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[], catalog_exhausted=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert "No unwatched" in body
        assert "No exact TMDB keyword" not in body

    def test_now_playing_rate_limit_is_a_visible_warning_with_results(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[self._row(1)], now_playing_rate_limited=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert "Title 1" in body
        assert "rate limit" in body.lower()
        assert "cinema" in body.lower()

    def test_no_llm_or_context_construction(self, client, find_env):
        # find_env installs raising stubs for _get_context/create_client/load_structured_profile.
        resp = client.get("/find?type=tv&period=30d")
        assert resp.status_code == 200


class TestFindRendering(FindTestSupport):
    """The narrow page: one GET form, batches of 10 cards, a Where to watch link and Save per card, Show more."""

    def test_form_has_the_complete_filter_set_and_nothing_more(self, client, find_env):
        from recommender.catalog_finder import PERIOD_OPTIONS, RATING_OPTIONS
        from recommender.tmdb_client import MOVIE_GENRE_IDS
        body = client.get("/find").get_data(as_text=True)

        assert 'method="get"' in body and 'action="/find"' in body
        assert 'name="type" value="movie"' in body and 'name="type" value="tv"' in body
        assert 'name="period"' in body and 'name="genre"' in body
        assert 'name="keyword"' in body and 'maxlength="80"' in body
        assert 'name="rating"' in body
        assert 'name="sort"' in body
        for key, label in (("rating", "TMDB rating"), ("newest", "Newest"), ("popular", "Most popular"), ("votes", "Most voted")):
            assert f'value="{key}"' in body and f">{label}<" in body
        assert "Show results" in body
        for key, label in PERIOD_OPTIONS:
            assert f'value="{key}"' in body and label in body
        for key, label, _v in RATING_OPTIONS:
            assert f'value="{key}"' in body and f">{label}<" in body
        for g in MOVIE_GENRE_IDS:
            assert f'value="{g}"' in body

        # Original language is a fixed list of saved IMDb-rated catalogues, not free text.
        from recommender.language_catalog import LANGUAGE_OPTIONS
        assert '<select name="language">' in body and '<option value="" selected>Any</option>' in body
        for code, label in LANGUAGE_OPTIONS:
            assert f'value="{code}"' in body and f">{label}<" in body
        # No natural language, provider, country, archive actions, or numbered paging.
        assert 'name="q"' not in body
        assert 'name="provider"' not in body
        assert 'name="country"' not in body
        assert "/archive/add" not in body
        assert "Next" not in body
        assert "Previous" not in body
        # No auto-submit layer on the form: filters run only on Show results.
        form = body[body.index('<form id="find-form"'):body.index("</form>")]
        assert "hx-" not in form and "onchange" not in form and "<script" not in form
        assert "Next" not in body and "Previous" not in body

    def test_form_reflects_the_selected_criteria(self, client, find_env):
        body = client.get("/find?type=tv&period=2y&genre=crime&keyword=heist&rating=8").get_data(as_text=True)
        assert 'value="tv" checked' in body
        assert 'value="2y" selected' in body
        assert 'value="crime" selected' in body
        assert 'value="heist"' in body
        assert 'value="8" selected' in body
        # TV genre list, not the movie one.
        assert 'value="kids"' in body

    def test_cards_show_poster_title_year_rating_votes_overview_and_where_to_watch(self, client, find_env, monkeypatch):
        rows = [
            self._row(1, in_theaters=True, title="Playing Now", year=2026, vote_average=8.4, vote_count=1234),
            self._row(2, title="Nobody Knows", poster_path=None, in_theaters=None),
            self._row(3, content_type="tv", title="A Series", in_theaters=None),
        ]

        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=rows)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)

        assert "https://image.tmdb.org/t/p/w342/p1.jpg" in body
        assert "Playing Now" in body and 'class="find-year">2026<' in body
        assert 'class="find-score-n">8.4<' in body and "TMDB · 1,234" in body
        assert "Overview 1" in body
        assert body.count('class="find-card"') == 3
        assert 'class="find-rank"><span>1</span>' in body
        # No provider lists on the page. One link per card carries where to watch.
        assert "find-chip" not in body and "JustWatch" not in body
        assert 'class="find-where" href="https://www.themoviedb.org/movie/1/watch?locale=US"' in body
        assert 'class="find-where" href="https://www.themoviedb.org/tv/3/watch?locale=US"' in body
        assert body.count('class="find-where"') == 3
        # In theaters only for the movie TMDB lists.
        assert body.count("In theaters") == 1

    def test_in_theaters_only_appears_when_flagged(self, client, find_env):
        # find_env rows default to in_theaters=False
        body = client.get("/find").get_data(as_text=True)
        assert "In theaters" not in body

    # ── Paging: the list keeps going batch by batch ──

    def test_shown_ids_are_excluded_and_carried_forward(self, client, find_env):
        body = client.get("/find?cursor=1.12&start=10&shown=7,8,9,x,-1,").get_data(as_text=True)
        assert find_env["finder"][0]["exclude"] == frozenset({7, 8, 9})
        more = body[body.index('class="find-more"'):]
        href = more[more.index('href="') + 6:]
        href = href[:href.index('"')].replace("&amp;", "&")
        assert "shown=7,8,9,1,2" in href
        assert "start=12" in href

    def test_shown_ids_ignore_non_ascii_digits_instead_of_failing(self, client, find_env):
        # str.isdigit() is true for superscripts and other Unicode digits that int() rejects.
        resp = client.get("/find?shown=%C2%B2,7,%D9%A3,8")   # ², 7, Arabic-Indic three, 8
        assert resp.status_code == 200
        assert find_env["finder"][0]["exclude"] == frozenset({7, 8})

    def test_shown_ids_are_capped_to_keep_the_url_bounded(self, client, find_env):
        ids = ",".join(str(i) for i in range(1000, 1400))
        body = client.get(f"/find?cursor=1.12&start=400&shown={ids}").get_data(as_text=True)
        assert len(find_env["finder"][0]["exclude"]) == 300
        assert 1399 in find_env["finder"][0]["exclude"] and 1000 not in find_env["finder"][0]["exclude"]

    def test_cursor_is_passed_to_the_finder(self, client, find_env):
        client.get("/find?period=1y&cursor=3.7")
        assert find_env["finder"][0]["cursor"] == "3.7"
        client.get("/find")
        assert find_env["finder"][1]["cursor"] is None

    def test_show_more_link_carries_criteria_cursor_and_running_count(self, client, find_env):
        body = client.get("/find?type=tv&period=2y&genre=crime&keyword=heist&rating=8").get_data(as_text=True)
        assert "Show more" in body
        more = body[body.index('class="find-more"'):]
        href = more[more.index('href="') + 6:]
        href = href[:href.index('"')].replace("&amp;", "&")
        assert href.startswith("/find?")
        for part in ("type=tv", "period=2y", "genre=crime", "keyword=heist", "rating=8", "cursor=1.12", "start=2", "sort=rating", "shown=1,2"):
            assert part in href, part
        # Progressive enhancement: HTMX appends, the bare link still works.
        assert 'hx-get="' in more and 'hx-swap="outerHTML"' in more

    def test_no_show_more_when_tmdb_is_exhausted(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[self._row(1)], next_cursor=None, catalog_exhausted=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert "Show more" not in body
        assert "end of the catalogue" in body.lower()

    def test_htmx_continuation_returns_only_the_next_batch(self, client, find_env):
        resp = client.get("/find?cursor=1.12&start=10", headers={"HX-Request": "true"})
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert '<form id="find-form"' not in body
        assert "<aside" not in body
        assert body.count('class="find-card') == 2
        assert "Show more" in body
        # Running numbers continue from where the page left off.
        assert ">11<" in body and ">12<" in body

    def test_plain_continuation_renders_the_full_page(self, client, find_env):
        body = client.get("/find?cursor=1.12&start=10").get_data(as_text=True)
        assert '<form id="find-form"' in body
        assert body.count('class="find-card') == 2
        assert ">11<" in body

    def test_bad_start_falls_back_to_zero(self, client, find_env):
        body = client.get("/find?start=abc").get_data(as_text=True)
        assert ">1<" in body
        body = client.get("/find?start=-4").get_data(as_text=True)
        assert ">1<" in body

    def test_htmx_continuation_error_returns_a_fragment_with_a_retry(self, client, find_env, monkeypatch):
        import requests

        def finder(*_a, **_k):
            raise requests.ConnectionError("down")
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        resp = client.get("/find?period=1y&cursor=1.12&start=10", headers={"HX-Request": "true"})
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "<html" not in body and "<aside" not in body and 'id="find-form"' not in body
        assert "TMDB request failed" in body
        assert 'class="find-more"' in body and "Try again" in body
        assert 'href="/find?period=1y&amp;cursor=1.12&amp;start=10"' in body

    def test_htmx_continuation_missing_index_redirects_the_page_to_setup(self, client, find_env, monkeypatch, tmp_path):
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(tmp_path / "gone.json"))
        resp = client.get("/find?cursor=1.12&start=10", headers={"HX-Request": "true"})
        assert resp.status_code == 204
        assert resp.headers["HX-Redirect"].endswith("/settings#get-started")

    def test_htmx_continuation_missing_key_returns_fragment(self, client, find_env, monkeypatch):
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "")
        body = client.get("/find?cursor=1.12&start=10", headers={"HX-Request": "true"}).get_data(as_text=True)
        assert "<html" not in body
        assert "TMDB_API_KEY" in body

    def test_htmx_continuation_keeps_the_now_playing_warning(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[self._row(11)], now_playing_rate_limited=True, next_cursor="2.0")
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find?cursor=1.12&start=10", headers={"HX-Request": "true"}).get_data(as_text=True)
        assert "<html" not in body
        assert "rate limit" in body.lower() and "cinema" in body.lower()
        assert body.count('class="find-card"') == 1 and "Show more" in body

    def test_htmx_continuation_keyword_missing_is_distinct(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, keyword_missing=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find?keyword=zzzz&cursor=1.12&start=10", headers={"HX-Request": "true"}).get_data(as_text=True)
        assert "No exact TMDB keyword" in body and "zzzz" in body
        assert "End of the catalogue" not in body

    def test_first_page_warning_is_not_rendered_twice(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[self._row(1)], now_playing_rate_limited=True)
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert body.lower().count("rate limit reached while reading cinema") == 1

    def test_htmx_first_load_still_renders_the_full_page(self, client, find_env):
        body = client.get("/find", headers={"HX-Request": "true"}).get_data(as_text=True)
        assert '<form id="find-form"' in body

    def test_no_cards_when_there_are_no_results(self, client, find_env, monkeypatch):
        def finder(tmdb, watch_index, user_state, criteria, cache_dir, **kwargs):
            return self._results(criteria, rows=[])
        monkeypatch.setattr(web, "find_unwatched_titles", finder)
        body = client.get("/find").get_data(as_text=True)
        assert 'class="find-card' not in body

    def test_find_is_in_desktop_discover_nav_and_mobile_more_sheet(self, client, find_env):
        body = client.get("/find").get_data(as_text=True)
        assert body.count('href="/find"') >= 2
        sidebar = body[body.index('<aside class="sidebar">'):body.index("</aside>")]
        discover = sidebar[sidebar.index("Discover"):sidebar.index("Library")]
        assert 'href="/find" title="Find" class="nav-link active"' in discover
        sheet = body[body.index('<div id="nav-more"'):body.index('class="nav-sheet-scrim"')]
        assert 'href="/find" class="nav-link active"' in sheet

    # ── Watchlist save on each card ──

    def test_each_card_has_a_save_form_that_works_without_javascript(self, client, find_env):
        body = client.get("/find?period=1y").get_data(as_text=True)
        assert body.count('class="find-save"') == 2
        card = body[body.index('id="find-wl-movie-1"'):body.index('id="find-wl-movie-2"')]
        assert 'action="/watchlist/save"' in card and 'method="post"' in card
        assert 'hx-post="/watchlist/save"' in card and 'hx-target="#find-wl-movie-1"' in card
        assert 'name="_csrf_token"' in card
        assert 'name="title" value="Title 1"' in card
        assert 'name="content_type" value="movie"' in card
        assert 'name="tmdb_id" value="1"' in card
        assert 'name="mode" value="toggle"' in card
        assert 'name="target_id" value="find-wl-movie-1"' in card
        assert 'name="redirect" value="/find?period=1y"' in card
        assert "Save" in card

    def test_overview_only_expands_on_hover_capable_devices(self, client, find_env):
        # On touch screens the first tap is a hover. Expanding there moves Save away.
        body = client.get("/find").get_data(as_text=True)
        rule = ".find-card:hover .find-overview"
        assert body.count(rule) == 1
        media = body.rindex("@media", 0, body.index(rule))
        assert body[media:body.index(rule)].startswith("@media (hover: hover)")

    def test_htmx_continuation_cards_also_carry_save_forms(self, client, find_env):
        body = client.get("/find?cursor=1.12&start=10", headers={"HX-Request": "true"}).get_data(as_text=True)
        assert body.count('class="find-save"') == 2

    def test_find_is_not_active_on_other_pages(self, client):
        body = client.get("/help").get_data(as_text=True)
        assert 'href="/find" title="Find" class="nav-link "' in body


def test_rating_label_names_the_source():
    from recommender.web import _rating_label
    assert _rating_label(8.24, "imdb") == "IMDb 8.2"
    assert _rating_label(7.1, "tmdb") == "TMDB 7.1"
    assert _rating_label(7.1, None) == "TMDB 7.1"
    assert _rating_label(0, "imdb") == ""


class _RecordingRegistry:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, label="job", **kwargs):
        self.submitted.append((fn, args, label))
        return f"job-{len(self.submitted)}"

    def get(self, job_id):
        return Job(id=job_id, label="x", status="done", started_at=0.0)


def test_imdb_refresh_starts_once_when_due_and_waits_for_the_check_window(monkeypatch):
    registry = _RecordingRegistry()
    monkeypatch.setattr(web, "job_registry", registry)
    monkeypatch.setattr(web, "_imdb_job_id", None)
    monkeypatch.setattr(web, "_imdb_next_check_at", 0.0)

    web._ensure_imdb_refresh()
    web._ensure_imdb_refresh()

    assert len(registry.submitted) == 1
    fn, args, label = registry.submitted[0]
    assert fn is web.imdb_ratings.refresh
    assert args == (web.config.IMDB_RATINGS_DB_PATH,)


def test_imdb_refresh_skips_a_fresh_copy(monkeypatch):
    registry = _RecordingRegistry()
    monkeypatch.setattr(web, "job_registry", registry)
    monkeypatch.setattr(web, "_imdb_job_id", None)
    monkeypatch.setattr(web, "_imdb_next_check_at", 0.0)
    monkeypatch.setattr(web.imdb_ratings, "refresh_is_due", lambda path: False)

    web._ensure_imdb_refresh()

    assert registry.submitted == []


@patch("recommender.web.job_registry")
@patch("recommender.web._get_context")
def test_status_reports_imdb_ratings_age(mock_get_context, mock_jobs, client):
    import gzip
    mock_get_context.return_value = MagicMock(watch_index=MagicMock(entries=[]))
    mock_jobs.running_jobs.return_value = []
    mock_jobs.recent_jobs.return_value = []

    assert client.get("/status").get_json()["imdb_ratings_refreshed_at"] is None

    def download(dest):
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("tconst\taverageRating\tnumVotes\ntt0000001\t7.0\t1000\n")
    web.imdb_ratings.refresh(web.config.IMDB_RATINGS_DB_PATH, download=download)

    assert client.get("/status").get_json()["imdb_ratings_refreshed_at"]


class TestFindLanguage(FindTestSupport):
    """GET /find?language=hi: the saved IMDb-rated list, filtered and sorted locally."""

    @pytest.fixture
    def language_env(self, find_env, monkeypatch, tmp_path):
        import json
        from recommender import catalog_finder, language_catalog
        monkeypatch.setattr(web, "find_unwatched_titles", catalog_finder.find_unwatched_titles)
        builds = []
        monkeypatch.setattr(web, "_ensure_language_list_build", lambda lang: builds.append(lang))
        cache = tmp_path / "find"
        cache.mkdir(exist_ok=True)

        def write(titles):
            rows = [{"tmdb_id": tid, "content_type": "movie", "title": name, "year": 2026,
                     "poster_path": None, "overview": "", "vote_average": 6.0, "vote_count": 4,
                     "release_date": "2026-08-01", "popularity": 1.0, "genre_ids": [18],
                     "imdb_id": f"tt{tid:07d}", "imdb_rating": rating, "imdb_votes": votes}
                    for tid, name, rating, votes in titles]
            language_catalog.list_path(cache, "hi").write_text(json.dumps(
                {"language": "hi", "built_at": "2026-10-03T06:00:00+00:00", "titles": rows}))
        return {"write": write, "builds": builds}

    def test_language_is_parsed_and_unknown_codes_are_dropped(self, client, find_env):
        client.get("/find?language=hi")
        client.get("/find?language=xx")
        assert [c["criteria"].language for c in find_env["finder"]] == ["hi", None]

    def test_hindi_list_renders_in_imdb_order_with_imdb_labels(self, client, language_env):
        language_env["write"]([(1, "Lower Rated", 7.1, 5000), (2, "Higher Rated", 8.2, 151638),
                               (3, "Too Few Votes", 9.3, 499)])

        body = client.get("/find?language=hi").get_data(as_text=True)

        assert body.index("Higher Rated") < body.index("Lower Rated")
        assert "Too Few Votes" not in body
        assert "IMDb · 151,638" in body
        assert "rated by IMDb" in body and "500 IMDb votes" in body
        assert "titles rated by more people rank higher" in body
        assert "List updated 3 Oct 2026" in body
        assert ">IMDb rating<" in body and "Minimum IMDb rating" in body
        assert language_env["builds"] == ["hi"]

    def test_show_more_keeps_the_language(self, client, language_env):
        language_env["write"]([(i, f"Film {i}", 8.0, 5000) for i in range(1, 15)])

        body = client.get("/find?language=hi").get_data(as_text=True)

        assert "language=hi" in body and "cursor=1.10" in body

    def test_missing_list_says_it_is_being_built(self, client, language_env):
        body = client.get("/find?language=hi").get_data(as_text=True)
        assert "list is being built" in body

    def test_keyword_with_language_is_refused_not_ignored(self, client, language_env):
        language_env["write"]([(1, "Film", 8.0, 5000)])
        body = client.get("/find?language=hi&keyword=heist").get_data(as_text=True)
        assert "Keyword search is not available with a language selected" in body
        assert "Film</a>" not in body

    def test_without_language_no_build_starts_and_labels_stay_tmdb(self, client, language_env):
        body = client.get("/find").get_data(as_text=True)
        assert language_env["builds"] == []
        assert ">TMDB rating<" in body and "Minimum TMDB rating" in body


def test_language_build_starts_once_when_due_and_waits_for_imdb(monkeypatch, tmp_path):
    import gzip
    registry = _RecordingRegistry()
    monkeypatch.setattr(web, "job_registry", registry)
    monkeypatch.setattr(web, "_language_job_id", None)
    monkeypatch.setattr(web, "_language_next_check_at", 0.0)
    monkeypatch.setattr(web.config, "TMDB_API_KEY", "test-key")
    monkeypatch.setattr(web.config, "FIND_CACHE_DIR", str(tmp_path / "find"))

    web._ensure_language_list_build("hi")
    assert registry.submitted == []   # no IMDb ratings yet: nothing to build from

    def download(dest):
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("tconst\taverageRating\tnumVotes\ntt0000001\t7.0\t1000\n")
    web.imdb_ratings.refresh(web.config.IMDB_RATINGS_DB_PATH, download=download)

    web._ensure_language_list_build("hi")
    web._ensure_language_list_build("hi")

    assert len(registry.submitted) == 1
    fn, args, label = registry.submitted[0]
    assert fn is web._run_language_build and args == ("hi",)
    assert label == web.language_catalog.BUILD_JOB_LABEL


def test_language_build_skips_a_fresh_list(monkeypatch):
    registry = _RecordingRegistry()
    monkeypatch.setattr(web, "job_registry", registry)
    monkeypatch.setattr(web, "_language_job_id", None)
    monkeypatch.setattr(web, "_language_next_check_at", 0.0)
    monkeypatch.setattr(web.config, "TMDB_API_KEY", "test-key")
    monkeypatch.setattr(web.imdb_ratings, "refreshed_at", lambda path: object())
    monkeypatch.setattr(web.language_catalog, "build_is_due", lambda *a: False)

    web._ensure_language_list_build("hi")

    assert registry.submitted == []


def test_find_lede_keeps_source_names_capitalised(client, monkeypatch):
    monkeypatch.setattr(web.config, "TMDB_API_KEY", "")
    assert "ordered by TMDB rating" in client.get("/find").get_data(as_text=True)
    assert "ordered by IMDb rating" in client.get("/find?language=hi").get_data(as_text=True)


def test_failed_language_build_is_reported_until_its_retry(monkeypatch):
    class FailedRegistry(_RecordingRegistry):
        def get(self, job_id):
            return Job(id=job_id, label="x", status="error", started_at=0.0,
                       error="ConnectionError: TMDB request failed for discover/movie")
    registry = FailedRegistry()
    monkeypatch.setattr(web, "job_registry", registry)
    monkeypatch.setattr(web, "_language_job_id", "failed-job")
    monkeypatch.setattr(web.config, "TMDB_API_KEY", "test-key")

    monkeypatch.setattr(web, "_language_next_check_at", time.time() + 600)
    job = web._ensure_language_list_build("hi")
    assert job.status == "error" and registry.submitted == []

    # Once the retry time passes, a new build starts.
    monkeypatch.setattr(web, "_language_next_check_at", 0.0)
    monkeypatch.setattr(web.imdb_ratings, "refreshed_at", lambda path: object())
    monkeypatch.setattr(web.language_catalog, "build_is_due", lambda *a: True)
    web._ensure_language_list_build("hi")
    assert len(registry.submitted) == 1


class TestFindLanguageFailure(FindTestSupport):
    def test_failed_first_build_says_so_instead_of_building(self, client, find_env, monkeypatch):
        from recommender import catalog_finder
        monkeypatch.setattr(web, "find_unwatched_titles", catalog_finder.find_unwatched_titles)
        failed = Job(id="j", label="x", status="error", started_at=0.0,
                     error="ConnectionError: TMDB request failed for discover/movie")
        monkeypatch.setattr(web, "_ensure_language_list_build", lambda lang: failed)
        monkeypatch.setattr(web, "_language_next_check_at", 1790000000.0)

        body = client.get("/find?language=hi").get_data(as_text=True)

        assert "Build failed" in body and "could not be built: ConnectionError" in body
        assert "retries automatically after" in body and "--refresh-imdb" in body
        assert "list is being built" not in body


class TestFindRelabel(FindTestSupport):
    """The rating labels can switch source before Show results, without submitting."""

    def test_every_rating_label_carries_both_sources(self, client, find_env):
        body = client.get("/find").get_data(as_text=True)
        assert 'data-label-tmdb="TMDB rating" data-label-imdb="IMDb rating">TMDB rating<' in body
        assert 'data-label-tmdb="Most voted" data-label-imdb="Most IMDb votes">Most voted<' in body
        assert 'data-label-tmdb="Newest" data-label-imdb="Newest">Newest<' in body
        assert ('data-label-tmdb="Minimum TMDB rating" data-label-imdb="Minimum IMDb rating">'
                'Minimum TMDB rating<') in body

    def test_language_page_renders_the_imdb_labels_first(self, client, find_env):
        body = client.get("/find?language=hi").get_data(as_text=True)
        assert 'data-label-imdb="IMDb rating">IMDb rating<' in body
        assert ">Minimum IMDb rating<" in body

    def test_relabel_script_sits_outside_the_form_and_never_submits(self, client, find_env):
        body = client.get("/find").get_data(as_text=True)
        after_form = body[body.index("</form>"):]
        script = after_form[after_form.index("<script>"):after_form.index("</script>")]
        assert "select[name=\"language\"]" in script and "data-label-" in script
        assert "submit" not in script and "fetch" not in script and "htmx" not in script


def test_history_items_without_tmdb_id_are_not_links(client, tmp_path, monkeypatch):
    import re

    monkeypatch.setattr("config.EVENT_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Bonus Clip", "content_type": "movie", "tmdb_id": 0,
         "poster": "/p/bonus.jpg", "platforms": ["disney_plus"]},
        {"title": "Real Movie", "content_type": "movie", "tmdb_id": 1234,
         "poster": "/p/real.jpg", "platforms": ["netflix"]},
    ]

    real_render = web.render_template

    def render_with_posters(name, **ctx):
        # history() drops posters for items without an ID; force one back so
        # the list view's poster branch runs for the no-ID item.
        for item in ctx.get("items", []):
            item["poster"] = "/p/x.jpg"
        return real_render(name, **ctx)

    with patch("recommender.web._get_context", return_value=mock_ctx), \
            patch("recommender.web.render_template", side_effect=render_with_posters):
        html = client.get("/history").data.decode()

    assert 'href="#" style' not in html  # the nav scrim also uses href="#"
    hrefs = re.findall(r'<a [^>]*href="(/title/[^"]*)"', html)
    assert hrefs and all(h == "/title/1234?type=movie" for h in hrefs)
    # Real Movie links once in each of list (poster + title), grid, compact.
    assert len(hrefs) == 4
    # Bonus Clip still appears in every view, just without a link.
    assert html.count("Bonus Clip") >= 3
    assert "/title/0" not in html


class TestClassicsAndNotInterested:

    @staticmethod
    def _title(i):
        from recommender.tmdb_client import CatalogTitle
        return CatalogTitle(tmdb_id=i, content_type="movie", title=f"T{i}", year=2000,
                            poster_path=None, overview="", vote_average=8.0, vote_count=1000)

    @pytest.fixture
    def classics_env(self, tmp_path, monkeypatch):
        from recommender.user_store import init_db
        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "key")
        monkeypatch.setattr(web.wi, "load", lambda path: MagicMock(is_watched=lambda t: False))
        monkeypatch.setattr(web, "_load_user_state", lambda: MagicMock(
            is_manually_watched=lambda t: False, is_dismissed=lambda t: False))
        draws = []

        def fake_next(tmdb, wi_, us, cache_dir, shown, **k):
            draws.append(set(shown))
            n = len(draws)
            return [self._title(n * 100 + i) for i in range(3)]
        monkeypatch.setattr(web, "next_classics_set", fake_next)
        return db, draws

    def test_page_shows_a_set_with_both_actions_and_new_set(self, client, classics_env):
        body = client.get("/classics").get_data(as_text=True)

        assert "Seen It" in body
        assert "T100" in body
        assert 'action="/classics/save"' in body
        assert 'name="seen" value="movie:100"' in body
        assert 'name="notinterested" value="movie:100"' in body
        assert "New set" in body
        assert "Show more" not in body

    def test_save_marks_seen_and_not_interested_together(self, client, classics_env, tmp_path, monkeypatch):
        from recommender.user_store import list_manual_archive, list_saved_titles
        db, _ = classics_env
        monkeypatch.setattr(web, "_load_user_state", lambda: MagicMock(
            is_manually_watched=lambda t: False, is_dismissed=lambda t: False,
            is_in_watchlist=lambda t: False))
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / "stale"))
        client.get("/classics")

        resp = client.post("/classics/save", data={
            **_csrf_form(),
            "seen": ["movie:100", "movie:101", "movie:999"],
            "notinterested": ["movie:101", "movie:102"],
        })

        assert resp.status_code == 302
        archived = {(e["content_type"], e["tmdb_id"]) for e in list_manual_archive(db)}
        assert archived == {("movie", 100), ("movie", 101)}
        # Seen It means "watched at some point", not "watched today".
        assert {e["watched_at"] for e in list_manual_archive(db)} == {""}
        dismissed = list_saved_titles(db, status="dismissed")
        assert [(d["content_type"], d["tmdb_id"]) for d in dismissed] == [("movie", 102)]
        assert (tmp_path / "stale").exists()

    def test_save_takes_a_saved_title_off_the_watchlist(self, client, classics_env, tmp_path, monkeypatch):
        from recommender.user_store import save_title, list_saved_titles, list_manual_archive
        db, _ = classics_env
        save_title(db, "T100", "movie", tmdb_id=100)
        monkeypatch.setattr(web, "_load_user_state", lambda: MagicMock(
            is_manually_watched=lambda t: False, is_dismissed=lambda t: False,
            is_in_watchlist=lambda t: t.tmdb_id == 100))
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / "stale"))
        client.get("/classics")

        client.post("/classics/save", data={**_csrf_form(), "seen": "movie:100"})

        assert list_saved_titles(db, status="watchlist") == []
        assert [e["watched_at"] for e in list_manual_archive(db)] == [""]

    def test_save_with_nothing_marked_keeps_the_set(self, client, classics_env):
        _, draws = classics_env
        client.get("/classics")

        client.post("/classics/save", data=_csrf_form())
        body = client.get("/classics").get_data(as_text=True)

        assert len(draws) == 1
        assert "T100" in body

    def test_reloading_shows_the_same_set_without_drawing_again(self, client, classics_env):
        _, draws = classics_env
        first = client.get("/classics").get_data(as_text=True)
        second = client.get("/classics").get_data(as_text=True)

        assert len(draws) == 1
        assert "T100" in first and "T100" in second

    def test_new_set_marks_the_current_titles_shown_not_dismissed(self, client, classics_env):
        from recommender.user_store import list_saved_titles
        db, draws = classics_env
        client.get("/classics")

        resp = client.post("/classics/new", data=_csrf_form())
        assert resp.status_code == 302
        body = client.get("/classics").get_data(as_text=True)

        assert "T200" in body and "T100" not in body
        assert draws[1] == {("movie", 100), ("movie", 101), ("movie", 102)}
        assert list_saved_titles(db, status="dismissed") == []

    def test_a_fully_answered_set_is_recorded_shown_before_the_next_draw(self, client, classics_env, monkeypatch):
        _, draws = classics_env
        client.get("/classics")
        monkeypatch.setattr(web, "_load_user_state", lambda: MagicMock(
            is_manually_watched=lambda t: True, is_dismissed=lambda t: False))

        client.get("/classics")

        assert draws[1] == {("movie", 100), ("movie", 101), ("movie", 102)}

    def test_empty_draw_says_everything_is_done(self, client, classics_env, monkeypatch):
        monkeypatch.setattr(web, "next_classics_set", lambda *a, **k: [])

        body = client.get("/classics").get_data(as_text=True)

        assert "been through them all" in body

    def test_classics_seen_takes_a_saved_title_off_the_watchlist(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, save_title, list_saved_titles, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        save_title(db, "The Dark Knight", "movie", tmdb_id=155)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / "stale"))

        resp = client.post("/classics/seen", data={
            **_csrf_form(), "title": "The Dark Knight", "content_type": "movie", "tmdb_id": "155",
        })

        assert resp.get_data(as_text=True) == ""
        assert list_saved_titles(db, status="watchlist") == []
        assert len(list_manual_archive(db)) == 1

    def test_classics_seen_archives_and_removes_the_card(self, client, tmp_path, monkeypatch):
        from recommender.user_store import init_db, list_manual_archive

        db = str(tmp_path / "test.db")
        init_db(db)
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.TMDB_API_KEY", "")

        resp = client.post("/classics/seen", data={
            **_csrf_form(), "title": "The Dark Knight", "content_type": "movie", "tmdb_id": "155",
        })

        assert resp.status_code == 200
        assert resp.get_data(as_text=True) == ""
        assert len(list_manual_archive(db)) == 1

    def test_result_cards_offer_not_interested_next_to_seen_it(self, client):
        item = {
            "title": "Slow Horses", "content_type": "tv", "score": 0.9, "vote_average": 8.0,
            "rating_source": "tmdb", "genres": [], "explanation": "Spies.", "streaming_providers": [],
            "poster": None, "tmdb_url": "", "imdb_url": "", "tmdb_id": 95480,
            "user_state": {"in_archive": False, "in_watchlist": False, "is_dismissed": False, "rating": None},
        }
        with app.test_request_context():
            html = web.render_template("_results.html", results=[item], query="spies")

        assert "Seen it" in html
        assert 'hx-post="/watchlist/dismiss"' in html
        assert "Not interested" in html

    def test_recommend_job_keeps_recent_search_titles_out(self, monkeypatch):
        seen = {}

        def fake_ask(query, ctx, **kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr(web, "_get_job_context", lambda: MagicMock())
        monkeypatch.setattr(web, "ask", fake_ask)
        monkeypatch.setattr(web, "_build_result_items", lambda results, ctx: [])
        monkeypatch.setattr(web.query_history, "record", lambda *a, **k: None)
        monkeypatch.setattr(web.query_history, "recent_titles", lambda query: {"Slow Horses"})

        web._run_recommend_job("spy thriller")

        assert seen["exclude_titles"] == {"Slow Horses"}


def test_clear_searches_deletes_all_and_redirects(client, monkeypatch):
    calls = []
    monkeypatch.setattr(web.query_history, "clear", lambda: calls.append(1) or 3)

    resp = client.delete("/searches/clear", headers={**_csrf_headers(), "HX-Request": "true"})

    assert resp.status_code == 200
    assert resp.headers["HX-Redirect"] == "/searches"
    assert calls == [1]


def test_searches_page_results_offer_seen_it_and_not_interested(client, monkeypatch):
    entry = {"timestamp": "2026-10-05T23:00:00+00:00", "query": "spy thriller", "provider": "anthropic",
             "results": [{"title": "Deutschland", "content_type": "tv", "tmdb_id": 62681,
                          "score": 0.9, "vote_average": 8.0, "explanation": "x", "streaming_providers": []}]}
    us = MagicMock()
    us.is_manually_watched.return_value = False
    us.is_in_watchlist.return_value = False
    us.is_dismissed.return_value = False
    us.get_rating.return_value = None
    monkeypatch.setattr(web.query_history, "load", lambda: [entry])
    monkeypatch.setattr(web, "_load_user_state", lambda: us)

    html = client.get("/searches").get_data(as_text=True)

    assert 'hx-post="/archive/add"' in html and "Seen it" in html
    assert 'hx-post="/watchlist/dismiss"' in html and "Not interested" in html


def test_dashboard_clusters_follow_the_structured_profile():
    from recommender.web import _dashboard_clusters
    structured = {"clusters": [
        {"label": "British crime", "positive_traits": ["slow-burn detectives"],
         "representative_titles": ["Vera", "Line of Duty"]},
        {"label": "Franchise fun", "positive_traits": [], "representative_titles": []},
    ]}
    clusters = _dashboard_clusters("## Prose cluster\nbody", structured)
    assert [c["heading"] for c in clusters] == ["British crime", "Franchise fun"]
    assert "Vera, Line of Duty" in clusters[0]["body_html"]


def test_dashboard_clusters_show_the_description_when_there_is_one():
    from recommender.web import _dashboard_clusters
    clusters = _dashboard_clusters("", {"clusters": [
        {"label": "Crime", "description": "You love slow-burn detectives.", "positive_traits": ["x"],
         "representative_titles": ["Vera"]}]})
    assert "You love slow-burn detectives." in clusters[0]["body_html"]
    assert "Vera" in clusters[0]["body_html"]


def test_version_comes_from_the_build_and_shortens_the_commit(monkeypatch):
    web._app_version.cache_clear()
    monkeypatch.setenv("STREAMLINE_VERSION", "master-" + "a1b2c3d" + "4" * 33)
    try:
        assert web._app_version() == "master-a1b2c3d"
    finally:
        web._app_version.cache_clear()


def test_healthz_reports_the_version(client, monkeypatch):
    monkeypatch.setattr(web, "_app_version", lambda: "v9.9.9")
    assert client.get("/healthz").get_json()["version"] == "v9.9.9"


def test_export_ages_flag_old_exports(monkeypatch):
    from datetime import date
    monkeypatch.setattr(web.event_store, "newest_watch_by_provider", lambda db, providers: {
        "netflix": "2026-10-10T20:00:00", "prime": "2026-09-17T20:00:00", "disney": "2026-03-01T20:00:00"})

    ages = web._export_ages(today=date(2026, 10, 17))

    assert [(a["label"], a["days_old"], a["level"]) for a in ages] == [
        ("Disney+", 230, "stale"), ("Prime Video", 30, "aging"), ("Netflix", 7, "fresh")]


def test_saving_from_a_search_records_the_search(client, tmp_path, monkeypatch):
    from recommender.user_store import init_db, list_saved_titles
    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)

    client.post("/watchlist/save", data=_csrf_form(
        title="Happy Valley", content_type="tv", tmdb_id="61244", source_query="northern crime"))

    assert list_saved_titles(db)[0]["source_query"] == "northern crime"


def test_saving_again_after_removing_keeps_the_search(client, tmp_path, monkeypatch):
    """Searches page: Save, remove, Save again, each through the form the last step returned."""
    import re
    from recommender.user_store import init_db, list_saved_titles
    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)

    def hidden(html):
        return dict(re.findall(r'name="(\w+)" value="([^"]*)"', html))

    base = {"title": "Vera", "content_type": "tv", "tmdb_id": "5", "target_id": "s1"}
    saved = client.post("/watchlist/save", data=_csrf_form(
        **base, mode="toggle", source_query="northern crime")).data.decode()
    removed = client.post("/watchlist/unsave", data=_csrf_form(**{
        k: v for k, v in hidden(saved).items() if k != "_csrf_token"})).data.decode()
    client.post("/watchlist/save", data=_csrf_form(**{
        k: v for k, v in hidden(removed).items() if k != "_csrf_token"}))

    assert list_saved_titles(db)[0]["source_query"] == "northern crime"


def test_dashboard_skips_the_profiles_working_notes():
    from recommender.web import _dashboard_clusters
    prose = ("## Clusters (largest first)\n1. Crime\n## Northern crime\nYou love Vera.\n"
             "## Count check\n21 titles in total.\n## Gentle comedy\nYou like Ted Lasso.")
    clusters = _dashboard_clusters(prose, None)
    assert [c["heading"] for c in clusters] == ["Northern crime", "Gentle comedy"]
    assert "21 titles" not in clusters[0]["body_html"]


def test_dashboard_clusters_fall_back_to_prose():
    from recommender.web import _dashboard_clusters
    clusters = _dashboard_clusters("## 1. Prose cluster\nSome **bold** text", None)
    assert clusters[0]["heading"] == "1. Prose cluster"
    assert "<strong>bold</strong>" in clusters[0]["body_html"]


def test_not_for_you_lists_eight_then_counts_the_rest():
    from recommender.web import _not_for_you
    assert _not_for_you([]) == ""
    line = _not_for_you([f"T{i}" for i in range(10)])
    assert line.startswith("T0, T1") and line.endswith("T7 and 2 more")


class TestLovedIt:
    @pytest.fixture
    def archive(self, tmp_path, monkeypatch):
        import json as _json
        from recommender.user_store import init_db
        db = str(tmp_path / "test.db")
        init_db(db)
        cache = tmp_path / "tmdb"
        (cache / "tv").mkdir(parents=True)
        entries = []
        for i in (1, 2, 3):
            (cache / "tv" / f"{i}.json").write_text(_json.dumps({
                "poster_path": f"/p{i}.jpg", "origin_country": ["GB"], "genres": [{"name": "Crime"}],
                "first_air_date": "2015-01-01", "vote_count": 100 * i}))
            entries.append({"title": f"Show {i}", "content_type": "tv", "tmdb_id": i, "platforms": ["netflix"]})
        index = tmp_path / "watch_index.json"
        index.write_text(_json.dumps(entries))
        monkeypatch.setattr("config.EVENT_DB_PATH", db)
        monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
        monkeypatch.setattr("config.WATCH_INDEX_PATH", str(index))
        monkeypatch.setattr("config.CACHE_DIR", str(cache))
        monkeypatch.setattr("config.PROFILE_STALE_FLAG", str(tmp_path / ".stale"))
        monkeypatch.setattr(web, "_loved_archive_cache", None)
        return db

    def _ratings(self, db):
        from recommender.user_store import load_ratings
        return {r["tmdb_id"]: r["rating"] for r in load_ratings(db)}

    def _save(self, client, archive, shown, source="", **form):
        """Open a set holding exactly these titles, then save it."""
        from recommender.user_store import set_meta
        set_meta(archive, f"loved_current:{source}" if source else "loved_current", __import__("json").dumps(shown))
        return client.post("/loved-it/save", data=_csrf_form(shown=shown, source=source, **form))

    def _meta(self, key):
        return set(web._meta_json(key))

    def _shown(self):
        return self._meta("loved_round_shown")

    def _page(self, client, q=""):
        return client.get(f"/loved-it{q}").get_data(as_text=True)

    def test_save_loves_rejects_and_marks_the_rest_shown(self, client, archive):
        resp = self._save(client, archive, ["tv:1", "tv:2", "tv:3"], loved=["tv:2"], notforme=["tv:3"])
        assert resp.status_code == 302
        assert self._ratings(archive) == {2: "more", 3: "less"}
        assert self._shown() == {"tv:1"}

    def test_a_round_shows_each_unrated_title_once_then_comes_back_around(self, client, archive):
        self._save(client, archive, ["tv:1", "tv:2"])
        body = self._page(client)
        assert 'value="tv:3"' in body and 'value="tv:1"' not in body
        self._save(client, archive, ["tv:3"])
        body = self._page(client)  # round done: everything unrated comes back
        assert all(f'value="tv:{i}"' in body for i in (1, 2, 3))
        assert self._shown() == set()

    def test_progress_holds_through_the_round(self, client, archive):
        from flask import template_rendered
        self._save(client, archive, ["tv:1", "tv:2"], loved=["tv:1"])
        ctx = {}
        record = lambda sender, template, context, **extra: ctx.update(context)
        template_rendered.connect(record, app)
        try:
            client.get("/loved-it")
        finally:
            template_rendered.disconnect(record, app)
        assert (ctx["seen"], ctx["rated"], ctx["unrated"], ctx["total"]) == (2, 1, 2, 3)

    def test_start_over_shows_everything_unrated_again(self, client, archive):
        self._save(client, archive, ["tv:1", "tv:2"])
        client.post("/loved-it/restart", data=_csrf_form())
        assert self._shown() == set()
        assert 'value="tv:1"' in self._page(client)

    def test_excluded_titles_never_show(self, client, archive):
        from recommender.user_store import set_meta
        set_meta(archive, "loved_excluded", '["tv:1"]')
        body = self._page(client)
        assert 'value="tv:1"' not in body and 'value="tv:2"' in body and "0 of 2" in body

    def test_save_keeps_a_rating_given_elsewhere_while_the_set_was_open(self, client, archive):
        from recommender.user_store import rate_title
        rate_title(archive, "Show 1", "tv", "less", tmdb_id=1)
        self._save(client, archive, ["tv:1", "tv:2"], loved=["tv:1"])
        assert self._ratings(archive) == {1: "less"}
        assert self._shown() == {"tv:2"}

    def test_kids_titles_are_hidden_until_switched_on(self, client, archive):
        from recommender.user_store import set_meta
        set_meta(archive, "loved_excluded", '["tv:1"]')
        assert 'value="tv:1"' not in self._page(client)
        body = self._page(client, "?kids=show")
        assert 'value="tv:1"' in body and "0 of 3" in body

    def test_source_filter_limits_the_set_and_the_progress(self, client, archive, tmp_path):
        import json as _json
        from pathlib import Path
        index = Path(web.config.WATCH_INDEX_PATH)
        entries = _json.loads(index.read_text())
        entries[0]["platforms"] = ["prime"]
        index.write_text(_json.dumps(entries))
        web._loved_archive_cache = None
        client.get("/loved-it")  # an All set holding all three is saved first
        body = self._page(client, "?source=prime")
        assert 'value="tv:1"' in body and 'value="tv:2"' not in body
        assert "0 of 1" in body
        self._save(client, archive, ["tv:1"], loved=["tv:1"], source="prime")
        body = self._page(client)
        assert 'value="tv:2"' in body and 'value="tv:3"' in body

    def test_a_repeated_save_changes_nothing(self, client, archive):
        self._save(client, archive, ["tv:1"], loved=["tv:1"])
        client.post("/loved-it/save", data=_csrf_form(shown=["tv:1"], notforme=["tv:1"]))  # same set again
        assert self._ratings(archive) == {1: "more"}

    def test_a_rating_saved_without_a_tmdb_id_is_respected(self, client, archive):
        from recommender.user_store import rate_title
        rate_title(archive, "Show 1", "tv", "less")
        assert web._loved_ratings().get("tv:1") == "less"

    def test_a_set_that_shrank_is_topped_back_up(self, client, archive, monkeypatch):
        from recommender.user_store import rate_title
        monkeypatch.setattr(web.loved_it, "SET_SIZE", 2)
        client.get("/loved-it")
        first = web._meta_json("loved_current")
        rate_title(archive, "x", "tv", "more", tmdb_id=int(first[0].split(":")[1]))
        body = self._page(client)
        assert body.count('name="notforme"') == 2
        assert f'value="{first[1]}"' in body

    def test_page_renders_the_set_progress_and_the_token(self, client, archive):
        self._save(client, archive, ["tv:1"], loved=["tv:1"])
        body = self._page(client)
        assert "Show 2" in body and "Show 3" in body and 'value="tv:1"' not in body
        assert "1 of 3" in body
        assert 'name="_csrf_token"' in body
        assert 'value="tv:2"' in body


def test_loved_it_treats_a_followed_show_as_loved(tmp_path, monkeypatch):
    from recommender.user_store import init_db, follow_show
    db = str(tmp_path / "test.db")
    init_db(db)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    follow_show(db, "Vera", 7, 1)
    assert web._loved_ratings() == {"tv:7": "more"}


def test_history_loved_filter_includes_followed_shows(client, tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch
    from recommender.user_store import init_db, follow_show

    db = str(tmp_path / "test.db")
    init_db(db)
    follow_show(db, "Vera", 7, 1)
    monkeypatch.setattr("config.EVENT_DB_PATH", db)
    monkeypatch.setattr("config.FEEDBACK_PATH", str(tmp_path / "feedback.json"))
    mock_ctx = MagicMock()
    mock_ctx.watch_index.entries = [
        {"title": "Vera", "content_type": "tv", "tmdb_id": 7, "platforms": [], "last_watched": ""},
        {"title": "Other", "content_type": "tv", "tmdb_id": 8, "platforms": [], "last_watched": ""},
    ]
    with patch("recommender.web._get_context", return_value=mock_ctx), \
         patch("recommender.web._get_poster_url", return_value=None), \
         patch("recommender.web._get_tmdb_overview", return_value=""):
        loved = client.get("/history?rating=more").get_data(as_text=True)
        unrated = client.get("/history?rating=unrated").get_data(as_text=True)
    assert "Vera" in loved and "Other" not in loved
    assert "Other" in unrated and ">Vera<" not in unrated


def test_dashboard_clusters_head_with_the_name_and_fall_back_to_the_label():
    from recommender.web import _dashboard_clusters
    clusters = _dashboard_clusters("", {"clusters": [
        {"label": "British cozy mysteries", "name": "Cosy British mysteries"}, {"label": "Docs"}]})
    assert [c["heading"] for c in clusters] == ["Cosy British mysteries", "Docs"]


def test_taste_strength_uses_calm_labels():
    from recommender.web import _taste_strength
    assert _taste_strength(1.0) == {"dots": 5, "label": "Your biggest love"}
    assert _taste_strength(0.5)["label"] == "A big favourite"
    assert _taste_strength(0.3)["label"] == "Regular habit"
    assert _taste_strength(0.25)["label"] == "A soft spot"
    assert _taste_strength(0.1) == {"dots": 1, "label": "Now and then"}
    assert _taste_strength(None) is None


def test_dashboard_clusters_carry_posters_strength_and_a_more_count():
    from recommender.web import _dashboard_clusters
    entries = [{"title": "Vera", "tmdb_id": 1, "content_type": "tv"},
               {"title": "Line of Duty", "tmdb_id": 2, "content_type": "tv"},
               {"title": "No Art", "tmdb_id": 3, "content_type": "tv"}]
    structured = {"clusters": [{
        "label": "Crime", "description": "You love detectives.", "weight": 1.0,
        "representative_titles": ["Line of Duty"], "members": ["Vera", "Line of Duty", "No Art", "Unindexed"]}]}

    def poster(tmdb_id, content_type, size="w300"):
        return None if tmdb_id == 3 else f"/p/{tmdb_id}.jpg"

    with patch("recommender.web._get_poster_url", side_effect=poster):
        c = _dashboard_clusters("", structured, entries)[0]
    assert [p["title"] for p in c["posters"]] == ["Line of Duty", "Vera"]
    assert c["more"] == 2
    assert c["strength"]["label"] == "Your biggest love"
    assert c["description"] == "You love detectives."


def test_dashboard_shows_top_six_tastes_and_folds_the_rest(client, monkeypatch):
    import recommender.web as web
    clusters = [{"heading": f"Taste {i}", "body_html": "", "description": f"About {i}",
                 "strength": {"dots": 3, "label": "Regular habit"}, "posters": [], "more": 0}
                for i in range(1, 9)]
    monkeypatch.setattr(web, "_dashboard_clusters", lambda *a, **k: clusters)
    monkeypatch.setattr(web, "_get_context", lambda: MagicMock(watch_index=MagicMock(entries=[]), taste_profile=""))
    monkeypatch.setattr(web, "_load_enrichments", lambda: {})
    monkeypatch.setattr(web, "_ensure_user_store_once", lambda: None)
    monkeypatch.setattr(web.user_store, "get_disliked_titles", lambda path: [])
    monkeypatch.setattr(web.query_history, "load", lambda limit=5: [])
    html = client.get("/").get_data(as_text=True)
    assert "What you <em>love</em> to watch" in html
    assert "Regular habit" in html
    assert html.index("Taste 6") < html.index('class="tastes-more more-list"') < html.index("Taste 7")
    assert "Show 2 more" in html
    # The collapse control sits after the folded rows, at the bottom of the list.
    assert html.index("Taste 8") < html.index('class="tastes-more-btn more-list-fewer"')


def test_release_time_filter_reads_like_a_clock():
    assert web._release_time("2026-10-20T20:00:00-05:00") == "8 PM"
    assert web._release_time("2026-10-21T02:30:00-05:00") == "2:30 AM"
    assert web._release_time("2026-10-21T00:00:00-05:00") == "12 AM"
    assert web._release_time("2026-10-21T12:00:00-05:00") == "12 PM"
    assert web._release_time(None) == ""


def test_shared_context_is_rebuilt_after_a_setup_run_rewrites_its_files(tmp_path, monkeypatch):
    import os
    index, profile = tmp_path / "watch_index.json", tmp_path / "taste_profile.txt"
    index.write_text("{}")
    profile.write_text("x")
    monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(index))
    monkeypatch.setattr(web.config, "TASTE_PROFILE_PATH", str(profile))
    monkeypatch.setattr(web, "_ctx", None)
    monkeypatch.setattr(web, "_build_context", lambda: object())

    first = web._get_context()
    assert web._get_context() is first

    later = index.stat().st_mtime + 60
    os.utime(index, (later, later))
    assert web._get_context() is not first


class TestSetupFromSettings:
    @pytest.fixture
    def not_set_up(self, tmp_path, monkeypatch):
        monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(tmp_path / "watch_index.json"))
        monkeypatch.setattr(web.config, "TASTE_PROFILE_PATH", str(tmp_path / "taste_profile.txt"))

    def test_before_the_first_build_pages_go_to_get_started_but_settings_works(self, client, not_set_up):
        resp = client.get("/")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/settings#get-started")
        assert client.get("/settings").status_code == 200
        assert client.get("/healthz").status_code == 503

    @patch("recommender.web.setup_runs.start", return_value=True)
    def test_a_paid_run_needs_the_cost_box(self, start, client, not_set_up):
        resp = client.post("/setup/run", data=_csrf_form(action="build"))
        assert "paid AI calls" in resp.data.decode()
        start.assert_not_called()

        resp = client.post("/setup/run", data=_csrf_form(action="build", confirm_cost="1"))
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("#get-started")
        start.assert_called_once_with("build")

    @patch("recommender.web.setup_runs.start", return_value=True)
    def test_a_free_run_starts_without_confirming(self, start, client, not_set_up):
        client.post("/setup/run", data=_csrf_form(action="check_exports"))
        start.assert_called_once_with("check_exports")

    @patch("recommender.web.setup_runs.start", return_value=False)
    def test_a_second_run_is_turned_away(self, start, client, not_set_up):
        resp = client.post("/setup/run", data=_csrf_form(action="refresh_data"))
        assert "already running" in resp.data.decode()

    def test_an_unknown_action_is_refused(self, client, not_set_up):
        with patch("recommender.web.setup_runs.start") as start:
            resp = client.post("/setup/run", data=_csrf_form(action="rm -rf"))
        assert resp.status_code == 400
        start.assert_not_called()

    def test_checklist_reports_missing_keys(self, monkeypatch, tmp_path):
        monkeypatch.setattr(web.config, "KEYS_PATH", tmp_path / "keys.env")
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "")
        monkeypatch.delenv("TMDB_API_KEY", raising=False)
        monkeypatch.setattr(web.config, "LLM_PROVIDER", "anthropic")
        monkeypatch.setattr(web.config, "ANTHROPIC_API_KEY", "")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr(web, "_settings_exports", lambda: [])

        checklist = web._first_run_checklist()
        assert checklist["tmdb_key"] is False
        assert checklist["llm_key"] is False
        assert checklist["llm_key_name"] == "ANTHROPIC_API_KEY"

    def test_checklist_sees_a_saved_key_before_config_reloads(self, monkeypatch, tmp_path):
        keys = tmp_path / "keys.env"
        keys.write_text("TMDB_API_KEY=saved-1234\n")
        monkeypatch.setattr(web.config, "KEYS_PATH", keys)
        monkeypatch.setattr(web.config, "TMDB_API_KEY", "")  # reload held off by a background job
        monkeypatch.delenv("TMDB_API_KEY", raising=False)
        monkeypatch.setattr(web, "_settings_exports", lambda: [])

        assert web._first_run_checklist()["tmdb_key"] is True

    def test_status_poll_reloads_the_page_when_the_watched_run_ends(self, client):
        idle = {"running": False, "state": "done", "status": {"action": "check_exports"}, "log_tail": []}
        with patch("recommender.web.setup_runs.current", return_value=idle):
            assert client.get("/setup/status?watching=1").headers.get("HX-Refresh") == "true"
            assert "HX-Refresh" not in client.get("/setup/status").headers
        busy = {**idle, "running": True, "state": "running"}
        with patch("recommender.web.setup_runs.current", return_value=busy):
            assert "HX-Refresh" not in client.get("/setup/status?watching=1").headers

    def test_an_idle_page_reloads_only_when_a_new_run_has_started(self, client):
        last = {"running": False, "state": "done", "status": {"started_at": 100.5}, "log_tail": []}
        with patch("recommender.web.setup_runs.current", return_value=last):
            assert client.get("/setup/status?since=100.5").status_code == 204
            # A terminal run started and ended between two polls.
            assert client.get("/setup/status?since=50.0").headers.get("HX-Refresh") == "true"
        with patch("recommender.web.setup_runs.current", return_value={**last, "running": True}):
            assert client.get("/setup/status?since=100.5").headers.get("HX-Refresh") == "true"
        never = {"running": False, "state": None, "status": None, "log_tail": []}
        with patch("recommender.web.setup_runs.current", return_value=never):
            assert client.get("/setup/status?since=0").status_code == 204

    def test_checklist_names_a_set_export_whose_file_is_missing(self, monkeypatch):
        monkeypatch.setattr(web, "_settings_exports", lambda: [
            {"provider": "netflix", "label": "Netflix", "paths": ["data/netflix/x.zip"], "missing": ["data/netflix/x.zip"]},
            {"provider": "prime", "label": "Prime Video", "paths": ["data/p.zip"], "missing": ["data/p.zip"]},
            {"provider": "hbo", "label": "Max", "paths": ["data/Max"], "missing": []},
        ])
        # Prime is only the built-in default, so its missing file is not worth flagging.
        monkeypatch.setattr(web.config, "CONFIGURED_PLATFORMS", frozenset({"netflix", "hbo"}))
        monkeypatch.setenv("STREAMLINE_PASSWORD", "")

        checklist = web._first_run_checklist()
        assert checklist["exports_found"] == ["Max"]
        assert checklist["exports_missing"] == [{"label": "Netflix", "paths": ["data/netflix/x.zip"]}]
        assert checklist["password_set"] is False


def test_run_time_and_length_filters():
    start = datetime(2026, 10, 18, 9, 5, tzinfo=web.ZoneInfo("UTC")).timestamp()
    assert web._run_time(start) == "Sun Oct 18, 4:05 AM"
    assert web._run_length({"started_at": start, "finished_at": start + 42}) == "42 sec"
    assert web._run_length({"started_at": start, "finished_at": start + 3900}) == "1 hr 5 min"


def test_a_finished_check_on_first_run_offers_a_reload(client, tmp_path, monkeypatch):
    # The Build button was drawn disabled while the check ran; the page must say to reload.
    monkeypatch.setattr(web.config, "WATCH_INDEX_PATH", str(tmp_path / "watch_index.json"))
    monkeypatch.setattr(web.config, "TASTE_PROFILE_PATH", str(tmp_path / "taste_profile.txt"))
    finished = {"running": False, "state": "done", "log_tail": [],
                "status": {"action": "check_exports", "started_at": 1.0, "finished_at": 2.0, "ok": True}}
    with patch("recommender.web.setup_runs.current", return_value=finished):
        body = client.get("/setup/status").data.decode()

    assert "Reload the page" in body
    assert "/settings#get-started" in body
    assert "Open Streamline" not in body


class TestBackups:
    @pytest.fixture
    def backup_dir(self, tmp_path, monkeypatch):
        path = tmp_path / "backups"
        path.mkdir()
        monkeypatch.setattr(web.backup, "BACKUP_DIR", path)
        return path

    def test_download_serves_a_backup(self, client, backup_dir):
        (backup_dir / "streamline-backup-20261019-030000.zip").write_bytes(b"zip")

        resp = client.get("/settings/backups/streamline-backup-20261019-030000.zip")

        assert resp.status_code == 200
        assert resp.data == b"zip"
        assert "attachment" in resp.headers["Content-Disposition"]

    def test_download_refuses_any_other_file(self, client, backup_dir):
        (backup_dir / "last_backup.json").write_text("{}")

        assert client.get("/settings/backups/last_backup.json").status_code == 404
        assert client.get("/settings/backups/..%2Fkeys.env").status_code == 404

    def test_backup_now_starts_one_job(self, client, monkeypatch):
        started = []
        monkeypatch.setattr(web, "_start_backup", lambda force=False: started.append(force))

        resp = client.post("/settings/backups", data=_csrf_form())

        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("#backups")
        assert started == [True]

    @patch("recommender.web._reload_app_config", return_value=True)
    def test_places_save_only_backup_settings(self, _reload, client, tmp_path, monkeypatch):
        local = tmp_path / "config.local.yaml"
        local.write_text("provider: gemini\n")
        monkeypatch.setattr(web, "_local_config_path", lambda: local)
        nas = tmp_path / "nas"
        nas.mkdir()

        resp = client.post("/settings/backups/places", data=_csrf_form(
            backup_keep="5", backup_folder=str(nas), backup_rclone_remote="gdrive:Streamline"))

        assert resp.status_code == 302
        saved = yaml.safe_load(local.read_text())
        assert saved == {"provider": "gemini", "backup": {
            "keep": 5, "folder": str(nas), "rclone_remote": "gdrive:Streamline"}}

    @pytest.mark.parametrize("form, message", [
        ({"backup_folder": "/no/such/folder"}, "is not a folder the server can see"),
        ({"backup_folder": "relative/path"}, "is not a folder the server can see"),
        ({"backup_rclone_remote": "gdrive"}, "needs its name and a colon"),
        ({"backup_keep": "0"}, "between 1 and 100"),
    ])
    def test_places_explain_a_bad_value(self, client, tmp_path, monkeypatch, form, message):
        local = tmp_path / "config.local.yaml"
        monkeypatch.setattr(web, "_local_config_path", lambda: local)

        resp = client.post("/settings/backups/places", data=_csrf_form(**form))

        assert message in resp.get_data(as_text=True)
        assert not local.exists()

    def test_status_poll_reloads_once_the_backup_is_done(self, client, monkeypatch):
        monkeypatch.setattr(web, "_backup_running", lambda: True)
        assert client.get("/settings/backups/status").status_code == 204
        monkeypatch.setattr(web, "_backup_running", lambda: False)
        assert client.get("/settings/backups/status").headers["HX-Refresh"] == "true"

    def test_due_check_starts_only_one_job(self, monkeypatch):
        submitted = []

        class Job:
            status = "running"
        monkeypatch.setattr(web, "_backup_job_id", None)
        monkeypatch.setattr(web.backup, "is_due", lambda: True)
        monkeypatch.setattr(web.job_registry, "submit", lambda fn, label: submitted.append(label) or "j1")
        monkeypatch.setattr(web.job_registry, "get", lambda job_id: Job())

        assert web._start_backup() == "j1"
        assert web._start_backup(force=True) == "j1"
        assert submitted == ["backup"]


def test_result_cards_use_the_ranked_titles_own_tmdb_id(monkeypatch):
    """A result keeps the TMDB title it was ranked as; no title search picks another."""
    from unittest.mock import MagicMock
    from recommender import web
    from recommender.models import Recommendation

    us = MagicMock()
    us.is_manually_watched.return_value = False
    monkeypatch.setattr(web, "_load_user_state", lambda: us)
    ctx = MagicMock()
    rec = Recommendation(title="Fargo", content_type="movie", score=0.9, vote_average=8.1,
                         genres=["Crime"], explanation="the film", tmdb_id=275)

    items = web._build_result_items([rec], ctx)

    ctx.tmdb_client.get_metadata.assert_not_called()
    assert items[0]["tmdb_id"] == 275
    assert items[0]["tmdb_url"] == "https://www.themoviedb.org/movie/275"


class TestResultsOffPlatformBanner:
    def _render(self, results):
        with app.test_request_context():
            from flask import render_template
            html = render_template("_results.html", error=None,
                                   results=results, query="spy movies on Netflix")
        return " ".join(html.split())

    def _result(self, **overrides):
        result = dict(
            title="Hulu Show", content_type="movie", score=0.9,
            vote_average=8.0, rating_source="tmdb", genres=[],
            explanation="Fits.", streaming_providers=["Hulu"],
            poster=None, tmdb_url=None, imdb_url=None, tmdb_id=5,
            user_state={"in_archive": False, "in_watchlist": False},
            not_on_platforms=["Netflix"],
        )
        result.update(overrides)
        return result

    def test_banner_says_on_other_services_when_tmdb_has_provider_data(self):
        html = self._render([self._result()])
        assert "Nothing on Netflix fit this search." in html
        assert "These picks are on other services." in html
        assert "no streaming providers" not in html

    def test_banner_covers_picks_with_no_provider_data(self):
        html = self._render([self._result(streaming_providers=[])])
        assert "Nothing on Netflix fit this search." in html
        assert ("These picks are on other services, or TMDB lists no "
                "streaming providers for them.") in html
