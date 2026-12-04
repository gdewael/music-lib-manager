from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel


class SourceConfig(BaseModel):
    type: Literal[
        "youtube_playlist",
        "soundcloud_likes",
        "soundcloud_playlist",
        "spotify_playlist",
        "local_folder",
    ]
    # For local_folder, this is a filesystem path instead of a URL — reused rather than
    # adding a separate field, since every other source type treats it as a locator too.
    url: str
    poll_interval_minutes: int = 60
    name: str  # friendly label for this source's M3U playlist

    @property
    def source_id(self) -> str:
        return f"{self.type}:{self.url}"


class DownloadConfig(BaseModel):
    format: str = "bestaudio"
    preferred_codec: str = "opus"  # "keep" to skip transcoding
    max_filesize_mb: int = 200
    # When true, a local_folder source file already in a lossless format (FLAC/WAV/AIFF/WV/APE)
    # is copied through untouched instead of transcoded to preferred_codec. Off by default —
    # the unified pipeline transcodes everything the same way unless you opt out.
    preserve_lossless: bool = False
    # YouTube-search fallback (SoundCloud DRM/Go+): a search result whose length differs from
    # the SoundCloud original by more than max(this, 10% of the original) is rejected as a
    # likely different version (extended mix, live take, music video with a long intro, ...).
    search_duration_tolerance_seconds: float = 15.0


class DedupConfig(BaseModel):
    fingerprint_match_threshold: float = 0.85
    duration_tolerance_seconds: float = 5.0


class EssentiaConfig(BaseModel):
    script_path: str = ""  # absolute path to tag_music.py; empty = skip
    genre_count: int = 3
    genre_threshold_pct: float = 15.0
    mood_threshold_pct: float = 0.5
    genre_format: str = "parent_child"


class LLMConfig(BaseModel):
    model: str = "claude-haiku-4-5"
    anthropic_api_key: str = ""  # or use the ANTHROPIC_API_KEY env var (recommended)


class ArtworkConfig(BaseModel):
    embed: bool = True


class ReplayGainConfig(BaseModel):
    enabled: bool = True


class OrganizeConfig(BaseModel):
    mode: Literal["flat", "by_month"] = "by_month"


class NavidromeConfig(BaseModel):
    url: str = ""
    username: str = "admin"
    password: str = ""
    trigger_scan_after_ingest: bool = True


class Config(BaseModel):
    library_root: str
    staging_dir: str = "/staging"
    playlists_dir: str = "/music/playlists"
    sources: list[SourceConfig] = []
    download: DownloadConfig = DownloadConfig()
    dedup: DedupConfig = DedupConfig()
    essentia: EssentiaConfig = EssentiaConfig()
    llm: LLMConfig = LLMConfig()
    artwork: ArtworkConfig = ArtworkConfig()
    replaygain: ReplayGainConfig = ReplayGainConfig()
    organize: OrganizeConfig = OrganizeConfig()
    navidrome: NavidromeConfig = NavidromeConfig()


def load_config(path: str = "/config.yaml") -> Config:
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    config = Config(**data)

    # Secrets are kept out of config.yaml (which may be committed/shared) — env vars win
    # whenever the yaml value was left blank.
    if not config.navidrome.password:
        config.navidrome.password = os.environ.get("NAVIDROME_PASSWORD", "")
    if not config.llm.anthropic_api_key:
        config.llm.anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY", "")

    # navidrome.url/username are deployment details, not library config — kept out of
    # config.yaml entirely (see README/.env.example) and sourced from env vars instead.
    # An explicit `url: ""` in config.yaml is a deliberate "disable scan trigger" (see
    # NavidromeClient.trigger_scan) rather than just "left blank", so both fields only
    # fall back to their env var when the key is omitted entirely, not when it's
    # present-but-empty — same reasoning applies to username for consistency even though
    # it has no blank-means-something-else case of its own.
    navidrome_data = data.get("navidrome") or {}
    if "url" not in navidrome_data:
        config.navidrome.url = os.environ.get("NAVIDROME_URL", config.navidrome.url)
    if "username" not in navidrome_data:
        config.navidrome.username = os.environ.get("NAVIDROME_USERNAME", config.navidrome.username)

    return config
