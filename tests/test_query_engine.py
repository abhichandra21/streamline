import json
from unittest.mock import MagicMock, patch

import pytest

from recommender.query_engine import (
    QueryIntent, parse_intent, RecommendContext, ask, rank_candidates,
    _parse_json_response, _generate_suggestions,
)
from recommender.tmdb_client import TmdbMetadata
from recommender.watch_index import WatchIndex
from tests.mock_llm import make_mock_llm, make_mock_llm_sequence


BRITISH_CRIME_INTENT = {
    "genres": ["crime", "drama"],
    "origin_countries": ["GB"],
    "languages": [],
    "mood_descriptors": ["slow-burn"],
    "similar_to": [],
    "max_runtime_minutes": None,
    "year_from": None,
    "year_to": None,
    "unwatched_only": True,
    "special_intent": None,
    "content_type": "tv",
    "top_n": 1,
}


def test_parse_intent_returns_query_intent():
    client = make_mock_llm(json.dumps(BRITISH_CRIME_INTENT))
    intent = parse_intent("good British crime drama", client)
    assert isinstance(intent, QueryIntent)


def test_parse_intent_extracts_genres():
    client = make_mock_llm(json.dumps(BRITISH_CRIME_INTENT))
    intent = parse_intent("good British crime drama", client)
    assert "crime" in intent.genres
    assert "drama" in intent.genres


def test_parse_intent_extracts_origin_country():
    client = make_mock_llm(json.dumps(BRITISH_CRIME_INTENT))
    intent = parse_intent("good British crime drama", client)
    assert "GB" in intent.origin_countries


def test_parse_intent_uses_reason_role():
    client = make_mock_llm(json.dumps(BRITISH_CRIME_INTENT))
    parse_intent("good British crime drama", client)
    call_kwargs = client.generate.call_args[1]
    assert call_kwargs["role"] == "reason"


def test_parse_intent_handles_markdown_wrapped_json():
    client = make_mock_llm("```json\n" + json.dumps(BRITISH_CRIME_INTENT) + "\n```")
    intent = parse_intent("good British crime drama", client)
    assert intent.genres == ["crime", "drama"]


def test_parse_intent_title_verdict_special():
    abandoned_intent = {**BRITISH_CRIME_INTENT, "special_intent": "title_verdict",
                        "genres": [], "origin_countries": [],
                        "similar_to": ["Tandav"], "content_type": "tv", "top_n": 1}
    client = make_mock_llm(json.dumps(abandoned_intent))
    intent = parse_intent("I started Tandav and stopped", client)
    assert intent.special_intent == "title_verdict"
    assert "Tandav" in intent.similar_to


def test_parse_intent_bollywood():
    bollywood_intent = {
        "genres": ["romance"], "origin_countries": ["IN"],
        "languages": ["hi"], "mood_descriptors": ["feel-good"],
        "similar_to": [], "max_runtime_minutes": None,
        "year_from": 1990, "year_to": 1999,
        "unwatched_only": True, "special_intent": None, "content_type": "movie",
        "top_n": 1,
    }
    client = make_mock_llm(json.dumps(bollywood_intent))
    intent = parse_intent("feel-good Bollywood romance from the 90s", client)
    assert "hi" in intent.languages
    assert intent.year_from == 1990
    assert intent.content_type == "movie"


def make_meta(title, tmdb_id=1, content_type="tv", genres=None, vote_avg=8.0):
    return TmdbMetadata(
        tmdb_id=tmdb_id, content_type=content_type, title=title,
        genres=genres or ["Crime", "Drama"], keywords=[],
        cast=[], creator_or_director=None,
        original_language="en", vote_average=vote_avg, vote_count=500,
    )


def test_ask_hard_excludes_titles(monkeypatch):
    """exclude_titles must drop matching candidates from the pool."""
    import recommender.query_engine as qe

    def _no_parse(*a, **k):
        raise AssertionError("parse_intent must not run with intent_override")
    monkeypatch.setattr(qe, "parse_intent", _no_parse)

    cand = make_meta("Excluded Movie", tmdb_id=1, content_type="movie")

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return [cand]
        def get_metadata(self, title, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"  # no LLM suggestions

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = qe.QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=5, platforms=[],
    )
    # Excluding the only candidate empties the pool -> early empty return.
    results = qe.ask("q", ctx, intent_override=intent,
                     exclude_titles={"Excluded Movie"})
    assert results == []


def test_ask_caps_candidate_pool_before_enrichment(monkeypatch):
    """A broad query must not enrich more than MAX_ENRICH_CANDIDATES titles."""
    import recommender.query_engine as qe

    monkeypatch.setattr(qe.config, "MAX_ENRICH_CANDIDATES", 5)

    def _no_parse(*a, **k):
        raise AssertionError("parse_intent must not run with intent_override")
    monkeypatch.setattr(qe, "parse_intent", _no_parse)

    cands = [make_meta(f"M{i}", tmdb_id=i, content_type="movie", vote_avg=8.0)
             for i in range(1, 21)]

    captured = {}

    def fake_enrich(meta_dict, cache_dir, client):
        captured["n"] = len(meta_dict)
        return {}
    monkeypatch.setattr(qe, "enrich_batch", fake_enrich)
    monkeypatch.setattr(qe, "rank_candidates", lambda *a, **k: [])

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return list(cands)
        def get_metadata(self, title, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = qe.QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=5, platforms=[],
    )
    qe.ask("q", ctx, intent_override=intent)
    assert captured["n"] == 5


def test_ask_trim_reserves_llm_suggestions(monkeypatch):
    """A low-popularity LLM suggestion must survive the trim that otherwise keeps
    only the highest-rated/most-voted candidates."""
    import recommender.query_engine as qe

    monkeypatch.setattr(qe.config, "MAX_ENRICH_CANDIDATES", 5)
    monkeypatch.setattr(qe, "parse_intent",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no parse")))

    # 20 wildly popular Discover candidates that would normally crowd out a niche pick.
    cands = [make_meta(f"M{i}", tmdb_id=i, content_type="movie", vote_avg=9.5)
             for i in range(1, 21)]
    for c in cands:
        c.vote_count = 9000
    # Passes the rating gate, but its tiny vote count makes the popularity-weighted
    # sort rank it far below the crowd-pleasers — exactly the case the reserve guards.
    niche = make_meta("Niche Pick", tmdb_id=999, content_type="movie", vote_avg=7.5)
    niche.vote_count = 3
    niche.release_year = 2015

    captured = {}

    def fake_enrich(meta_dict, cache_dir, client):
        captured["titles"] = {m.title for m in meta_dict.values()}
        return {}
    monkeypatch.setattr(qe, "enrich_batch", fake_enrich)
    monkeypatch.setattr(qe, "rank_candidates", lambda *a, **k: [])

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return list(cands)
        def get_metadata(self, title, ct):
            return niche if title == "Niche Pick" else None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return '["Niche Pick"]'   # the taste-aware suggestion

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = qe.QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=5, platforms=[],
    )
    qe.ask("q", ctx, intent_override=intent)
    assert len(captured["titles"]) == 5
    assert "Niche Pick" in captured["titles"]   # reserved despite low popularity


