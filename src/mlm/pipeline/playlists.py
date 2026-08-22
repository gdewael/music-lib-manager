from __future__ import annotations

import os
from pathlib import Path

from loguru import logger

from ..config import Config, SourceConfig
from ..db import SourceItem
from .paths import safe_filename


def playlist_path_for(source: SourceConfig, playlists_dir: Path) -> Path:
    """One .m3u per configured source — Navidrome auto-imports/syncs any .m3u/.m3u8 file
    it finds inside its Music Folder as a real Playlist on every scan."""
    return playlists_dir / f"{safe_filename(source.name)}.m3u"


def append_to_playlist(playlist_path: Path, track_path: Path, playlists_dir: Path) -> None:
    """Add `track_path` to `playlist_path` if it isn't already listed. Paths are written
    relative to the playlists directory (portable, works regardless of how the library is
    mounted on the Navidrome side, as long as both subfolders share the same parent)."""
    playlists_dir.mkdir(parents=True, exist_ok=True)
    rel = os.path.relpath(track_path, playlists_dir)

    already_existed = playlist_path.exists()
    existing: set[str] = set()
    if already_existed:
        existing = {
            line.strip() for line in playlist_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }
    if rel in existing:
        return

    with open(playlist_path, "a", encoding="utf-8") as f:
        if not already_existed:
            f.write("#EXTM3U\n")
        f.write(rel + "\n")


def update_source_playlist(item: SourceItem, config: Config) -> None:
    """Record `item`'s resolved track (new, deduped, or reconciled — see runner.py) on its
    source's playlist, so a source's playlist reflects everything that ever came from it
    even when the actual file already existed under a different source."""
    if item.library_track is None:
        return

    source_cfg = next(
        (s for s in config.sources if s.source_id == item.source_id), None
    )
    if source_cfg is None:
        logger.debug("No configured source matches {}, skipping playlist update", item.source_id)
        return

    playlists_dir = Path(config.playlists_dir)
    playlist_path = playlist_path_for(source_cfg, playlists_dir)
    append_to_playlist(playlist_path, Path(item.library_track.file_path), playlists_dir)
