"""Hand a watchlist title to Radarr (movies) or Sonarr (TV).

Both services share the v3 REST API shape. Every failure raises ArrError with a
message that is safe to show on the card: what went wrong, in plain words.
"""

import logging
from dataclasses import dataclass

import requests

log = logging.getLogger("recommender.arr")

TIMEOUT_SECONDS = 15


class ArrError(Exception):
    """A failure the owner can read and act on."""


@dataclass(frozen=True)
class ArrResult:
    """What a send did. already_there is True when the title was in the service before the click."""
    already_there: bool
    open_url: str


class ArrClient:
    def __init__(self, name: str, base_url: str, api_key: str):
        self.name = name  # "Radarr" or "Sonarr", for messages
        self.base_url = base_url.strip().rstrip("/")
        self.api_key = api_key.strip()

    def _request(self, method: str, path: str, **kwargs):
        try:
            resp = requests.request(
                method, f"{self.base_url}/api/v3/{path}",
                headers={"X-Api-Key": self.api_key}, timeout=TIMEOUT_SECONDS, **kwargs,
            )
        except requests.ConnectionError:
            raise ArrError(f"Could not reach {self.base_url}. Check the address in Settings.")
        except requests.Timeout:
            raise ArrError(f"{self.name} at {self.base_url} did not answer in {TIMEOUT_SECONDS} seconds.")
        except requests.RequestException as exc:
            raise ArrError(f"Could not call {self.name}: {exc}")
        if resp.status_code == 401:
            raise ArrError(f"{self.name} rejected the API key. Check it in Settings.")
        if resp.status_code >= 400:
            raise ArrError(f"{self.name} refused it: {_error_text(resp)}")
        try:
            return resp.json()
        except ValueError:
            raise ArrError(f"{self.name} at {self.base_url} did not answer like {self.name}. Check the address in Settings.")

    def status(self) -> dict:
        return self._request("GET", "system/status")

    def root_folders(self) -> list[dict]:
        return self._request("GET", "rootfolder")

    def quality_profiles(self) -> list[dict]:
        return self._request("GET", "qualityprofile")

    def _destination(self, root_folder: str, quality_profile: str) -> tuple[str, int]:
        """The chosen root folder path and profile id; the first of each when none is chosen."""
        folders = self.root_folders()
        profiles = self.quality_profiles()
        if not folders:
            raise ArrError(f"{self.name} has no root folder. Add one in {self.name} first.")
        if not profiles:
            raise ArrError(f"{self.name} has no quality profile. Add one in {self.name} first.")
        path = next((f["path"] for f in folders if f["path"] == root_folder), None)
        if root_folder and path is None:
            raise ArrError(f"Root folder {root_folder} is not in {self.name}. Pick one in Settings.")
        profile_id = next((p["id"] for p in profiles if p["name"] == quality_profile), None)
        if quality_profile and profile_id is None:
            raise ArrError(f"Quality profile {quality_profile} is not in {self.name}. Pick one in Settings.")
        return path or folders[0]["path"], profile_id if profile_id is not None else profiles[0]["id"]

    def add_movie(self, title: str, tmdb_id: int, root_folder: str, quality_profile: str) -> ArrResult:
        """Add a movie monitored and search for it now. Radarr is asked first, so a repeat click is not an error."""
        open_url = f"{self.base_url}/movie/{tmdb_id}"
        if self._request("GET", "movie", params={"tmdbId": tmdb_id}):
            return ArrResult(already_there=True, open_url=open_url)
        path, profile_id = self._destination(root_folder, quality_profile)
        self._request("POST", "movie", json={
            "title": title, "tmdbId": tmdb_id, "qualityProfileId": profile_id,
            "rootFolderPath": path, "monitored": True,
            "addOptions": {"searchForMovie": True},
        })
        return ArrResult(already_there=False, open_url=open_url)

    def add_series(self, title: str, tvdb_id: int, root_folder: str, quality_profile: str) -> ArrResult:
        """Add a show monitored, every season, and search for the missing episodes now."""
        for existing in self._request("GET", "series"):
            if existing.get("tvdbId") == tvdb_id:
                return ArrResult(already_there=True, open_url=f"{self.base_url}/series/{existing['titleSlug']}")
        found = self._request("GET", "series/lookup", params={"term": f"tvdb:{tvdb_id}"})
        if not found:
            raise ArrError(f"Sonarr could not find {title} (TheTVDB {tvdb_id}).")
        path, profile_id = self._destination(root_folder, quality_profile)
        series = found[0]
        series.update({
            "qualityProfileId": profile_id, "rootFolderPath": path, "monitored": True,
            "seasonFolder": True,
            "addOptions": {"monitor": "all", "searchForMissingEpisodes": True},
        })
        self._request("POST", "series", json=series)
        return ArrResult(already_there=False, open_url=f"{self.base_url}/series/{series['titleSlug']}")


def _error_text(resp: requests.Response) -> str:
    """Radarr and Sonarr answer a bad add with a list of {errorMessage}; fall back to the status."""
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    if isinstance(body, list):
        messages = [str(item.get("errorMessage")) for item in body if isinstance(item, dict) and item.get("errorMessage")]
        if messages:
            return "; ".join(messages)
    if isinstance(body, dict) and body.get("message"):
        return str(body["message"])
    return f"HTTP {resp.status_code}"


def radarr_client(url: str, api_key: str) -> ArrClient | None:
    return ArrClient("Radarr", url, api_key) if url.strip() and api_key.strip() else None


def sonarr_client(url: str, api_key: str) -> ArrClient | None:
    return ArrClient("Sonarr", url, api_key) if url.strip() and api_key.strip() else None
