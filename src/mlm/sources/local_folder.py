from __future__ import annotations

from pathlib import Path

from loguru import logger

from ..pipeline.fingerprint import index_if_new
from ..pipeline.paths import AUDIO_EXTS
from .base import BaseSource, SourceTrack, seen_urls


class LocalFolderSource(BaseSource):
    """
    Watches a local directory (e.g. a pre-existing music collection) the same way a
    playlist URL is watched: each audio file becomes a queued SourceItem, run through the
    exact same download/dedup/tag/organize pipeline as everything else — the original file
    is never modified, a processed copy lands in the library.

    Also primes the dedup DB: fingerprinting a local file is cheap and doesn't require
    downloading anything first (unlike URL sources), so each newly discovered file gets a
    placeholder LibraryTrack row (file_path = the original path, source_item = None) right
    here in poll() — this lets a URL-sourced download later dedup-check correctly against
    an existing-library file even before that file's own turn in the processing queue comes
    up. process_item() reconciles this placeholder into the real, settled row once the file
    is actually copied and tagged (see runner.py) — it is never left pointing at the
    original path once that happens.
    """

    def poll(self) -> list[SourceTrack]:
        already_seen = seen_urls()

        root = Path(self.config.url)
        if not root.is_dir():
            logger.warning("local_folder path does not exist: {}", root)
            return []

        new: list[SourceTrack] = []
        for f in sorted(p for p in root.rglob("*") if p.suffix.lower() in AUDIO_EXTS):
            url = str(f)
            if url in already_seen:
                continue

            try:
                index_if_new(f)
            except Exception as e:
                logger.warning("Could not fingerprint {}: {}", f, e)
                continue

            new.append(SourceTrack(url=url, source_id=self.source_id, title="", uploader=""))

        return new
