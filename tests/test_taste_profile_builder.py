from datetime import datetime, timedelta

from recommender.ingestion.base import WatchEvent
from recommender.taste_profile_builder import _merge_profiles, build
from tests.mock_llm import make_mock_llm, make_mock_llm_sequence


def make_event(title, series_name=None, content_type="movie", seconds=3600):
    return WatchEvent(
        platform="prime", title=title,
        content_type=content_type, series_name=series_name or title,
        watched_duration=timedelta(seconds=seconds),
        total_duration=None, timestamp=datetime(2024, 1, 1), profile="ADULT",
    )


def test_build_uses_reason_role():
    events = [make_event("DDLJ")]
    scores = {"DDLJ": 0.9}
    enrichments = {"DDLJ": "A classic Bollywood romance."}
    client = make_mock_llm("You gravitate toward Bollywood romance.")
    result = build(events, scores, enrichments, client)
    call_kwargs = client.generate.call_args[1]
    assert call_kwargs["role"] == "reason"


def test_build_returns_profile_text():
    events = [make_event("Downton Abbey", content_type="tv", series_name="Downton Abbey")]
    scores = {"Downton Abbey": 0.95}
    enrichments = {"Downton Abbey": "A lavish British period drama."}
    client = make_mock_llm("You love British prestige dramas.")
    result = build(events, scores, enrichments, client)
    assert "British" in result


def test_small_library_prompt_asks_for_cluster_sections_only():
    """A one-batch profile once came back with "Count check" sections that Home showed as tastes."""
    events = [make_event("Vera")]
    client = make_mock_llm("Your profile.")
    build(events, {"Vera": 1.0}, {"Vera": "Northern crime."}, client)
    prompt = client.generate.call_args[0][0]
    assert "one section (## heading) per cluster" in prompt
    assert "no cluster overview, summary or count check" in prompt


def test_build_includes_top_titles_in_prompt():
    events = [make_event("Show A"), make_event("Show B")]
    scores = {"Show A": 0.9, "Show B": 0.5}
    enrichments = {"Show A": "Desc A.", "Show B": "Desc B."}
    client = make_mock_llm("Your profile.")
    build(events, scores, enrichments, client)
    prompt = client.generate.call_args[0][0]  # first positional arg
    assert "Show A" in prompt
    assert "0.90" in prompt or "0.9" in prompt


def test_build_skips_titles_with_no_enrichment():
    events = [make_event("Known"), make_event("Unknown")]
    scores = {"Known": 0.8, "Unknown": 0.7}
    enrichments = {"Known": "Known description."}
    client = make_mock_llm("Your profile.")
    build(events, scores, enrichments, client)
    prompt = client.generate.call_args[0][0]
    assert "Unknown" not in prompt or "Unknown description" not in prompt


def test_merge_profiles_caps_final_profile_to_fifteen_sections():
    cluster_list = "\n".join(f"{i}. Cluster {i}" for i in range(1, 29))
    final_profile = "\n".join(
        f"## {i}. Cluster {i}\nYou like pattern {i}."
        for i in range(1, 18)
    )
    client = make_mock_llm_sequence([cluster_list, final_profile])

    result = _merge_profiles(["batch profile"], client)

    headings = [line for line in result.splitlines() if line.startswith("## ")]
    assert len(headings) == 15
    assert headings[-1] == "## 15. Cluster 15"
    assert "## 16. Cluster 16" not in result


