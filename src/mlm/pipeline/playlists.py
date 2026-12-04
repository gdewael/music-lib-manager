from __future__ import annotations

import fcntl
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

    # flock: the web UI rewrites playlists too (rewrite_playlists) from another process.
    with open(playlist_path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        content = f.read()
        existing = {
            line.strip() for line in content.splitlines()
            if line.strip() and not line.startswith("#")
        }
        if rel in existing:
            return
        if not content:
            f.write("#EXTM3U\n")
        elif not content.endswith("\n"):
            f.write("\n")
        f.write(rel + "\n")


def rewrite_playlists(playlists_dir: Path, old_path: Path, new_path: Path | None) -> int:
    """Point every .m3u entry for `old_path` at `new_path` instead (None = drop the entry).
    Rewrites in place under flock (same inode — never a temp-file swap), so it can't race
    append_to_playlist() in the worker. Returns the number of playlists changed."""
    if not playlists_dir.is_dir():
        return 0
    old_rel = os.path.relpath(old_path, playlists_dir)
    new_rel = os.path.relpath(new_path, playlists_dir) if new_path is not None else None
    changed = 0
    for pl in sorted(playlists_dir.glob("*.m3u*")):
        with open(pl, "r+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            lines = f.read().splitlines()
            out: list[str] = []
            hit = False
            for line in lines:
                if line.strip() == old_rel:
                    hit = True
                    if new_rel is not None and new_rel not in out:
                        out.append(new_rel)
                else:
                    out.append(line)
            if hit:
                f.seek(0)
                f.write("\n".join(out) + "\n")
                f.truncate()
                changed += 1
    return changed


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
