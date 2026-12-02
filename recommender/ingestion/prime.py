import csv
import logging
import re
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from .base import WatchEvent, detect_language_hint, is_bonus_content

log = logging.getLogger("recommender.ingestion.prime")

MIN_WATCH_SECONDS = 20 * 60  # 20 minutes — filters abandoned/skimmed content

# Matches the season/series suffix at the end of a Prime title.
# Covers: " - Season 2", ", Season 1", " Season Two", " The Final Season", etc.
_SEASON_RE = re.compile(
    r'(?:(?:\s*[,-]\s*|\s+)(?:Season|Series)\s+(?:\d+|\w+)|\s+The\s+Final\s+Season)\s*$',
    re.IGNORECASE,
)

# Picture-quality tag newer exports append to some titles, e.g.
# "Pilot-Mozart In The Jungle Season 1 (4K UHD)" or "The Report [Ultra HD]".
_QUALITY_RE = re.compile(r'\s*[(\[](?:4K UHD|UHD|Ultra HD|HD|SD)[)\]]\s*$', re.IGNORECASE)

_KEEP_MATERIAL = {'Feature', 'Full'}

_TARGET_CSV = 'Viewing History.csv'


def _classify(title: str) -> tuple[str, str]:
    """Return (content_type, series_name) for a Prime title.

    Strategy: strip the season suffix, then split on the last '-' to separate
    the optional episode title from the series name. Episode titles may contain
    hyphens themselves (e.g. "Mid-way to Mid-town"), so we always use the last
    '-' as the separator.
    """
    title = _QUALITY_RE.sub('', title)
    base = _SEASON_RE.sub('', title)
    if base == title:
        return 'movie', title
    if '-' in base:
        series_name = base.rsplit('-', 1)[1].strip().rstrip(',')
    else:
        series_name = base.strip().rstrip(',')
    return 'tv', series_name


def _clean(s: str) -> str:
    return s.strip().strip('"')


def _parse_csv(filepath: str) -> list[WatchEvent]:
    """Parse Prime Video Viewing History CSV into WatchEvents."""
    events = []
    with open(filepath, newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            if _clean(row['Material Type Description']) not in _KEEP_MATERIAL:
                continue
            try:
                secs = float(row['Seconds Viewed'])
            except (ValueError, TypeError):
                continue
            if secs < MIN_WATCH_SECONDS:
                continue
            if is_bonus_content(row['Title']):
                continue
            try:
                timestamp = datetime.strptime(
                    _clean(row['Playback Start Datetime (UTC)']), '%Y-%m-%dT%H:%M:%SZ'
                )
            except ValueError:
                continue
            title = _clean(row['Title'])
            content_type, series_name = _classify(title)
            events.append(WatchEvent(
                platform='prime',
                title=title,
                content_type=content_type,
                series_name=series_name,
                watched_duration=timedelta(seconds=secs),
                total_duration=None,
                timestamp=timestamp,
                profile=_clean(row['Profile Type']),
                # Use series_name, not the full title -- for TV episodes the
                # title includes the episode/season text, and a Latin-script
                # show with a non-Latin episode title must not bias the
                # series-level TMDB search toward a foreign original_language.
                language_hint=detect_language_hint(series_name),
            ))
    return events


def parse(path: str) -> list[WatchEvent]:
    """Parse Prime Video watch history from a data export zip.

    Args:
        path: Path to the Prime Video data export .zip file.

    Raises:
        FileNotFoundError: If path does not exist.
        ValueError: If the file type is unsupported or the expected CSV is missing.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f'Prime Video export not found: {path}')
    if p.suffix != '.zip':
        raise ValueError(f'Prime Video path must be a .zip file, got: {path}')

    with tempfile.TemporaryDirectory(prefix='prime_') as work_dir:
        try:
            with zipfile.ZipFile(path, 'r') as zf:
                zf.extractall(work_dir)
        except zipfile.BadZipFile as exc:
            raise ValueError(f'Invalid zip file: {path} ({exc})') from exc

        found = list(Path(work_dir).rglob(_TARGET_CSV))
        if not found:
            raise ValueError(f'{_TARGET_CSV} not found inside {path}')

        log.debug('Prime Video: reading %s', found[0])
        return _parse_csv(str(found[0]))