def test_a_suggestion_matching_a_show_and_a_movie_keeps_the_better_known_one(monkeypatch):
    """"Happy Valley" also matches a small documentary; only the crime series should be offered."""
    import recommender.query_engine as qe

    series = make_meta("Happy Valley", tmdb_id=61244, content_type="tv")
    series.vote_count = 374
    documentary = make_meta("Happy Valley", tmdb_id=250745, content_type="movie",
                            genres=["Documentary"])
    documentary.vote_count = 34

    captured = {}

    def fake_rank(query, profile, candidates, *a, **k):
        captured["pool"] = [(c.content_type, c.tmdb_id) for c in candidates]
        return []
    monkeypatch.setattr(qe, "enrich_batch", lambda *a, **k: {})
    monkeypatch.setattr(qe, "rank_candidates", fake_rank)

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return []
        def get_metadata(self, title, ct):
            return series if ct == "tv" else documentary

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return '["Happy Valley"]'

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = qe.QueryIntent(
        genres=["crime"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="both",
        top_n=5, platforms=[],
    )
    qe.ask("british crime", ctx, intent_override=intent)
    assert captured["pool"] == [("tv", 61244)]

    # "Fargo": the film and the series are both well known, so both stay.
    documentary.vote_count = 200
    qe.ask("british crime", ctx, intent_override=intent)
    assert sorted(captured["pool"]) == [("movie", 250745), ("tv", 61244)]


def test_rank_candidates_returns_recommendations():
    candidates = [make_meta("Broadchurch", tmdb_id=1), make_meta("Hinterland", tmdb_id=2)]
    enrichments = {"tv/1": "Dark coastal crime.", "tv/2": "Welsh noir."}
    ranked = [
        {"title": "Broadchurch", "explanation": "Fits your taste.", "score": 0.92},
        {"title": "Hinterland", "explanation": "Similar tone.", "score": 0.85},
    ]
    client = make_mock_llm(json.dumps(ranked))
    results = rank_candidates("British crime drama", "taste profile", candidates, enrichments, client, top_n=2)
    assert len(results) == 2
    assert results[0].title == "Broadchurch"
    assert results[0].score == 0.92
    assert "Fits your taste" in results[0].explanation


def test_rank_candidates_uses_reason_role():
    candidates = [make_meta("Broadchurch")]
    enrichments = {"tv/1": "Desc."}
    ranked = [{"title": "Broadchurch", "explanation": "Good.", "score": 0.9}]
    client = make_mock_llm(json.dumps(ranked))
    rank_candidates("query", "profile", candidates, enrichments, client)
    call_kwargs = client.generate.call_args[1]
    assert call_kwargs["role"] == "reason"


def test_rank_candidates_skips_unknown_titles():
    candidates = [make_meta("Broadchurch")]
    enrichments = {"tv/1": "Desc."}
    ranked = [
        {"title": "Broadchurch", "explanation": "Good.", "score": 0.9},
        {"title": "Phantom Title", "explanation": "Hallucinated.", "score": 0.95},
    ]
    client = make_mock_llm(json.dumps(ranked))
    results = rank_candidates("query", "profile", candidates, enrichments, client)
    titles = [r.title for r in results]
    assert "Phantom Title" not in titles
    assert "Broadchurch" in titles


def test_rank_candidates_omits_low_score_query_mismatches():
    candidates = [
        make_meta("The Hound of the Baskervilles", tmdb_id=101, content_type="movie", genres=["Mystery"]),
        make_meta("Spirited Away", tmdb_id=129, content_type="movie", genres=["Animation", "Fantasy"]),
    ]
    enrichments = {
        "movie/101": "Sherlock Holmes detective mystery.",
        "movie/129": "Japanese animated fantasy.",
    }
    ranked = [
        {
            "title": "The Hound of the Baskervilles",
            "explanation": "A genuine Holmes-adjacent detective mystery.",
            "score": 0.91,
        },
        {
            "title": "Spirited Away",
            "explanation": "A weak query match included only to fill the list.",
            "score": 0.32,
        },
    ]
    client = make_mock_llm(json.dumps(ranked))

    results = rank_candidates(
        "Suggest me 10 movies like Sherlock Holmes",
        "taste profile",
        candidates,
        enrichments,
        client,
        top_n=10,
    )

    assert [r.title for r in results] == ["The Hound of the Baskervilles"]


def test_rank_candidates_prompt_allows_fewer_than_top_n():
    candidates = [make_meta("The Hound of the Baskervilles", tmdb_id=101)]
    enrichments = {"tv/101": "Detective mystery."}
    ranked = [
        {
            "title": "The Hound of the Baskervilles",
            "explanation": "A strong match.",
            "score": 0.9,
        }
    ]
    client = make_mock_llm(json.dumps(ranked))

    rank_candidates("movies like Sherlock Holmes", "profile", candidates, enrichments, client, top_n=10)

    prompt = client.generate.call_args.args[0]
    assert "Return the 10 best. If fewer truly fit, return fewer." in prompt
    assert "Never include weak matches just to fill the count." in prompt
    assert "Return EXACTLY" not in prompt


def test_rank_prompt_limits_liked_title_claims():
    candidates = [make_meta("Endeavour", tmdb_id=201)]
    ranked = [{"title": "Endeavour", "explanation": "fits", "score": 0.9}]
    client = make_mock_llm(json.dumps(ranked))

    rank_candidates("cozy British mystery series", "profile", candidates, {}, client, top_n=1)

    prompt = client.generate.call_args.args[0]
    assert ("Name a title as one this user likes or has watched only when the taste profile "
            "or the feedback above states it as liked") in prompt
    assert 'a title under "Less like this" is one they disliked' in prompt


def test_ask_excludes_watched_titles():
    meta_watched = make_meta("Broadchurch", tmdb_id=1)
    meta_new = make_meta("Hinterland", tmdb_id=2)

    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.return_value = [meta_watched, meta_new]
    mock_tmdb.get_metadata.return_value = None

    intent_json = json.dumps({
        "genres": ["crime"], "origin_countries": ["GB"], "languages": [],
        "mood_descriptors": [], "similar_to": [], "max_runtime_minutes": None,
        "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None, "content_type": "tv",
        "top_n": 1, "platforms": [],
    })
    suggestions_json = json.dumps(["Shetland", "Vera"])
    ranked_json = json.dumps([
        {"title": "Hinterland", "explanation": "Great fit.", "score": 0.88}
    ])

    mock_llm = make_mock_llm_sequence([intent_json, suggestions_json, ranked_json])

    ctx = RecommendContext(
        taste_profile="taste profile text",
        watch_index=WatchIndex(tmdb_ids={1}, tmdb_keys={("tv", 1)}, normalized_titles={("broadchurch", "tv")}, entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=mock_llm,
        cache_dir="/tmp/test_cache",
    )

    with patch('recommender.query_engine.enrich_batch', return_value={"tv/2": "Welsh noir."}):
        results = ask("British crime drama", ctx)

    titles = [r.title for r in results]
    assert "Broadchurch" not in titles
    assert "Hinterland" in titles


def test_recommend_context_events_eager():
    """Existing callers passing events=[] still work."""
    mock_llm = make_mock_llm("")
    ctx = RecommendContext(
        taste_profile="profile",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=MagicMock(),
        llm=mock_llm,
        cache_dir="/tmp",
    )
    assert ctx.events == []


def test_recommend_context_events_lazy_loads_once():
    """Lazy loader is called once, result is cached."""
    call_count = 0

    def loader():
        nonlocal call_count
        call_count += 1
        return ["event1", "event2"]

    mock_llm = make_mock_llm("")
    ctx = RecommendContext(
        taste_profile="profile",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        tmdb_client=MagicMock(),
        llm=mock_llm,
        cache_dir="/tmp",
        _events_loader=loader,
    )
    # First access triggers loader
    assert ctx.events == ["event1", "event2"]
    # Second access uses cache
    assert ctx.events == ["event1", "event2"]
    assert call_count == 1


def test_recommend_context_events_no_loader_returns_empty():
    """No events and no loader returns empty list."""
    mock_llm = make_mock_llm("")
    ctx = RecommendContext(
        taste_profile="profile",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        tmdb_client=MagicMock(),
        llm=mock_llm,
        cache_dir="/tmp",
    )
    assert ctx.events == []


def test_user_state_excludes_dismissed_and_manual_archive():
    """ask() drops dismissed and manually-watched titles from the candidate pool."""
    meta_dismissed = make_meta("Dismissed Show", tmdb_id=111)
    meta_manual = make_meta("Already Watched", tmdb_id=222)
    meta_new = make_meta("Fresh Pick", tmdb_id=333)

    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.return_value = [meta_dismissed, meta_manual, meta_new]
    mock_tmdb.get_metadata.return_value = None

    intent_json = json.dumps({
        "genres": ["crime"], "origin_countries": ["GB"], "languages": [],
        "mood_descriptors": [], "similar_to": [], "max_runtime_minutes": None,
        "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None, "content_type": "tv",
        "top_n": 1, "platforms": [],
    })
    suggestions_json = json.dumps([])
    ranked_json = json.dumps([
        {"title": "Fresh Pick", "explanation": "Still eligible.", "score": 0.91}
    ])
    mock_llm = make_mock_llm_sequence([intent_json, suggestions_json, ranked_json])

    class FakeUserState:
        def is_manually_watched(self, meta):
            return meta.tmdb_id == 222

        def is_dismissed(self, meta):
            return meta.tmdb_id == 111

        def has_rating(self, meta):
            return False

        def get_rating(self, meta):
            return None

        def is_in_watchlist(self, meta):
            return False

    ctx = RecommendContext(
        taste_profile="taste profile text",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=mock_llm,
        cache_dir="/tmp/test_cache",
        user_state=FakeUserState(),
    )

    with patch("recommender.query_engine.enrich_batch", return_value={"tv/333": "Eligible"}):
        results = ask("British crime drama", ctx)

    titles = [r.title for r in results]
    assert "Dismissed Show" not in titles
    assert "Already Watched" not in titles
    assert titles == ["Fresh Pick"]


def test_ask_similar_to_only_uses_related_candidates_not_generic_discover():
    seed = make_meta("Sherlock Holmes", tmdb_id=10528, content_type="movie", genres=["Mystery"])
    related = make_meta(
        "The Hound of the Baskervilles",
        tmdb_id=101,
        content_type="movie",
        genres=["Mystery", "Crime"],
        vote_avg=7.4,
    )
    generic = make_meta(
        "Spirited Away",
        tmdb_id=129,
        content_type="movie",
        genres=["Animation", "Fantasy"],
        vote_avg=8.5,
    )

    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.return_value = [generic]
    mock_tmdb.get_metadata.return_value = seed
    mock_tmdb.get_related_titles.return_value = [related]

    intent_json = json.dumps({
        "genres": [], "origin_countries": [], "languages": [],
        "mood_descriptors": [], "similar_to": ["Sherlock Holmes"],
        "max_runtime_minutes": None, "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None,
        "content_type": "movie", "top_n": 1, "platforms": [],
    })
    suggestions_json = json.dumps([])
    ranked_json = json.dumps([
        {
            "title": "The Hound of the Baskervilles",
            "explanation": "A genuine Holmes-adjacent detective mystery.",
            "score": 0.91,
        }
    ])
    mock_llm = make_mock_llm_sequence([intent_json, suggestions_json, ranked_json])

    ctx = RecommendContext(
        taste_profile="taste profile text",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=mock_llm,
        cache_dir="/tmp/test_cache",
    )

    with patch("recommender.query_engine.enrich_batch", return_value={"movie/101": "Detective mystery."}):
        results = ask("Suggest me 10 movies like Sherlock Holmes", ctx)

    assert [r.title for r in results] == ["The Hound of the Baskervilles"]
    mock_tmdb.search_by_filters.assert_not_called()
    mock_tmdb.get_related_titles.assert_called_once_with(10528, "movie", size=30)


def test_ask_both_content_types_keeps_tv_and_movie_with_same_tmdb_id():
    """TMDB IDs are not globally unique; a TV show and movie can share one."""
    shared_id = 999
    tv_meta = make_meta("Shared ID Show", tmdb_id=shared_id, content_type="tv")
    movie_meta = make_meta("Shared ID Movie", tmdb_id=shared_id, content_type="movie")

    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.side_effect = [
        [tv_meta],    # tv Discover call
        [movie_meta], # movie Discover call
    ]
    mock_tmdb.get_metadata.return_value = None

    intent_json = json.dumps({
        "genres": ["drama"], "origin_countries": [], "languages": [],
        "mood_descriptors": [], "similar_to": [],
        "max_runtime_minutes": None, "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None,
        "content_type": "both", "top_n": 2, "platforms": [],
    })
    suggestions_json = json.dumps([])
    ranked_json = json.dumps([
        {"title": "Shared ID Show", "explanation": "Good TV.", "score": 0.85},
        {"title": "Shared ID Movie", "explanation": "Good movie.", "score": 0.82},
    ])
    mock_llm = make_mock_llm_sequence([intent_json, suggestions_json, ranked_json])

    ctx = RecommendContext(
        taste_profile="taste profile text",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=mock_llm,
        cache_dir="/tmp/test_cache",
    )

    with patch("recommender.query_engine.enrich_batch", return_value={
        "tv/999": "Drama series.", "movie/999": "Drama film.",
    }):
        results = ask("drama", ctx)

    titles = [r.title for r in results]
    assert "Shared ID Show" in titles
    assert "Shared ID Movie" in titles


def test_ask_llm_suggestions_respect_content_type():
    """get_metadata alt-type fallback must not inject TV shows into a movie query."""
    tv_via_alttype = make_meta("Houdini & Doyle", tmdb_id=65879, content_type="tv")

    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.return_value = []
    mock_tmdb.get_metadata.return_value = tv_via_alttype

    intent_json = json.dumps({
        "genres": ["mystery"], "origin_countries": [], "languages": [],
        "mood_descriptors": [], "similar_to": [],
        "max_runtime_minutes": None, "year_from": None, "year_to": None,
        "unwatched_only": True, "special_intent": None,
        "content_type": "movie", "top_n": 5, "platforms": [],
    })
    suggestions_json = json.dumps(["Houdini & Doyle"])
    ranked_json = json.dumps([])
    mock_llm = make_mock_llm_sequence([intent_json, suggestions_json, ranked_json])

    ctx = RecommendContext(
        taste_profile="taste profile text",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=mock_llm,
        cache_dir="/tmp/test_cache",
    )

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("mystery movies", ctx)

    assert results == []
    assert all(r.content_type == "movie" for r in results)


def make_structured_prompt_context(taste_profile, structured_profile, llm_responses):
    meta = make_meta("Broadchurch", tmdb_id=77, content_type="tv")
    mock_tmdb = MagicMock()
    mock_tmdb.search_by_filters.return_value = [meta]
    mock_tmdb.get_metadata.return_value = None
    return RecommendContext(
        taste_profile=taste_profile,
        structured_profile=structured_profile,
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[],
        tmdb_client=mock_tmdb,
        llm=make_mock_llm_sequence(llm_responses),
        cache_dir="/tmp/test_cache",
    )


def test_rank_path_uses_structured_profile_slice_when_available():
    ctx = make_structured_prompt_context(
        taste_profile="FULL PROSE PROFILE WITH IRRELEVANT FAMILY ANIMATION",
        structured_profile={
            "version": 1,
            "clusters": [
                {
                    "id": "british-crime",
                    "label": "British crime",
                    "weight": 0.9,
                    "positive_traits": ["patient procedural mystery"],
                    "negative_traits": [],
                    "co_viewing": "personal",
                    "mood_states": ["serious"],
                    "languages": ["en"],
                    "regions": ["GB"],
                    "representative_titles": ["Broadchurch"],
                },
                {
                    "id": "family-animation",
                    "label": "Family animation",
                    "weight": 1.0,
                    "positive_traits": ["gentle kid-friendly adventure"],
                    "negative_traits": [],
                    "co_viewing": "family",
                    "mood_states": [],
                    "languages": ["en"],
                    "regions": ["US"],
                    "representative_titles": ["Paddington"],
                },
            ],
            "mood_states": [],
            "creator_affinities": [],
            "language_region_affinities": [],
            "negative_preferences": [],
        },
        llm_responses=[
            json.dumps({
                "genres": ["crime"],
                "origin_countries": ["GB"],
                "languages": [],
                "mood_descriptors": ["serious"],
                "similar_to": [],
                "max_runtime_minutes": None,
                "year_from": None,
                "year_to": None,
                "unwatched_only": True,
                "special_intent": None,
                "content_type": "tv",
                "top_n": 1,
                "platforms": [],
            }),
            json.dumps(["Broadchurch"]),
            json.dumps([{
                "title": "Broadchurch",
                "explanation": "Fits serious British crime.",
                "score": 0.92,
            }]),
        ],
    )
    with patch("recommender.query_engine.enrich_batch", return_value={"tv/77": "British coastal crime."}):
        ask("serious British crime", ctx)
    prompts = [call.args[0] for call in ctx.llm.generate.call_args_list]
    combined = "\n\n".join(prompts)
    assert "Relevant taste profile slice:" in combined
    assert "British crime" in combined
    assert "Family animation" not in combined
    assert "FULL PROSE PROFILE WITH IRRELEVANT FAMILY ANIMATION" not in combined


def test_rank_path_falls_back_to_prose_profile_without_structured_profile():
    ctx = make_structured_prompt_context(
        taste_profile="FULL PROSE PROFILE",
        structured_profile=None,
        llm_responses=[
            json.dumps({
                "genres": ["crime"],
                "origin_countries": [],
                "languages": [],
                "mood_descriptors": [],
                "similar_to": [],
                "max_runtime_minutes": None,
                "year_from": None,
                "year_to": None,
                "unwatched_only": True,
                "special_intent": None,
                "content_type": "tv",
                "top_n": 1,
                "platforms": [],
            }),
            json.dumps(["Broadchurch"]),
            json.dumps([{
                "title": "Broadchurch",
                "explanation": "Fits the query.",
                "score": 0.9,
            }]),
        ],
    )
    with patch("recommender.query_engine.enrich_batch", return_value={"tv/77": "British coastal crime."}):
        ask("crime", ctx)
    prompts = [call.args[0] for call in ctx.llm.generate.call_args_list]
    assert any("FULL PROSE PROFILE" in prompt for prompt in prompts)


def test_rank_candidates_includes_context_note_in_prompt():
    from recommender import query_engine

    captured = {}

    class FakeLLM:
        provider = "fake"
        def generate(self, prompt, role="reason", max_tokens=1000, timeout=30.0):
            captured["prompt"] = prompt
            return "[]"

    cand = make_meta("Example", tmdb_id=1, content_type="movie")
    query_engine.rank_candidates(
        "something", "PROFILE", [cand], {}, FakeLLM(), top_n=1,
        context_note="Wants something short and low-energy tonight.",
    )
    assert "short and low-energy" in captured["prompt"]


def test_ask_with_intent_override_skips_parse_intent(monkeypatch):
    from recommender import query_engine
    from recommender.query_engine import QueryIntent, RecommendContext

    def boom(*a, **k):
        raise AssertionError("parse_intent must not be called when intent_override is given")
    monkeypatch.setattr(query_engine, "parse_intent", boom)

    class FakeTmdb:
        def search_by_filters(self, **k):
            return []
    class FakeLLM:
        provider = "fake"
        def generate(self, prompt, role="reason", max_tokens=1000, timeout=30.0):
            return "[]"   # no LLM suggestions

    ctx = RecommendContext(
        taste_profile="PROFILE", watch_index=None, tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = QueryIntent(
        genres=[], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=3, platforms=[],
    )
    results = query_engine.ask("ignored", ctx, intent_override=intent,
                               context_note="low energy")
    assert results == []   # no candidates -> empty, but parse_intent never ran


def _run_ask_capturing_enriched(monkeypatch, candidates, intent):
    """Run ask() with intent_override and return the titles that survived filtering.

    Captures the candidate pool handed to enrichment, which is the set of titles
    that passed candidate eligibility (including any runtime filter).
    """
    import recommender.query_engine as qe

    def _no_parse(*a, **k):
        raise AssertionError("parse_intent must not run with intent_override")
    monkeypatch.setattr(qe, "parse_intent", _no_parse)

    captured = {}

    def fake_enrich(meta_dict, cache_dir, client):
        captured["titles"] = [m.title for m in meta_dict.values()]
        return {}
    monkeypatch.setattr(qe, "enrich_batch", fake_enrich)
    monkeypatch.setattr(qe, "rank_candidates", lambda *a, **k: [])

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return list(candidates)
        def get_metadata(self, title, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    qe.ask("q", ctx, intent_override=intent)
    return captured.get("titles", [])


def _runtime_intent(content_type, max_runtime_minutes):
    return QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=max_runtime_minutes, year_from=None,
        year_to=None, unwatched_only=True, special_intent=None,
        content_type=content_type, top_n=5, platforms=[],
    )


def test_safe_query_intent_falls_back_on_invalid_content_type():
    from recommender.query_engine import _safe_query_intent
    intent = _safe_query_intent({"content_type": "audiobook"})
    assert intent.content_type == "both"


def test_safe_query_intent_keeps_valid_content_type():
    from recommender.query_engine import _safe_query_intent
    assert _safe_query_intent({"content_type": "movie"}).content_type == "movie"


def test_safe_query_intent_coerces_string_runtime():
    from recommender.query_engine import _safe_query_intent
    intent = _safe_query_intent({"max_runtime_minutes": "90"})
    assert intent.max_runtime_minutes == 90


def test_safe_query_intent_drops_invalid_runtime():
    from recommender.query_engine import _safe_query_intent
    intent = _safe_query_intent({"max_runtime_minutes": "soon"})
    assert intent.max_runtime_minutes is None


def test_ask_filters_movies_over_max_runtime(monkeypatch):
    long_movie = make_meta("Long Movie", tmdb_id=1, content_type="movie")
    long_movie.runtime_minutes = 150
    short_movie = make_meta("Short Movie", tmdb_id=2, content_type="movie")
    short_movie.runtime_minutes = 80

    titles = _run_ask_capturing_enriched(
        monkeypatch, [long_movie, short_movie], _runtime_intent("movie", 90))

    assert "Short Movie" in titles
    assert "Long Movie" not in titles


def test_ask_allows_tv_episode_under_max_runtime(monkeypatch):
    # TmdbMetadata.runtime_minutes for TV is episode runtime, not series length.
    episode = make_meta("Half Hour Show", tmdb_id=3, content_type="tv")
    episode.runtime_minutes = 45

    titles = _run_ask_capturing_enriched(
        monkeypatch, [episode], _runtime_intent("tv", 60))

    assert "Half Hour Show" in titles


def test_ask_handles_unknown_runtime_conservatively(monkeypatch):
    # Unknown runtime cannot be safely filtered; keep the candidate.
    unknown = make_meta("Unknown Runtime", tmdb_id=4, content_type="movie")
    unknown.runtime_minutes = None

    titles = _run_ask_capturing_enriched(
        monkeypatch, [unknown], _runtime_intent("movie", 90))

    assert "Unknown Runtime" in titles


def test_ask_relaxes_runtime_when_all_candidates_exceed_max(monkeypatch):
    # "movie under an hour" would otherwise drop every feature film. Rather than
    # return nothing, keep the pool so the user still sees the closest matches.
    long_one = make_meta("Long One", tmdb_id=1, content_type="movie")
    long_one.runtime_minutes = 130
    long_two = make_meta("Long Two", tmdb_id=2, content_type="movie")
    long_two.runtime_minutes = 140

    titles = _run_ask_capturing_enriched(
        monkeypatch, [long_one, long_two], _runtime_intent("movie", 60))

    assert set(titles) == {"Long One", "Long Two"}


def test_ask_runtime_fallback_adds_ranker_hint(monkeypatch):
    import recommender.query_engine as qe

    def _no_parse(*a, **k):
        raise AssertionError("parse_intent must not run with intent_override")
    monkeypatch.setattr(qe, "parse_intent", _no_parse)

    captured = {}
    monkeypatch.setattr(qe, "enrich_batch", lambda *a, **k: {})

    def fake_rank(*args, **kwargs):
        captured["context_note"] = kwargs.get("context_note")
        return []
    monkeypatch.setattr(qe, "rank_candidates", fake_rank)

    class FakeIndex:
        def is_watched(self, c):
            return False

    long_movie = make_meta("Long Only", tmdb_id=1, content_type="movie")
    long_movie.runtime_minutes = 130

    class FakeTmdb:
        def search_by_filters(self, **k):
            return [long_movie]
        def get_metadata(self, title, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    qe.ask("q", ctx, intent_override=_runtime_intent("movie", 60),
           context_note="low energy")

    note = (captured["context_note"] or "").lower()
    assert "runtime" in note
    assert "low energy" in note   # original context preserved


# --- _parse_json_response robustness ---------------------------------------

def test_parse_json_response_plain_json():
    assert _parse_json_response('{"a": 1}') == {"a": 1}


def test_parse_json_response_fenced_block():
    assert _parse_json_response('```json\n[1, 2]\n```') == [1, 2]


def test_parse_json_response_fenced_block_with_trailing_note():
    raw = (
        '```json\n'
        '[{"title": "Slow Horses"}]\n'
        '```\n\n'
        'Note: I ranked these by how closely they match the British crime brief.'
    )
    assert _parse_json_response(raw) == [{"title": "Slow Horses"}]


def test_parse_json_response_bare_json_with_trailing_note():
    raw = '[{"title": "Slow Horses"}]\n\nNote: only five candidates were plausible.'
    assert _parse_json_response(raw) == [{"title": "Slow Horses"}]


def test_parse_json_response_leading_preamble():
    raw = 'Here are the rankings:\n\n[{"title": "Slow Horses"}]'
    assert _parse_json_response(raw) == [{"title": "Slow Horses"}]


def test_parse_json_response_object_with_trailing_note():
    raw = '{"genres": ["crime"]}\n\nNote: assumed TV given "drama".'
    assert _parse_json_response(raw) == {"genres": ["crime"]}


def test_parse_json_response_rejects_non_json():
    with pytest.raises(json.JSONDecodeError):
        _parse_json_response("I could not produce a ranking for this query.")


def test_parse_json_response_preamble_containing_bracket():
    raw = 'Here are the rankings [best first]:\n\n[{"title": "Slow Horses"}]'
    assert _parse_json_response(raw) == [{"title": "Slow Horses"}]


def test_parse_json_response_preamble_containing_brace():
    raw = 'Ranked by fit (see note {below}):\n{"genres": ["crime"]}'
    assert _parse_json_response(raw) == {"genres": ["crime"]}


def test_parse_json_response_rejects_non_json_with_brackets():
    with pytest.raises(json.JSONDecodeError):
        _parse_json_response("I could not find matches [sorry].")


def _imdb_db(path, rows):
    import gzip
    from recommender.imdb_ratings import refresh

    def download(dest):
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("tconst\taverageRating\tnumVotes\n")
            for imdb_id, rating, votes in rows:
                f.write(f"{imdb_id}\t{rating}\t{votes}\n")
    refresh(path, download=download)


def test_attach_imdb_ratings_fills_known_titles_and_resolves_missing_ids(tmp_path):
    import recommender.query_engine as qe
    db = tmp_path / "imdb.db"
    _imdb_db(db, [("tt0000001", 8.2, 151638), ("tt0000002", 6.7, 39079)])
    movie = make_meta("Has ID", tmdb_id=1, content_type="movie", vote_avg=6.0)
    movie.imdb_id = "tt0000001"
    show = make_meta("Needs ID", tmdb_id=2, content_type="tv", vote_avg=7.0)
    unrated = make_meta("Not on IMDb", tmdb_id=3, content_type="movie", vote_avg=5.5)

    class FakeTmdb:
        def __init__(self):
            self.asked = []
        def get_imdb_id(self, tmdb_id, ct):
            self.asked.append((tmdb_id, ct))
            return {2: "tt0000002"}.get(tmdb_id)

    tmdb = FakeTmdb()
    qe.attach_imdb_ratings([movie, show, unrated], tmdb, db_path=str(db))

    assert sorted(tmdb.asked) == [(2, "tv"), (3, "movie")]
    assert (movie.rating, movie.rating_source) == (8.2, "imdb")
    assert (show.rating, show.rating_votes, show.rating_source) == (6.7, 39079, "imdb")
    assert (unrated.rating, unrated.rating_source) == (5.5, "tmdb")


def test_attach_imdb_ratings_without_local_copy_makes_no_calls(tmp_path):
    import recommender.query_engine as qe
    meta = make_meta("A", tmdb_id=1, content_type="tv")

    class NoCalls:
        def get_imdb_id(self, *a):
            raise AssertionError("must not resolve IDs without a ratings copy")

    qe.attach_imdb_ratings([meta], NoCalls(), db_path=str(tmp_path / "missing.db"))
    assert meta.rating_source == "tmdb"


def test_rank_prompt_names_rating_source():
    import recommender.query_engine as qe
    rated = make_meta("Rated", tmdb_id=1, vote_avg=6.0)
    rated.imdb_rating, rated.imdb_votes = 8.2, 151638
    plain = make_meta("Plain", tmdb_id=2, vote_avg=7.1)
    prompts = []

    class FakeLLM:
        provider = "fake"
        def generate(self, prompt, **k):
            prompts.append(prompt)
            return '[{"title": "Rated", "explanation": "x", "score": 0.9}]'

    results = qe.rank_candidates("q", "P", [rated, plain], {}, FakeLLM(), top_n=2)

    assert "Rated, year unknown, TV series, IMDb 8.2 from 151,638 votes" in prompts[0]
    assert "Plain, year unknown, TV series, TMDB 7.1 from 500 votes" in prompts[0]
    assert (results[0].vote_average, results[0].rating_source) == (8.2, "imdb")


def test_ask_min_rating_uses_imdb_rating_when_known(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    db = tmp_path / "imdb.db"
    _imdb_db(db, [("tt0000001", 5.0, 24367), ("tt0000002", 8.6, 32329)])
    monkeypatch.setattr(qe.config, "IMDB_RATINGS_DB_PATH", str(db))
    monkeypatch.setattr(qe.config, "MIN_RATING", 7.0)

    # TMDB says the first is good and the second is poor; IMDb says the reverse.
    tmdb_high = make_meta("TMDB High", tmdb_id=1, content_type="movie", vote_avg=7.5)
    tmdb_high.imdb_id = "tt0000001"
    tmdb_low = make_meta("TMDB Low", tmdb_id=2, content_type="movie", vote_avg=6.0)
    tmdb_low.imdb_id = "tt0000002"
    no_imdb = make_meta("No IMDb", tmdb_id=3, content_type="movie", vote_avg=7.2)

    captured = {}
    monkeypatch.setattr(qe, "enrich_batch",
                        lambda meta_dict, *a: captured.setdefault("titles", {m.title for m in meta_dict.values()}) and {})
    monkeypatch.setattr(qe, "rank_candidates", lambda *a, **k: [])

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return [tmdb_high, tmdb_low, no_imdb]
        def get_metadata(self, title, ct):
            return None
        def get_imdb_id(self, tmdb_id, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    intent = qe.QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=5, platforms=[],
    )
    qe.ask("q", ctx, intent_override=intent)

    assert captured["titles"] == {"TMDB Low", "No IMDb"}


def test_ask_rating_floor_runs_before_runtime_fallback(monkeypatch):
    """A below-floor short title must not win the runtime filter and then be
    dropped, leaving nothing; the runtime fallback keeps the longer match."""
    import recommender.query_engine as qe
    monkeypatch.setattr(qe.config, "MIN_RATING", 7.0)
    short = make_meta("Short Low", tmdb_id=1, content_type="movie", vote_avg=5.0)
    short.runtime_minutes = 50
    long_ = make_meta("Long High", tmdb_id=2, content_type="movie", vote_avg=8.0)
    long_.runtime_minutes = 130

    captured = {}
    monkeypatch.setattr(qe, "enrich_batch",
                        lambda meta_dict, *a: captured.setdefault("titles", {m.title for m in meta_dict.values()}) and {})
    monkeypatch.setattr(qe, "rank_candidates", lambda *a, **k: [])

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return [short, long_]
        def get_metadata(self, title, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir="", events=[],
    )
    qe.ask("q", ctx, intent_override=_runtime_intent("movie", 60))

    assert captured["titles"] == {"Long High"}


def _rated_lookup_ctx(qe, meta, tmp_path, monkeypatch, events=()):
    """Context whose TMDB lookup returns meta and whose IMDb copy rates it 5.0."""
    db = tmp_path / "imdb.db"
    _imdb_db(db, [("tt0000009", 5.0, 24367)])
    monkeypatch.setattr(qe.config, "IMDB_RATINGS_DB_PATH", str(db))
    meta.imdb_id = "tt0000009"

    class FakeIndex:
        entries = []

        def is_watched(self, c):
            return False

    class FakeTmdb:
        def get_metadata(self, title, ct):
            return meta if ct == meta.content_type else None
        def get_imdb_id(self, tmdb_id, ct):
            return None

    class FakeLLM:
        provider = "fake"
        def generate(self, *a, **k):
            return "Yes, keep going."

    return qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir=str(tmp_path), events=list(events),
    )


def test_why_not_rating_exit_card_matches_its_explanation(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    monkeypatch.setattr(qe.config, "MIN_RATING", 7.0)
    meta = make_meta("Bhooth Bangla", tmdb_id=9, content_type="movie", vote_avg=7.5)
    ctx = _rated_lookup_ctx(qe, meta, tmp_path, monkeypatch)

    [rec] = qe._handle_why_not("Bhooth Bangla", ctx)

    assert "IMDb 5.0 from 24,367 votes (minimum 7.0)" in rec.explanation
    assert (rec.vote_average, rec.rating_source) == (5.0, "imdb")


def test_why_not_early_exit_reports_imdb_rating(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    meta = make_meta("Bhooth Bangla", tmdb_id=9, content_type="movie", vote_avg=7.5)
    ctx = _rated_lookup_ctx(qe, meta, tmp_path, monkeypatch)
    ctx.watch_index.is_watched = lambda c: True

    [rec] = qe._handle_why_not("Bhooth Bangla", ctx)

    assert "WATCHED" in rec.explanation
    assert (rec.vote_average, rec.rating_source) == (5.0, "imdb")


def _verdict_intent(target="Mirzapur", content_type="tv"):
    import recommender.query_engine as qe
    return qe.QueryIntent(
        genres=[], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[target], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent="title_verdict", content_type=content_type,
        top_n=1, platforms=[],
    )


def _verdict_event(platform, seconds=3600, title="Mirzapur: S1E1", series_name="Mirzapur"):
    from datetime import datetime, timedelta
    from recommender.ingestion.base import WatchEvent
    return WatchEvent(platform=platform, title=title, content_type="tv",
                      series_name=series_name, watched_duration=timedelta(seconds=seconds),
                      total_duration=None, timestamp=datetime(2026, 1, 1), profile="me")


def _verdict_ctx(qe, tmp_path, monkeypatch, events=(), reply="Yes, keep going."):
    monkeypatch.setattr(qe, "enrich", lambda *a, **k: "desc")
    meta = make_meta("Mirzapur", tmdb_id=9, content_type="tv", vote_avg=7.9)
    ctx = _rated_lookup_ctx(qe, meta, tmp_path, monkeypatch, events=events)
    prompts = []

    def generate(prompt, **k):
        prompts.append(prompt)
        return reply
    ctx.llm.generate = generate
    return ctx, prompts


def test_title_verdict_reports_imdb_rating(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    ctx, _ = _verdict_ctx(qe, tmp_path, monkeypatch, events=[_verdict_event("prime")])

    [rec] = qe._handle_title_verdict("q", _verdict_intent(), ctx)

    assert (rec.vote_average, rec.rating_source) == (5.0, "imdb")


def test_title_verdict_never_reports_made_up_watch_time(monkeypatch, tmp_path):
    """A manual-list entry's 45 minutes is a placeholder, not viewing (#149)."""
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch,
                                events=[_verdict_event("manual", seconds=2700)])

    qe._handle_title_verdict("Should I finish Mirzapur", _verdict_intent(), ctx)

    assert "hours" not in prompts[0]
    assert "marked it as watched" in prompts[0]


def test_title_verdict_reports_real_watch_time(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch,
                                events=[_verdict_event("netflix", seconds=5400),
                                        _verdict_event("manual", seconds=2700)])

    qe._handle_title_verdict("Should I finish Mirzapur", _verdict_intent(), ctx)

    assert "You have watched 1.5 hours" in prompts[0]


def test_title_verdict_finds_plays_under_the_export_spelling(monkeypatch, tmp_path):
    """Prime calls it "Mirzapur:"; the watch index maps that spelling to the TMDB ID."""
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch,
                                events=[_verdict_event("prime", 7200, series_name="Mirzapur:")])
    ctx.watch_index.entries = [{"tmdb_id": 9, "title": "Mirzapur:", "content_type": "tv"}]

    qe._handle_title_verdict("Should I finish Mirzapur", _verdict_intent(), ctx)

    assert "You have watched 2.0 hours" in prompts[0]


def test_title_verdict_counts_seen_it_as_watched(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    from recommender.user_state import UserStateIndex
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch)
    ctx.user_state = UserStateIndex()
    ctx.user_state._archive_tmdb_keys.add(("tv", 9))

    qe._handle_title_verdict("Should I finish Mirzapur", _verdict_intent(), ctx)

    assert "you have finished it" in prompts[0]
    assert "not watched any" not in prompts[0]


def test_title_verdict_seen_it_wins_over_partial_plays(monkeypatch, tmp_path):
    """Two Prime episodes plus Seen it means finished, not "stopped after two" (#149)."""
    import recommender.query_engine as qe
    from recommender.user_state import UserStateIndex
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch, events=[_verdict_event("prime")])
    ctx.user_state = UserStateIndex()
    ctx.user_state._archive_tmdb_keys.add(("tv", 9))

    qe._handle_title_verdict("Should I finish Mirzapur", _verdict_intent(), ctx)

    assert "you have finished it" in prompts[0]
    assert "hours" not in prompts[0]


def test_title_verdict_answers_with_no_watch_history(monkeypatch, tmp_path):
    """'Would I like X' with no plays still gets an answer, not nothing (#149)."""
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch, reply="Probably, yes.")

    [rec] = qe._handle_title_verdict("Would I like Mirzapur", _verdict_intent(), ctx)

    assert "You have not watched any of it." in prompts[0]
    assert rec.title == "Mirzapur"
    assert rec.explanation == "Probably, yes."


def test_title_verdict_speaks_to_you_and_strips_markdown(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch, reply="**Yes, keep going.** *Mirzapur* ends well.")

    [rec] = qe._handle_title_verdict("q", _verdict_intent(), ctx)

    assert 'as "you"' in prompts[0]
    assert "Should they" not in prompts[0]
    assert rec.explanation == "Yes, keep going. Mirzapur ends well."


def test_title_verdict_says_so_when_title_not_found(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    ctx, prompts = _verdict_ctx(qe, tmp_path, monkeypatch)
    ctx.tmdb_client.get_metadata = lambda title, ct: None

    [rec] = qe._handle_title_verdict("q", _verdict_intent("No Such Show", "both"), ctx)

    assert prompts == []
    assert "couldn't find" in rec.explanation


def test_ask_routes_title_verdict_to_one_title_answer(monkeypatch, tmp_path):
    import recommender.query_engine as qe
    ctx, _ = _verdict_ctx(qe, tmp_path, monkeypatch)

    [rec] = qe.ask("Would I like Mirzapur", ctx, intent_override=_verdict_intent())

    assert rec.title == "Mirzapur"
    assert rec.explanation == "Yes, keep going."


# ── Refill, request limits, and fresher picks (#118) ────────────────────────

def _request_intent(**overrides):
    fields = dict(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=3, platforms=[],
    )
    fields.update(overrides)
    return QueryIntent(**fields)


def _request_ctx(tmdb, llm):
    return RecommendContext(
        taste_profile="P",
        watch_index=WatchIndex(tmdb_ids=set(), tmdb_keys=set(), normalized_titles=set(), entries=[]),
        events=[], tmdb_client=tmdb, llm=llm, cache_dir="/tmp/test_cache",
    )


def _ranked(*titles):
    return json.dumps([{"title": t, "explanation": "fits", "score": 0.9} for t in titles])


def test_ask_refills_when_ranking_leaves_too_few():
    movies = [make_meta(f"Movie {i}", tmdb_id=i, content_type="movie") for i in (1, 2, 3)]
    tmdb = MagicMock()
    tmdb.search_by_filters.side_effect = [movies[:1], movies]   # second call reaches further down
    tmdb.get_metadata.return_value = None
    # suggestions, rank, refill suggestions, rank of the new candidates only
    llm = make_mock_llm_sequence(["[]", _ranked("Movie 1"), "[]", _ranked("Movie 2", "Movie 3")])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent())

    assert {r.title for r in results} == {"Movie 1", "Movie 2", "Movie 3"}
    sizes = [c.kwargs["size"] for c in tmdb.search_by_filters.call_args_list]
    assert sizes == [30, 60]
    calls = llm.generate.call_args_list
    assert "Do not suggest any of these" in calls[2].args[0]
    assert "Movie 1" in calls[2].args[0]
    assert "Movie 1" not in calls[3].args[0]     # already tried, not ranked again


def test_ask_refill_is_capped_at_two_extra_rounds():
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    ids = {"A": 1, "B": 2, "C": 3, "D": 4}
    tmdb.get_metadata.side_effect = lambda t, ct: make_meta(t, tmdb_id=ids[t], content_type="movie")
    # Each pass finds one new title that the ranker rejects: three suggest + rank pairs.
    llm = make_mock_llm_sequence(['["A"]', "[]", '["B"]', "[]", '["C"]', "[]"])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(top_n=10))

    assert tmdb.search_by_filters.call_count == 3
    assert llm.generate.call_count == 6


def test_ask_empty_refill_round_does_not_end_the_loop():
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    ids = {"A": 1, "B": 2}
    tmdb.get_metadata.side_effect = lambda t, ct: make_meta(t, tmdb_id=ids[t], content_type="movie")
    # Round 1 only re-suggests A (already tried, nothing new); round 2 still runs and finds B.
    llm = make_mock_llm_sequence(['["A"]', "[]", '["A"]', '["B"]', "[]"])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(top_n=10))

    assert llm.generate.call_count == 5


def test_ask_stops_refilling_when_sources_are_exhausted():
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = None
    llm = make_mock_llm("[]")

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(top_n=10))

    assert llm.generate.call_count == 2          # first suggestions, one empty refill, then stop


