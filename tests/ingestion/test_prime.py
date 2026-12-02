import csv
import io
import zipfile
from datetime import datetime, timedelta

import pytest

from recommender.ingestion.prime import parse

_PRIME_FIELDS = [
    "Material Type Description",
    "Seconds Viewed",
    "Playback Start Datetime (UTC)",
    "Title",
    "Profile Type",
]


def _make_prime_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_PRIME_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field, "") for field in _PRIME_FIELDS})
    return buf.getvalue().encode()


def _make_zip(contents: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in contents.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _row(**kwargs) -> dict:
    defaults = {
        "Material Type Description": "Feature",
        "Seconds Viewed": "2400",
        "Playback Start Datetime (UTC)": "2026-01-01T10:00:00Z",
        "Title": "Dune",
        "Profile Type": "adult",
    }
    defaults.update(kwargs)
    return defaults


def _write_export_zip(tmp_path, rows: list[dict], member_name: str = "Viewing History.csv") -> str:
    csv_bytes = _make_prime_csv(rows)
    zip_bytes = _make_zip({member_name: csv_bytes})
    export_path = tmp_path / "prime_export.zip"
    export_path.write_bytes(zip_bytes)
    return str(export_path)


def test_parse_zip_skips_non_feature_material_and_short_watches(tmp_path):
    export_path = _write_export_zip(
        tmp_path,
        [
            _row(Title="Dune"),
            _row(Title="Short Clip", **{"Material Type Description": "Trailer"}),
            _row(Title="Too Short", **{"Seconds Viewed": "1199"}),
        ],
    )

    events = parse(export_path)

    assert [event.title for event in events] == ["Dune"]


def test_parse_zip_skips_bonus_content_titles(tmp_path):
    export_path = _write_export_zip(
        tmp_path,
        [
            _row(Title="Dune"),
            _row(Title="Dune Featurette"),
            _row(Title="Behind the Scenes: Dune"),
        ],
    )

    events = parse(export_path)

    assert [event.title for event in events] == ["Dune"]


def test_parse_zip_sets_language_hint_for_non_latin_titles(tmp_path):
    export_path = _write_export_zip(
        tmp_path,
        [_row(Title="डॉन"), _row(Title="Dune")],
    )

    events = parse(export_path)

    by_title = {e.title: e for e in events}
    assert by_title["डॉन"].language_hint == "hi"
    assert by_title["Dune"].language_hint is None


def test_parse_zip_tv_language_hint_derived_from_series_name_not_episode_title(tmp_path):
    """A Latin-script show with a non-Latin episode title must not bias the
    series-level TMDB search toward a foreign original_language -- the hint
    has to come from the series name, since that's the lookup key used."""
    export_path = _write_export_zip(
        tmp_path,
        [_row(Title="डॉन - Breaking Bad, Season 1", **{"Seconds Viewed": "2700"})],
    )

    events = parse(export_path)

    assert len(events) == 1
    assert events[0].content_type == "tv"
    assert events[0].series_name == "Breaking Bad"
    assert events[0].language_hint is None


def test_parse_zip_classifies_tv_and_movies(tmp_path):
    export_path = _write_export_zip(
        tmp_path,
        [
            _row(Title="Dune"),
            _row(
                Title="Pilot - The Boys, Season 1",
                **{
                    "Seconds Viewed": "2700",
                    "Playback Start Datetime (UTC)": "2026-02-01T12:00:00Z",
                },
            ),
        ],
    )

    events = parse(export_path)

    movie_event = next(event for event in events if event.content_type == "movie")
    tv_event = next(event for event in events if event.content_type == "tv")
    assert movie_event.title == "Dune"
    assert tv_event.series_name == "The Boys"
    assert tv_event.watched_duration == timedelta(seconds=2700)
    assert tv_event.timestamp == datetime(2026, 2, 1, 12, 0, 0)


def test_parse_zip_ignores_picture_quality_tags(tmp_path):
    """Newer exports end some titles with a quality tag like "(4K UHD)", and
    some write "Show -Season 1" with no space after the dash. Both must still
    land on the show (or the movie) by name."""
    titles = [
        "Pilot-Mozart In The Jungle Season 1 (4K UHD)",
        "Pilot-One Mississippi -Season 1 (4K UHD)",
        "The Report [Ultra HD]",
        "War (Hindi)",
    ]
    export_path = _write_export_zip(
        tmp_path,
        [
            _row(Title=title, **{"Playback Start Datetime (UTC)": f"2026-02-0{i + 1}T12:00:00Z"})
            for i, title in enumerate(titles)
        ],
    )

    events = parse(export_path)

    assert [(e.content_type, e.series_name) for e in events] == [
        ("tv", "Mozart In The Jungle"),
        ("tv", "One Mississippi"),
        ("movie", "The Report"),
        ("movie", "War (Hindi)"),
    ]
    assert events[0].title == titles[0]


def test_parse_zip_sets_platform_and_total_duration_none(tmp_path):
    export_path = _write_export_zip(tmp_path, [_row(Title="Dune"), _row(Title="Arrival")])

    events = parse(export_path)

    assert all(event.platform == "prime" for event in events)
    assert all(event.total_duration is None for event in events)


def test_parse_raises_for_non_zip_extension(tmp_path):
    export_path = tmp_path / "prime_export.csv"
    export_path.write_text("not a zip")

    with pytest.raises(ValueError, match=r"\.zip file"):
        parse(str(export_path))


def test_parse_raises_for_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        parse(str(tmp_path / "missing.zip"))


def test_parse_raises_for_corrupt_zip(tmp_path):
    export_path = tmp_path / "bad.zip"
    export_path.write_text("not a zip")

    with pytest.raises(ValueError, match="Invalid zip file"):
        parse(str(export_path))


def test_parse_raises_for_missing_csv_in_zip(tmp_path):
    export_path = tmp_path / "prime_export.zip"
    export_path.write_bytes(_make_zip({"other.txt": b"no csv"}))

    with pytest.raises(ValueError, match="Viewing History.csv"):
        parse(str(export_path))


def test_clean_extraction_bad_zip_after_prior_success_does_not_reuse_stale_csv(tmp_path):
    good_export = tmp_path / "good.zip"
    good_export.write_bytes(_make_zip({"Viewing History.csv": _make_prime_csv([_row(Title="Good Film")])}))

    events = parse(str(good_export))
    assert len(events) == 1

    bad_export = tmp_path / "bad.zip"
    bad_export.write_text("corrupt")

    with pytest.raises(ValueError, match="Invalid zip file"):
        parse(str(bad_export))
