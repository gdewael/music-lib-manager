"""Manual fixes requested from the web UI (ManualJob rows), executed by the worker.

Why here and not in the web process: replacing audio needs the full pipeline (yt-dlp,
Essentia/TensorFlow, ffmpeg, rsgain), which only the mlm image has, and Essentia must never
run twice at once on the target box (RAM). Jobs run under the same _worker_lock as the
regular queue — between queued items, so a long import doesn't block a fix for hours.

How a replacement stays invisible to Navidrome and the playlists:
- The new audio is written to the *same library path* (same artist/title tags unless the
  user overrides them). Navidrome's quick scan sees the changed mtime and re-reads the file;
  the track keeps its identity, so stars, play counts and playlist membership survive.
- The file is first moved to a dot-prefixed, non-audio temp name in the same directory
  (Navidrome ignores it), then os.replace()d over the old one — atomic, so a scan can never
  see a half-written file.
- If the codec/extension differs (preferred_codec: keep), the path necessarily changes:
  every .m3u entry, the LibraryTrack row and the embedding row are moved to the new path.
- SourceItem.url (the original playlist URL) is left alone: it's the "already seen" key that
  stops the poller from downloading the wrong version again.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from loguru import logger

from ..config import Config
from ..db import LibraryTrack, ManualJob
from ..embeddings_db import TrackEmbedding, store_embedding
from .analyze import run_essentia, write_essentia_tags
from .artwork import embed_artwork, extract_embedded_artwork
from .download import _url_hash, download_track, transcode_to_preferred
from .fingerprint import find_duplicate, fingerprint_file
from .playlists import rewrite_playlists
from .replaygain import run_replaygain
from .tags import read_text_tags, write_text_tags


def _split_artists(s: str) -> list[str]:
    return [a.strip() for a in s.split(";") if a.strip()]


def replace_track_audio(job: ManualJob, config: Config) -> str:
    """Returns a short note for the job's message. Raises on failure (old file untouched)."""
    track: LibraryTrack = job.library_track
    old_path = Path(track.file_path)
    if not old_path.exists():
        raise RuntimeError(f"Library file no longer exists: {old_path}")
    library_root = Path(config.library_root).resolve()
    if library_root not in old_path.resolve().parents:
        raise RuntimeError(f"Refusing to replace a file outside library_root: {old_path}")

    old_tags = read_text_tags(old_path)
    artists = _split_artists(job.artist) if job.artist else (old_tags["artists"] or ([track.artist] if track.artist else []))
    title = job.title or old_tags["title"] or track.title or old_path.stem
    if not artists:
        artists = ["Unknown"]
    album = old_tags["album"] or "Singles"
    albumartist = artists[0] if job.artist else (old_tags["albumartist"] or artists[0])

    staging_dir = Path(config.staging_dir)
    track_dir = staging_dir / _url_hash(job.url)
    notes: list[str] = []
    try:
        logger.info("Manual replace: {} ← {}", old_path.name, job.url)
        # title/uploader enable download_track's YouTube-search fallback if `url` is a
        # SoundCloud Go+/Spotify link.
        result = download_track(job.url, staging_dir, config.download, title=title, uploader=artists[0])

        fp, duration = fingerprint_file(result.raw_path)
        other = find_duplicate(fp, duration, config.dedup)
        if other is not None and other.id != track.id:
            notes.append(f"note: new audio also matches {Path(other.file_path).name}")

        essentia = run_essentia(result.raw_path, config.essentia)
        result = transcode_to_preferred(result, config.download)
        audio = result.audio_path
        write_essentia_tags(audio, essentia.genre, essentia.mood)
        try:
            write_text_tags(audio, artists, title, albumartist=albumartist, album=album)
        except Exception as e:
            notes.append(f"could not write tags: {e}")

        thumb = result.thumbnail_path or extract_embedded_artwork(old_path, track_dir / "old-cover")
        if thumb is not None:
            embed_artwork(audio, thumb)
        run_replaygain(audio, config.replaygain)

        # --- atomic swap into the library ---
        new_path = old_path.with_suffix(audio.suffix.lower())
        tmp = old_path.parent / f".{old_path.stem}.mlm-replace.tmp"
        shutil.move(str(audio), str(tmp))         # may cross filesystems (staging → library)
        if new_path != old_path and new_path.exists():
            tmp.unlink()
            raise RuntimeError(f"Target path already exists: {new_path}")
        os.replace(tmp, new_path)
        if new_path != old_path:
            old_path.unlink(missing_ok=True)
            n = rewrite_playlists(Path(config.playlists_dir), old_path, new_path)
            TrackEmbedding.delete().where(TrackEmbedding.file_path == str(old_path)).execute()
            notes.append(f"path changed to {new_path.name} ({n} playlist(s) updated)")

        if essentia.embedding is not None:
            store_embedding(str(new_path), essentia.embedding)

        track.fingerprint = json.dumps(fp)
        track.fingerprint_duration = duration
        track.file_path = str(new_path)
        track.artist = ", ".join(artists)
        track.title = title
        track.save()
        logger.info("Manual replace done: {}", new_path.name)
        return "; ".join(notes) or "replaced"
    finally:
        shutil.rmtree(track_dir, ignore_errors=True)


def run_manual_job(job: ManualJob, config: Config) -> bool:
    """Execute one pending job. Returns True if the library changed (→ Navidrome rescan)."""
    from .runner import process_item  # local import: runner imports this module

    job.status = "running"
    job.message = None
    job.save()
    try:
        if job.kind == "replace":
            job.message = replace_track_audio(job, config)
            job.status = "done"
            job.save()
            return True
        if job.kind == "ingest":
            item = job.source_item
            ok = process_item(item, config, url_override=job.url)
            item = type(item).get_by_id(item.id)
            job.status = "done" if item.status in ("done", "duplicate") else "error"
            job.message = item.status if item.status != "error" else (item.error_msg or "error")
            job.save()
            return ok
        raise RuntimeError(f"Unknown job kind {job.kind!r}")
    except Exception as e:
        logger.exception("Manual job {} failed: {}", job.id, e)
        job.status = "error"
        job.message = str(e)[:2000]
        job.save()
        return False


def run_pending_manual_jobs(config: Config) -> int:
    """Run every pending ManualJob, oldest first. Caller must hold the worker lock."""
    changed = 0
    while True:
        job = (ManualJob.select().where(ManualJob.status == "pending")
               .order_by(ManualJob.created_at).first())
        if job is None:
            return changed
        if run_manual_job(job, config):
            changed += 1