def test_ask_related_titles_respect_requested_type_and_years():
    seed = make_meta("Seed", tmdb_id=10, content_type="movie")
    tv = make_meta("A Show", tmdb_id=20, content_type="tv")
    old = make_meta("Old Film", tmdb_id=30, content_type="movie")
    old.release_year = 1980
    good = make_meta("Good Film", tmdb_id=40, content_type="movie")
    good.release_year = 2005
    tmdb = MagicMock()
    tmdb.get_metadata.side_effect = lambda title, ct: seed if title == "Seed" else None
    tmdb.get_related_titles.return_value = [tv, old, good]
    llm = make_mock_llm_sequence(["[]", "[]", "[]", "[]"])
    captured = {}

    def fake_enrich(meta_dict, *a, **k):
        captured.update({m.title: m for m in meta_dict.values()})
        return {}

    with patch("recommender.query_engine.enrich_batch", side_effect=fake_enrich):
        ask("q", _request_ctx(tmdb, llm),
            intent_override=_request_intent(similar_to=["Seed"], year_from=1990, year_to=2010, top_n=1))

    assert list(captured) == ["Good Film"]


def test_ask_llm_suggestions_respect_requested_years():
    outside = make_meta("Too New", tmdb_id=50, content_type="movie")
    outside.release_year = 2022
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = outside
    llm = make_mock_llm(json.dumps(["Too New"]))

    with patch("recommender.query_engine.enrich_batch", return_value={}) as enrich:
        results = ask("q", _request_ctx(tmdb, llm),
                      intent_override=_request_intent(year_to=2010, top_n=1))

    assert results == []
    enrich.assert_not_called()



