from dataclasses import dataclass, field


@dataclass
class Recommendation:
    title: str
    content_type: str
    score: float
    vote_average: float
    genres: list[str]
    explanation: str
    streaming_providers: list[str] = field(default_factory=list)
    # Which service vote_average came from: "imdb" or "tmdb".
    rating_source: str = "tmdb"
    # Requested platform brands this pick is NOT on. Set only when nothing on
    # those platforms fit and search fell back to other services.
    not_on_platforms: list[str] = field(default_factory=list)
    # The TMDB title this pick was ranked as. Two titles can share a name
    # (Fargo the show and the film), so the card uses this, not the title.
    tmdb_id: int | None = None
