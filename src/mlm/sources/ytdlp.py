from __future__ import annotations

import yt_dlp
from loguru import logger

from .base import BaseSource, SourceTrack, seen_urls


class YtDlpSource(BaseSource):
    """Handles YouTube playlists, SoundCloud likes, and SoundCloud playlists."""

    def poll(self) -> list[SourceTrack]:
        already_seen = seen_urls()

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "ignoreerrors": True,
        }

        entries: list[dict] = []
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(self.config.url, download=False)
            if info is None:
                logger.warning(f"No info returned for {self.config.url}")
                return []
            raw_entries = info.get("entries") or [info]
            for e in raw_entries:
                if e is not None:
                    entries.append(e)

        new: list[SourceTrack] = []
        for entry in entries:
            url = entry.get("webpage_url") or entry.get("url") or ""
            if not url:
                continue
            # YouTube flat-playlist sometimes returns bare video IDs
            if url.startswith("http") is False and len(url) == 11:
                url = f"https://www.youtube.com/watch?v={url}"
            if url in already_seen:
                continue
            new.append(
                SourceTrack(
                    url=url,
                    source_id=self.source_id,
                    title=entry.get("title") or "",
                    uploader=entry.get("uploader", "") or entry.get("channel", ""),
                )
            )

        return new