def test_rank_prompt_shows_year_and_type_so_films_differ_from_series():
    film = make_meta("Big Film", tmdb_id=1, content_type="movie")
    film.release_year = 2008
    llm = make_mock_llm("[]")

    rank_candidates("movies", "P", [film], {}, llm, 1)

    prompt = llm.generate.call_args.args[0]
    assert "Big Film, 2008, film," in prompt
    assert "feature films, not TV movies" in prompt


def test_suggestion_prompt_asks_for_forty_well_known_titles():
    llm = make_mock_llm("[]")
    _generate_suggestions("spy movies", "P", llm)
    prompt = llm.generate.call_args.args[0]
    assert "Name 40 real titles" in prompt
    assert "no TV movies, specials" in prompt


def test_suggestion_prompt_carries_refinement_notes():
    llm = make_mock_llm("[]")
    _generate_suggestions("q", "P", llm, context_note="Prefer lesser-known picks.")
    assert "Prefer lesser-known picks." in llm.generate.call_args.args[0]


def test_refill_never_relaxes_the_runtime_limit():
    long_a = make_meta("Long A", tmdb_id=1, content_type="movie")
    long_b = make_meta("Long B", tmdb_id=2, content_type="movie")
    long_a.runtime_minutes = long_b.runtime_minutes = 120
    tmdb = MagicMock()
    tmdb.search_by_filters.side_effect = [[long_a], [long_a, long_b], [long_a, long_b]]
    tmdb.get_metadata.return_value = None
    # Only the first round may relax the 60-minute ceiling; Long B must not be ranked.
    llm = make_mock_llm_sequence(["[]", _ranked("Long A"), "[]", "[]"])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", _request_ctx(tmdb, llm),
                      intent_override=_request_intent(top_n=2, max_runtime_minutes=60))

    assert [r.title for r in results] == ["Long A"]
    assert llm.generate.call_count == 4     # no rank call for the refill batch