def test_merge_profiles_reorders_family_sections_after_personal_before_capping():
    family_clusters = [
        "Disney/Pixar Animated Canon",
        "Disney Channel & Family Television",
        "Christmas & Holiday Content",
    ]
    personal_clusters = [
        "British Crime & Police Drama",
        "Prestige American Institutional Drama",
        "Spy & Espionage Thriller",
        "Romantic Period Drama",
        "Musical Drama & Biography",
        "Investigative Documentary & True Story",
        "Philosophical Science Fiction",
        "Nordic Noir & Remote Setting Crime",
        "Political Satire & Current Affairs Media",
        "Food, Culinary & Travel Documentary",
        "South Asian Cinema & Indian Content",
        "Psychological & Puzzle-Box Thriller",
        "Slow-Burn Prestige Crime & Noir",
    ]
    all_clusters = family_clusters + personal_clusters
    cluster_list = "\n".join(
        f"{index}. {cluster}"
        for index, cluster in enumerate(all_clusters, start=1)
    )
    final_profile = "\n".join(
        f"## {index}. {cluster}\nYou like {cluster}."
        for index, cluster in enumerate(all_clusters, start=1)
    )
    client = make_mock_llm_sequence([cluster_list, final_profile])

    result = _merge_profiles(["batch profile"], client)

    headings = [line for line in result.splitlines() if line.startswith("## ")]
    assert len(headings) == 15
    assert headings[0] == "## 1. British Crime & Police Drama"
    assert headings[12] == "## 13. Slow-Burn Prestige Crime & Noir"
    assert headings[13] == "## 14. Disney/Pixar Animated Canon"
    assert headings[14] == "## 15. Disney Channel & Family Television"
    assert "Christmas & Holiday Content" not in result
    for index, heading in enumerate(headings, start=1):
        assert heading.startswith(f"## {index}. ")

    final_prompt = client.generate.call_args_list[1].args[0]
    cluster_block = final_prompt.split("CONSOLIDATED CLUSTERS:\n", 1)[1]
    cluster_block = cluster_block.split("\n\nWrite the final", 1)[0]
    assert cluster_block.splitlines()[0] == "1. British Crime & Police Drama"


def _dated(title, day):
    e = make_event(title)
    e.timestamp = datetime(2024, 1, day)
    return e


def test_sort_scored_ties_go_to_most_recent():
    from recommender.taste_profile_builder import sort_scored
    events = [_dated("Old", 1), _dated("Newest", 20), _dated("Mid", 10), _dated("Liked", 2)]
    scores = {"Old": 1.0, "Newest": 1.0, "Mid": 1.0, "Liked": 1.3}
    enrichments = {t: "x" for t in scores}
    assert [t for t, _ in sort_scored(events, scores, enrichments)] == ["Liked", "Newest", "Mid", "Old"]


def test_equal_weight_prompt_when_signals_off(monkeypatch):
    import config
    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    client = make_mock_llm("profile")
    build([make_event("A")], {"A": 1.0}, {"A": "x"}, client)
    prompt = client.generate.call_args[0][0]
    assert "0.3 for titles known only from a downloads list" in prompt
    assert "engagement" not in prompt
    assert "finish" not in prompt


def test_engagement_prompt_when_signals_on(monkeypatch):
    import config
    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", True)
    client = make_mock_llm("profile")
    build([make_event("A")], {"A": 0.5}, {"A": "x"}, client)
    prompt = client.generate.call_args[0][0]
    assert "sorted by engagement score" in prompt
    assert "consistently finish" in prompt


def test_sort_scored_ignores_synthetic_timestamps():
    from recommender.taste_profile_builder import sort_scored
    manual = _dated("Manual", 28)
    manual.platform = "manual"
    events = [_dated("Real", 5), manual]
    scores = {"Real": 1.0, "Manual": 1.0}
    enrichments = {t: "x" for t in scores}
    assert [t for t, _ in sort_scored(events, scores, enrichments)] == ["Real", "Manual"]


def test_batch_fingerprint_changes_with_mode(monkeypatch):
    import config
    from recommender.taste_profile_builder import _batch_fingerprint
    scored = [("A", 1.0)]
    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", False)
    off = _batch_fingerprint(scored)
    monkeypatch.setattr(config, "USE_VIEWING_SIGNALS", True)
    assert _batch_fingerprint(scored) != off


def _archive_event_for(db_path, title, tmdb_id=None, content_type="movie"):
    from recommender import user_store
    user_store.init_db(db_path)
    user_store.add_to_archive(db_path, title, content_type, tmdb_id)


