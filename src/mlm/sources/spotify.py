from __future__ import annotations

from loguru import logger

from .base import BaseSource, SourceTrack, seen_urls

_client_initialized = False


def ensure_client() -> None:
    """
    Initialize spotdl's Spotify Web API client once per process, using spotDL's own
    public client credentials (the same ones its CLI uses) — no personal Spotify
    Developer account is needed for read-only playlist access.
    """
    global _client_initialized
    if _client_initialized:
        return
    from spotdl.utils.config import SPOTIFY_OPTIONS
    from spotdl.utils.spotify import SpotifyClient

    SpotifyClient.init(
        client_id=SPOTIFY_OPTIONS["client_id"],
        client_secret=SPOTIFY_OPTIONS["client_secret"],
        no_cache=True,
    )
    _client_initialized = True


class SpotifySource(BaseSource):
    """
    Spotify playlist source. Spotify never serves downloadable audio — polling only
    lists track metadata (name, artists, spotify track url). The actual audio is
    resolved via a YouTube search at download time (see pipeline.download).
    """

    def poll(self) -> list[SourceTrack]:
        ensure_client()

        from spotdl.types.playlist import Playlist

        already_seen = seen_urls()

        try:
            # fetch_songs=False: one lightweight playlist API call, no per-track
            # artist/album lookups — polling only needs name + artists + url.
            _, songs = Playlist.get_metadata(self.config.url)
        except Exception as e:
            logger.error("Failed to fetch Spotify playlist {}: {}", self.config.url, e)
            return []

        new: list[SourceTrack] = []
        for song in songs:
            if not song.url or song.url in already_seen:
                continue
            artists = ", ".join(song.artists) if song.artists else (song.artist or "")
            new.append(
                SourceTrack(
                    url=song.url,
                    source_id=self.source_id,
                    title=song.name or "",
                    uploader=artists,
                )
            )

        return new