def test_off_service_picks_from_every_round_wait_as_alternatives():
    a = make_meta("Off A", tmdb_id=1, content_type="movie")
    b = make_meta("Off B", tmdb_id=2, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.side_effect = [[a], [a, b], [a, b]]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.return_value = []
    llm = make_mock_llm_sequence(["[]", _ranked("Off A"), "[]", _ranked("Off B"), "[]"])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=2, platforms=["Netflix"]))

    # Nothing on Netflix survived, so both rounds' off-service picks come back
    # as labeled alternatives.
    assert [r.title for r in results] == ["Off A", "Off B"]
    assert all(r.not_on_platforms == ["Netflix"] for r in results)


def test_empty_platform_search_gets_one_unrestricted_suggestion_pass():
    hulu_show = make_meta("Hulu Show", tmdb_id=5, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = hulu_show
    tmdb.get_watch_providers.return_value = ["Hulu"]

    prompts = []

    def generate(prompt, **kwargs):
        prompts.append(prompt)
        if prompt.startswith("A user asked for"):
            # A compliant model omits off-platform titles when the prompt says so.
            return "[]" if "Only titles streaming on" in prompt else '["Hulu Show"]'
        return _ranked("Hulu Show")

    llm = MagicMock()
    llm.provider = "mock"
    llm.generate.side_effect = generate
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("spy series on Netflix", ctx,
                      intent_override=_request_intent(top_n=1, platforms=["netflix"]))

    # The unrestricted pass feeds the off-platform fallback instead of returning nothing.
    assert [r.title for r in results] == ["Hulu Show"]
    assert results[0].not_on_platforms == ["Netflix"]
    suggestion_prompts = [p for p in prompts if p.startswith("A user asked for")]
    # Round 1 restricted, the rescue pass unrestricted, then one more restricted
    # round before the search gives up and returns the alternative.
    assert len(suggestion_prompts) == 3
    assert "Only titles streaming on Netflix" in suggestion_prompts[0]
    assert "Only titles streaming on" not in suggestion_prompts[1]
    assert "Ignore streaming availability" in suggestion_prompts[1]
    assert "Only titles streaming on Netflix" in suggestion_prompts[2]


def test_fallback_picks_wait_for_an_on_platform_match():
    hulu_show = make_meta("Hulu Show", tmdb_id=5, content_type="movie")
    netflix_show = make_meta("Netflix Show", tmdb_id=6, content_type="movie")
    tmdb = MagicMock()
    # Discover finds nothing in the first round; the second refill reaches the Netflix title.
    tmdb.search_by_filters.side_effect = [[], [], [netflix_show]]
    tmdb.get_metadata.return_value = hulu_show
    tmdb.get_watch_providers.side_effect = (
        lambda tmdb_id, *a: ["Netflix"] if tmdb_id == 6 else ["Hulu"])

    prompts = []

    def generate(prompt, **kwargs):
        prompts.append(prompt)
        if prompt.startswith("A user asked for"):
            # A compliant model omits off-platform titles when the prompt says so.
            return "[]" if "Only titles streaming on" in prompt else '["Hulu Show"]'
        if "Hulu Show" in prompt:
            return _ranked("Hulu Show")
        return _ranked("Netflix Show")

    llm = MagicMock()
    llm.provider = "mock"
    llm.generate.side_effect = generate
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("spy movies on Netflix", ctx,
                      intent_override=_request_intent(top_n=1, platforms=["netflix"]))

    # The Hulu title waited; the bounded search kept going and found the Netflix one.
    assert [r.title for r in results] == ["Netflix Show"]
    assert results[0].not_on_platforms == []
    rank_prompts = [p for p in prompts if not p.startswith("A user asked for")]
    # The fallback pass told the ranker not to judge streaming availability.
    assert "Streaming availability does not count against fit" in rank_prompts[0]


def test_ranking_sees_only_titles_on_the_requested_platform():
    off = [make_meta(f"Off {i}", tmdb_id=i, content_type="movie") for i in range(1, 4)]
    on = make_meta("On Netflix", tmdb_id=9, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = off + [on]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.side_effect = lambda tmdb_id, *a: ["Netflix"] if tmdb_id == 9 else ["Hulu"]
    llm = make_mock_llm_sequence(["[]", _ranked("On Netflix")])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=1, platforms=["Netflix"]))

    rank_prompt = llm.generate.call_args_list[1].args[0]
    assert "On Netflix" in rank_prompt and "Off 1" not in rank_prompt
    assert [r.title for r in results] == ["On Netflix"]