def test_archive_entries_become_scored_titles_with_unknown_dates(tmp_path, monkeypatch):
    import config
    import recommender.setup as setup
    from recommender.signals import compute_scores
    from recommender.taste_profile_builder import sort_scored
    db = str(tmp_path / "events.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db)
    _archive_event_for(db, "Casablanca")
    _archive_event_for(db, "Zodiac")
    archive = setup._archive_events()
    assert {e.platform for e in archive} == {"archive"}
    events = [_dated("Real", 5)] + archive
    scores = compute_scores(events, {})
    assert set(scores) == {"Real", "Casablanca", "Zodiac"}
    enrichments = {t: "x" for t in scores}
    # Tap dates are today, yet the real watch still comes first; archive ties sort by title.
    assert [t for t, _ in sort_scored(events, scores, enrichments)] == ["Real", "Casablanca", "Zodiac"]


def test_archive_title_also_watched_is_indexed_once(tmp_path, monkeypatch):
    import config
    import recommender.setup as setup
    from recommender import watch_index as wi
    from recommender.tmdb_client import TmdbMetadata
    db = str(tmp_path / "events.db")
    monkeypatch.setattr(config, "EVENT_DB_PATH", db)
    _archive_event_for(db, "Casablanca", tmdb_id=289)
    watched = _dated("Casablanca", 5)
    meta = {("Casablanca", "movie"): TmdbMetadata(
        tmdb_id=289, content_type="movie", title="Casablanca",
        runtime_minutes=100, vote_average=8.0, vote_count=1000)}
    index = wi.build([watched] + setup._archive_events(), meta)
    assert [e["title"] for e in index.entries] == ["Casablanca"]


def test_batch_prompts_ask_for_cluster_counts():
    single = make_mock_llm("profile")
    build([make_event("A")], {"A": 1.0}, {"A": "x"}, single)
    assert "exactly one cluster" in single.generate.call_args[0][0]

    from recommender.taste_profile_builder import _build_batch_profile
    batch = make_mock_llm("profile")
    _build_batch_profile([("A", 1.0)], {"A": "x"}, 1, 2, batch)
    assert "exactly one cluster" in batch.generate.call_args[0][0]


def test_merge_prompt_orders_by_summed_share():
    client = make_mock_llm_sequence(["1. Hindi (~90 titles)\n2. Blockbusters (~80 titles)", "## 1. Hindi\ntext"])
    _merge_profiles(["batch one", "batch two"], client)
    cluster_prompt = client.generate.call_args_list[0][0][0]
    assert "sum" in cluster_prompt and "total share, largest first" in cluster_prompt
    assert "importance" not in cluster_prompt
    write_prompt = client.generate.call_args_list[1][0][0]
    assert "in the order given" in write_prompt


def test_batch_fingerprint_includes_prompt_version(monkeypatch):
    import recommender.taste_profile_builder as tpb
    before = tpb._batch_fingerprint([("A", 1.0)])
    monkeypatch.setattr(tpb, "_PROMPT_VERSION", "counts-v2")
    assert tpb._batch_fingerprint([("A", 1.0)]) != before


def test_archive_entry_with_history_tmdb_id_is_dropped(tmp_path, monkeypatch):
    import json
    import config
    import recommender.setup as setup
    db = str(tmp_path / "events.db")
    index = tmp_path / "watch_index.json"
    index.write_text(json.dumps([{"tmdb_id": 289, "title": "Casablanca", "content_type": "movie",
                                  "platforms": ["netflix"], "last_watched": ""}]))
    monkeypatch.setattr(config, "EVENT_DB_PATH", db)
    monkeypatch.setattr(config, "WATCH_INDEX_PATH", str(index))
    _archive_event_for(db, "Casablanca (1942)", tmdb_id=289)
    _archive_event_for(db, "Zodiac", tmdb_id=1949)
    kept = setup._drop_archive_duplicates(setup._archive_events(), [])
    assert [e.title for e in kept] == ["Zodiac"]


def test_archive_id_does_not_rewrite_provider_title_hint():
    import recommender.setup as setup
    watched = _dated("Casablanca", 5)
    archive = _dated("Casablanca", 6)
    archive.platform = "archive"
    archive.tmdb_id_hint = 999
    assert setup._build_tmdb_id_hints([watched, archive]) == {}
    assert setup._build_tmdb_id_hints([archive]) == {("Casablanca", "movie"): 999}


def test_batched_merge_gets_less_titles(monkeypatch):
    import config
    monkeypatch.setattr(config, "PROFILE_BATCH_SIZE", 1)
    monkeypatch.setattr("recommender.taste_profile_builder._load_cached_batches", lambda fp, total: [None] * total)
    monkeypatch.setattr("recommender.taste_profile_builder._save_batch", lambda *a: None)
    monkeypatch.setattr("recommender.taste_profile_builder._clear_batch_cache", lambda: None)
    scores = {"A": 1.0, "B": 1.0}
    enrichments = {"A": "a", "B": "b"}
    client = make_mock_llm_sequence(["batch one", "batch two", "1. Crime (~2 titles)",
                                     "## 1. Crime\ntext\n\n## What you tend to skip\nHorror."])
    client.was_truncated = False

    result = build([], scores, enrichments, client, negative_prefs=["The Conjuring"])

    merge_prompt = client.generate.call_args_list[-1].args[0]
    assert '"The Conjuring"' in merge_prompt
    assert result.endswith("## What you tend to skip\nHorror.")


def test_merge_keeps_the_skip_section_when_clusters_are_capped():
    cluster_list = "\n".join(f"{i}. Cluster {i}" for i in range(1, 16))
    final_profile = "\n".join(f"## {i}. Cluster {i}\nYou like pattern {i}." for i in range(1, 16))
    final_profile += "\n## What you tend to skip\nHorror."
    client = make_mock_llm_sequence([cluster_list, final_profile])

    result = _merge_profiles(["batch profile"], client, negative_section="\n\nLess: x.")

    headings = [line for line in result.splitlines() if line.startswith("## ")]
    assert len(headings) == 16
    assert headings[-1] == "## What you tend to skip"


def test_skip_patterns_returns_the_skip_section_as_plain_text():
    from recommender.taste_profile_builder import skip_patterns
    text = "## Spy thrillers\n\nTradecraft.\n\n## What you tend to skip\n\nMostly **horror**,\nlike *It*.\n"
    assert skip_patterns(text) == "Mostly horror, like It."
    assert skip_patterns("## Spy thrillers\n\nTradecraft.\n") == ""


def _batched(monkeypatch):
    import config
    monkeypatch.setattr(config, "PROFILE_BATCH_SIZE", 1)
    monkeypatch.setattr("recommender.taste_profile_builder._load_cached_batches", lambda fp, total: [None] * total)
    saved = []
    monkeypatch.setattr("recommender.taste_profile_builder._save_batch", lambda i, *a: saved.append(i))
    monkeypatch.setattr("recommender.taste_profile_builder._clear_batch_cache", lambda: None)
    monkeypatch.setattr("recommender.taste_profile_builder.time.sleep", lambda s: None)
    return saved


def test_build_stops_on_a_batch_error_marked_final(monkeypatch):
    """A usage cutoff mid-build used to drop the batch and merge a profile without it."""
    import pytest
    from recommender.llm import LLMNoRetryError

    saved = _batched(monkeypatch)
    client = make_mock_llm_sequence(["batch one", LLMNoRetryError("type=usage_reserve"), "merged"])
    client.was_truncated = False

    with pytest.raises(RuntimeError, match=r"batch 2/2 failed: type=usage_reserve.*resume"):
        build([], {"A": 1.0, "B": 0.5}, {"A": "a", "B": "b"}, client)

    assert client.generate.call_count == 2  # no retry, no merge
    assert saved == [0]


def test_build_stops_when_a_batch_keeps_failing(monkeypatch):
    import pytest

    _batched(monkeypatch)
    client = make_mock_llm_sequence(["batch one"] + [Exception("bad reply")] * 3 + ["merged"])
    client.was_truncated = False

    with pytest.raises(RuntimeError, match="batch 2/2 failed: bad reply"):
        build([], {"A": 1.0, "B": 0.5}, {"A": "a", "B": "b"}, client)

    assert client.generate.call_count == 4  # three tries, then stop before the merge


def test_build_tries_a_busy_tollfree_batch_three_times_in_all(monkeypatch):
    """The client's three busy tries used to be run three times over by the builder: 9 requests."""
    import pytest
    from recommender.llm import OpenAIClient
    from tests.test_llm import _tollfree_error, _tollfree_sdk

    _batched(monkeypatch)
    requests, _, _ = _tollfree_sdk(monkeypatch, lambda request: _tollfree_error(
        503, "busy", "provider claude is busy: no free slot within 60 s", {"retry-after": "60"}))
    client = OpenAIClient(api_key="test-key", models={"reason": "claude/sonnet-5-5"},
                          base_url="http://127.0.0.1:8096/v1", tollfree=True)

    with pytest.raises(RuntimeError, match="batch 1/2 failed: tollfree still busy after 3 tries"):
        build([], {"A": 1.0, "B": 0.5}, {"A": "a", "B": "b"}, client)

    assert len(requests) == 3


def test_cluster_list_output_limit_comes_from_config(monkeypatch):
    import config
    monkeypatch.setattr(config, "TOKENS_PROFILE_CLUSTERS", 1234)
    client = make_mock_llm_sequence(["1. Hindi (~90 titles)", "## 1. Hindi\ntext"])
    _merge_profiles(["batch one", "batch two"], client)
    assert client.generate.call_args_list[0][1]["max_tokens"] == 1234