def test_off_platform_fallback_survives_when_no_on_platform_pick_fits():
    off = make_meta("Spy Film", tmdb_id=1, content_type="movie")
    on = make_meta("Netflix Misfit", tmdb_id=9, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = [off, on]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.side_effect = lambda tmdb_id, *a: ["Netflix"] if tmdb_id == 9 else ["Hulu"]
    # The on-platform ranking rejects the misfit; the whole-pool ranking picks the spy film.
    llm = make_mock_llm_sequence(["[]", "[]", _ranked("Spy Film"), "[]", "[]", "[]", "[]"])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=1, platforms=["Netflix"]))

    assert [r.title for r in results] == ["Spy Film"]
    # The fallback pick says it is not on what was asked for.
    assert results[0].not_on_platforms == ["Netflix"]
    rank_prompts = [c.args[0] for c in llm.generate.call_args_list
                    if not c.args[0].startswith("A user asked for")]
    # The on-service ranking is strict; the whole-pool retry is a fallback
    # ranking and must not treat availability as required.
    assert "Streaming availability does not count against fit" not in rank_prompts[0]
    assert "Streaming availability does not count against fit" in rank_prompts[1]


def test_on_platform_picks_are_not_marked_off_platform():
    on = make_meta("On Netflix", tmdb_id=9, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = [on]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.return_value = ["Netflix"]
    llm = make_mock_llm_sequence(["[]", _ranked("On Netflix")])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=1, platforms=["Netflix"]))

    assert [r.title for r in results] == ["On Netflix"]
    assert results[0].not_on_platforms == []


def test_an_on_platform_refill_pick_replaces_the_waiting_alternatives():
    off = make_meta("Off A", tmdb_id=1, content_type="movie")
    on = make_meta("On B", tmdb_id=9, content_type="movie")
    tmdb = MagicMock()
    # Round 1 sees only the off-platform title; the refill reaches the Netflix one.
    tmdb.search_by_filters.side_effect = [[off], [off, on], [off, on]]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.side_effect = (
        lambda tmdb_id, *a: ["Netflix"] if tmdb_id == 9 else ["Hulu"])
    llm = make_mock_llm_sequence(["[]", _ranked("Off A"), "[]", _ranked("On B"), "[]"])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=2, platforms=["Netflix"]))

    # A verified on-service match survived, so the waiting alternative is
    # dropped rather than shown with its warning cleared.
    assert [r.title for r in results] == ["On B"]
    assert results[0].not_on_platforms == []


def test_empty_rescue_pass_still_gets_a_final_service_specific_pass():
    netflix_show = make_meta("Netflix Show", tmdb_id=6, content_type="movie")
    tmdb = MagicMock()
    # The rescue pass finds nothing; the final pass reaches the Netflix title.
    tmdb.search_by_filters.side_effect = [[], [], [netflix_show]]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.return_value = ["Netflix"]

    prompts = []

    def generate(prompt, **kwargs):
        prompts.append(prompt)
        if prompt.startswith("A user asked for"):
            return "[]"
        return _ranked("Netflix Show")

    llm = MagicMock()
    llm.provider = "mock"
    llm.generate.side_effect = generate
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("spy movies on Netflix", ctx,
                      intent_override=_request_intent(top_n=1, platforms=["netflix"]))

    assert [r.title for r in results] == ["Netflix Show"]
    suggestion_prompts = [p for p in prompts if p.startswith("A user asked for")]
    # Restricted first, one unrestricted rescue, then the final restricted pass.
    assert len(suggestion_prompts) == 3
    assert "Only titles streaming on Netflix" in suggestion_prompts[0]
    assert "Ignore streaming availability" in suggestion_prompts[1]
    assert "Only titles streaming on Netflix" in suggestion_prompts[2]


def test_initial_off_service_pool_is_ranked_with_availability_relaxed():
    hulu_show = make_meta("Hulu Show", tmdb_id=5, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = [hulu_show]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.return_value = ["Hulu"]
    llm = make_mock_llm_sequence(["[]", _ranked("Hulu Show"), "[]", "[]"])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("spy movies on Netflix", ctx,
                      intent_override=_request_intent(top_n=1, platforms=["netflix"]))

    # The first-round ranking only had off-service titles, so it must not
    # treat the requested service as a hard requirement.
    rank_prompt = llm.generate.call_args_list[1].args[0]
    assert "Streaming availability does not count against fit" in rank_prompt
    assert [r.title for r in results] == ["Hulu Show"]
    assert results[0].not_on_platforms == ["Netflix"]


@pytest.mark.parametrize("requested, tmdb_name", [
    ("Max", "HBO Max"),
    ("HBO Max", "Max"),
    ("hbo", "Max Amazon Channel"),
    ("hbo", "HBO Max Amazon Channel"),
    ("Apple TV Plus", "Apple TV"),
    ("Paramount Plus", "Paramount Plus Premium"),
    ("Peacock", "Peacock Premium Plus"),
])
def test_requested_platform_matches_tmdb_provider_names_by_brand(requested, tmdb_name):
    off = make_meta("Off Service", tmdb_id=1, content_type="movie")
    on = make_meta("On Service", tmdb_id=9, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = [off, on]
    tmdb.get_metadata.return_value = None
    tmdb.get_watch_providers.side_effect = (
        lambda tmdb_id, *a: [tmdb_name] if tmdb_id == 9 else ["Hulu"])
    llm = make_mock_llm_sequence(["[]", _ranked("On Service")])
    ctx = _request_ctx(tmdb, llm)
    ctx.providers_cache_dir = "/tmp/test_providers"

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", ctx, intent_override=_request_intent(top_n=1, platforms=[requested]))

    rank_prompt = llm.generate.call_args_list[1].args[0]
    assert "On Service" in rank_prompt and "Off Service" not in rank_prompt
    assert [r.title for r in results] == ["On Service"]
    assert results[0].not_on_platforms == []


def test_refill_prompt_names_suggestions_that_were_filtered_out():
    gone = make_meta("Gone Film", tmdb_id=7, content_type="movie")
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = gone
    llm = make_mock_llm_sequence(['["Gone Film"]', "[]"])
    ctx = _request_ctx(tmdb, llm)
    ctx.watch_index = WatchIndex(tmdb_ids={7}, tmdb_keys={("movie", 7)}, normalized_titles=set(), entries=[])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("q", ctx, intent_override=_request_intent())

    assert "Gone Film" in llm.generate.call_args_list[1].args[0]


# --- Owner feedback block (#115) ---

@pytest.fixture
def ratings_db(tmp_path, monkeypatch):
    import config
    db = str(tmp_path / "events.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db)
    from recommender import user_store
    user_store.init_db(db)
    return db


def _rate(db, title, ct, rating):
    from recommender import user_store
    user_store.rate_title(db, title, ct, rating)


def test_feedback_block_empty_without_ratings(ratings_db):
    from recommender.query_engine import build_feedback_block
    assert build_feedback_block() == ""


def test_feedback_block_more_less_only_with_types(ratings_db):
    from recommender.query_engine import build_feedback_block
    _rate(ratings_db, "Alpha", "movie", "more")
    _rate(ratings_db, "Beta", "tv", "more")
    _rate(ratings_db, "Gamma", "movie", "less")
    _rate(ratings_db, "Fine One", "movie", "neutral")
    block = build_feedback_block()
    assert "More like this: " in block and "Alpha (film)" in block and "Beta (TV)" in block
    assert "Less like this: Gamma (film)" in block
    assert "Fine One" not in block


def test_feedback_block_same_title_film_and_tv_stay_distinct(ratings_db):
    from recommender.query_engine import build_feedback_block
    _rate(ratings_db, "Dune", "movie", "more")
    _rate(ratings_db, "Dune", "tv", "less")
    block = build_feedback_block()
    assert "More like this: Dune (film)" in block
    assert "Less like this: Dune (TV)" in block


def test_feedback_block_follows_changes_and_clears(ratings_db):
    from recommender.query_engine import build_feedback_block
    _rate(ratings_db, "Alpha", "movie", "more")
    assert "More like this: Alpha (film)" in build_feedback_block()
    _rate(ratings_db, "Alpha", "movie", "less")
    block = build_feedback_block()
    assert "Less like this: Alpha (film)" in block and "More like this" not in block
    _rate(ratings_db, "Alpha", "movie", "clear")
    assert build_feedback_block() == ""


def test_feedback_block_caps_at_40(ratings_db):
    from recommender.query_engine import build_feedback_block
    for i in range(35):
        _rate(ratings_db, f"More{i}", "movie", "more")
    for i in range(15):
        _rate(ratings_db, f"Less{i}", "movie", "less")
    block = build_feedback_block()
    assert block.count("(film)") == 40
    more_line = next(l for l in block.splitlines() if l.startswith("More like this"))
    less_line = next(l for l in block.splitlines() if l.startswith("Less like this"))
    assert more_line.count("(film)") == 30
    assert less_line.count("(film)") == 10


def test_feedback_block_read_error_gives_empty(ratings_db, monkeypatch):
    from recommender import user_store
    from recommender.query_engine import build_feedback_block

    def boom(path):
        raise RuntimeError("db locked")
    monkeypatch.setattr(user_store, "load_ratings", boom)
    assert build_feedback_block() == ""


def _run_ask_capturing_prompts(cache_dir):
    import recommender.query_engine as qe
    cand = make_meta("Cand", tmdb_id=1, content_type="movie")
    prompts = []

    class FakeIndex:
        def is_watched(self, c):
            return False

    class FakeTmdb:
        def search_by_filters(self, **k):
            return [cand]
        def get_metadata(self, title, ct):
            return None
        def get_watch_providers(self, *a, **k):
            return []

    class FakeLLM:
        provider = "fake"
        def generate(self, prompt, *a, **k):
            prompts.append(prompt)
            return "[]"

    ctx = qe.RecommendContext(
        taste_profile="P", watch_index=FakeIndex(), tmdb_client=FakeTmdb(),
        llm=FakeLLM(), cache_dir=cache_dir, events=[],
    )
    intent = qe.QueryIntent(
        genres=["drama"], origin_countries=[], languages=[], mood_descriptors=[],
        similar_to=[], max_runtime_minutes=None, year_from=None, year_to=None,
        unwatched_only=True, special_intent=None, content_type="movie",
        top_n=5, platforms=[],
    )
    qe.ask("q", ctx, intent_override=intent)
    return prompts


def test_feedback_reaches_suggestion_and_ranking_prompts(ratings_db, tmp_path):
    _rate(ratings_db, "Alpha", "movie", "more")
    prompts = _run_ask_capturing_prompts(str(tmp_path))
    suggest = [p for p in prompts if "Name 40 real titles" in p]
    rank = [p for p in prompts if "Pick the best picks" in p]
    assert suggest and rank
    assert all("OWNER'S EXPLICIT FEEDBACK" in p and "Alpha (film)" in p for p in suggest + rank)


def test_no_ratings_leaves_prompts_untouched(ratings_db, tmp_path):
    prompts = _run_ask_capturing_prompts(str(tmp_path))
    assert prompts
    assert not any("OWNER'S EXPLICIT FEEDBACK" in p for p in prompts)


def test_feedback_cap_keeps_just_changed_rating(ratings_db):
    import sqlite3
    from recommender.query_engine import build_feedback_block
    _rate(ratings_db, "Old One", "movie", "more")
    for i in range(30):
        _rate(ratings_db, f"More{i}", "movie", "more")
    conn = sqlite3.connect(ratings_db)
    conn.execute("UPDATE title_ratings SET rated_at='2020-01-01T00:00:00', "
                 "updated_at='2020-01-01T00:00:00'")
    # Old One was rated first but edited last: updated_at is newest, rated_at is oldest.
    conn.execute("UPDATE title_ratings SET updated_at='2030-01-01T00:00:00' "
                 "WHERE title='Old One'")
    conn.commit()
    conn.close()
    assert "Old One (film)" in build_feedback_block()


def test_ask_requested_decade_replaces_min_year(monkeypatch):
    import recommender.query_engine as qe

    monkeypatch.setattr(qe.config, "MIN_YEAR", 2000)
    nineties = make_meta("Nineties Film", tmdb_id=60, content_type="movie")
    nineties.release_year = 1995
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = nineties
    llm = make_mock_llm_sequence([json.dumps(["Nineties Film"]), _ranked("Nineties Film")])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", _request_ctx(tmdb, llm),
                      intent_override=_request_intent(year_from=1990, year_to=1999, top_n=1))

    assert tmdb.search_by_filters.call_args.kwargs["year_from"] == 1990
    assert [r.title for r in results] == ["Nineties Film"]


def test_ask_min_year_still_applies_when_no_years_are_requested(monkeypatch):
    import recommender.query_engine as qe

    monkeypatch.setattr(qe.config, "MIN_YEAR", 2000)
    nineties = make_meta("Nineties Film", tmdb_id=60, content_type="movie")
    nineties.release_year = 1995
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = nineties
    llm = make_mock_llm(json.dumps(["Nineties Film"]))

    with patch("recommender.query_engine.enrich_batch", return_value={}) as enrich:
        results = ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(top_n=1))

    assert tmdb.search_by_filters.call_args.kwargs["year_from"] == 2000
    assert results == []
    enrich.assert_not_called()


def test_rank_candidates_drops_a_high_score_pick_that_misses_part_of_the_request():
    candidates = [make_meta("The Spy", tmdb_id=1), make_meta("Messiah", tmdb_id=2)]
    ranked = [
        {"title": "The Spy", "fits_request": True, "explanation": "A Mossad spy drama.", "score": 0.97},
        {"title": "Messiah", "fits_request": False,
         "explanation": "A geopolitical thriller, though only partly a spy series.", "score": 0.82},
    ]
    client = make_mock_llm(json.dumps(ranked))

    results = rank_candidates("spy series on Netflix", "profile", candidates, {}, client, top_n=3)

    assert [r.title for r in results] == ["The Spy"]
    assert "fits_request" in client.generate.call_args.args[0]


def test_ask_relaxed_runtime_tells_the_ranker_runtime_does_not_fail_the_fit_check():
    long_film = make_meta("Long Film", tmdb_id=70, content_type="movie")
    long_film.runtime_minutes = 130
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = [long_film]
    tmdb.get_metadata.return_value = None
    llm = make_mock_llm_sequence(["[]", _ranked("Long Film")])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", _request_ctx(tmdb, llm),
                      intent_override=_request_intent(max_runtime_minutes=60, top_n=1))

    rank_prompt = llm.generate.call_args_list[-1].args[0]
    assert "Runtime does not count against fits_request" in rank_prompt
    assert [r.title for r in results] == ["Long Film"]


def test_ask_end_year_only_lets_titles_before_min_year_in(monkeypatch):
    import recommender.query_engine as qe

    monkeypatch.setattr(qe.config, "MIN_YEAR", 2000)
    nineties = make_meta("Nineties Film", tmdb_id=60, content_type="movie")
    nineties.release_year = 1995
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = nineties
    llm = make_mock_llm_sequence([json.dumps(["Nineties Film"]), _ranked("Nineties Film")])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        results = ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(year_to=2010, top_n=1))

    assert tmdb.search_by_filters.call_args.kwargs["year_from"] is None
    assert [r.title for r in results] == ["Nineties Film"]


# ── Same-name titles keep their own identity ──────────────────────────────────

def _fargo_pair():
    show = make_meta("Fargo", tmdb_id=60622, content_type="tv", vote_avg=8.9)
    film = make_meta("Fargo", tmdb_id=275, content_type="movie", vote_avg=8.1)
    return show, film


def test_ranker_picks_the_numbered_candidate_when_titles_repeat():
    show, film = _fargo_pair()
    llm = make_mock_llm(json.dumps(
        [{"id": 2, "title": "Fargo", "explanation": "the film", "score": 0.9}]))

    results = rank_candidates("q", "P", [show, film], {}, llm, 1)

    assert [(r.content_type, r.tmdb_id, r.vote_average) for r in results] == [("movie", 275, 8.1)]
    assert "id: integer" in llm.generate.call_args.args[0]


def test_ranker_returns_both_same_name_titles_once_each():
    show, film = _fargo_pair()
    llm = make_mock_llm(json.dumps([
        {"id": 1, "title": "Fargo", "explanation": "the show", "score": 0.95},
        {"id": 2, "title": "Fargo", "explanation": "the film", "score": 0.9},
        {"id": 2, "title": "Fargo", "explanation": "the film again", "score": 0.9},
    ]))

    results = rank_candidates("q", "P", [show, film], {}, llm, 3)

    assert [(r.content_type, r.tmdb_id, r.explanation) for r in results] == [
        ("tv", 60622, "the show"), ("movie", 275, "the film")]


def test_ranker_without_ids_still_matches_unique_titles_by_name():
    a = make_meta("Alpha", tmdb_id=5, content_type="movie")
    llm = make_mock_llm(_ranked("Alpha"))

    results = rank_candidates("q", "P", [a], {}, llm, 1)

    assert [(r.title, r.tmdb_id) for r in results] == [("Alpha", 5)]


def test_both_same_name_candidates_are_enriched():
    show, film = _fargo_pair()
    tmdb = MagicMock()
    tmdb.search_by_filters.side_effect = lambda content_type, **kw: [show] if content_type == "tv" else [film]
    tmdb.get_metadata.return_value = None
    llm = make_mock_llm_sequence(["[]", "[]", "[]", "[]", "[]", "[]"])
    seen = {}

    def _enrich(meta_dict, *a, **kw):
        seen["metas"] = sorted((m.content_type, m.tmdb_id) for m in meta_dict.values())
        return {}

    with patch("recommender.query_engine.enrich_batch", side_effect=_enrich):
        ask("q", _request_ctx(tmdb, llm), intent_override=_request_intent(content_type="both"))

    assert seen["metas"] == [("movie", 275), ("tv", 60622)]


# ── The min_year default reaches the prompts ──────────────────────────────────

def test_intent_prompt_explains_when_to_lift_the_year_floor(monkeypatch):
    monkeypatch.setattr("config.MIN_YEAR", 2000)
    client = make_mock_llm("{}")
    parse_intent("best Hitchcock films", client)
    prompt = client.generate.call_args.args[0]
    assert "only titles from 2000 on are searched" in prompt
    assert "Do not set it just because a similar_to title is old" in prompt


def test_intent_prompt_has_no_year_floor_note_without_min_year(monkeypatch):
    monkeypatch.setattr("config.MIN_YEAR", 0)
    client = make_mock_llm("{}")
    parse_intent("best Hitchcock films", client)
    assert "are searched" not in client.generate.call_args.args[0]


def test_suggestion_prompt_names_the_year_range():
    llm = make_mock_llm("[]")
    _generate_suggestions("spy movies", "P", llm, year_from=2000)
    assert "Only titles released in 2000 or later count" in llm.generate.call_args.args[0]

    llm = make_mock_llm("[]")
    _generate_suggestions("70s thrillers", "P", llm, year_from=1970, year_to=1979)
    assert "Only titles released from 1970 to 1979 count" in llm.generate.call_args.args[0]

    llm = make_mock_llm("[]")
    _generate_suggestions("spy movies", "P", llm)
    assert "Only titles released" not in llm.generate.call_args.args[0]


def test_suggestion_prompt_names_the_platform():
    llm = make_mock_llm("[]")
    _generate_suggestions("spy series", "P", llm, platforms=["Netflix"], region="US")
    assert ("Only titles streaming on Netflix in the US count; "
            "titles on other services are removed.") in llm.generate.call_args.args[0]

    llm = make_mock_llm("[]")
    _generate_suggestions("spy series", "P", llm, platforms=["Netflix", "Hulu"])
    assert "Only titles streaming on Netflix or Hulu count" in llm.generate.call_args.args[0]

    llm = make_mock_llm("[]")
    _generate_suggestions("spy movies", "P", llm)
    assert "Only titles streaming on" not in llm.generate.call_args.args[0]


def test_ask_passes_the_min_year_floor_to_suggestions(monkeypatch):
    monkeypatch.setattr("config.MIN_YEAR", 2000)
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = None
    llm = make_mock_llm_sequence(["[]", "[]", "[]", "[]", "[]"])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("spy movies", _request_ctx(tmdb, llm), intent_override=_request_intent())

    assert "Only titles released in 2000 or later count" in llm.generate.call_args_list[0].args[0]


def test_ask_passes_the_requested_platform_to_suggestions():
    tmdb = MagicMock()
    tmdb.search_by_filters.return_value = []
    tmdb.get_metadata.return_value = None
    llm = make_mock_llm_sequence(["[]", "[]", "[]", "[]", "[]"])

    with patch("recommender.query_engine.enrich_batch", return_value={}):
        ask("spy series on Netflix", _request_ctx(tmdb, llm),
            intent_override=_request_intent(platforms=["netflix"]))

    prompt = llm.generate.call_args_list[0].args[0]
    assert "Only titles streaming on Netflix in the US count" in prompt
