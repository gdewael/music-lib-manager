from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from loguru import logger

from ..config import Config
from ..control import stopping
from ..db import LibraryTrack, PendingRetag, SourceItem
from ..embeddings_db import store_embedding
from .analyze import run_essentia, write_essentia_tags
from .artwork import embed_artwork
from .download import DownloadResult, copy_local_track, download_track, transcode_to_preferred
from .fingerprint import fingerprint_file, find_duplicate
from .manual import run_pending_manual_jobs
from .organize import move_to_library
from .playlists import update_source_playlist
from .replaygain import run_replaygain
from .tagger import clean_and_tag


def _fetch_raw(
    item: SourceItem, staging_dir: Path, config: Config, url_override: str | None = None,
) -> DownloadResult | None:
    """Get the item's audio into staging: copy for local_folder sources (original never
    touched), download-with-retry for everything else. Returns None on failure — caller
    is responsible for marking the item as errored.

    `url_override` (manual "ingest" jobs from the web UI): download from this URL instead
    of item.url — item.url stays the source's own URL, so the poller still sees it as seen."""
    if url_override is None and item.source_id.split(":", 1)[0] == "local_folder":
        try:
            return copy_local_track(Path(item.url), staging_dir)
        except Exception as e:
            logger.error("Could not copy local file {}: {}", item.url, e)
            item.status = "error"
            item.error_msg = str(e)
            item.save()
            return None

    for attempt in range(1, 4):
        try:
            return download_track(
                url_override or item.url, staging_dir, config.download, title=item.title, uploader=item.uploader
            )
        except Exception as e:
            if attempt < 3:
                logger.warning("Download attempt {}/3 failed for {}: {}. Retrying in 15s...", attempt, item.url, e)
                time.sleep(15)
            else:
                logger.error("Download failed after 3 attempts for {}: {}", item.url, e)
                item.status = "error"
                item.error_msg = str(e)
                item.save()
                return None
    return None


def process_item(item: SourceItem, config: Config, url_override: str | None = None) -> bool:
    """Run the full pipeline for one queued item. Returns True on success."""
    staging_dir = Path(config.staging_dir)
    library_root = Path(config.library_root)

    item.status = "downloading"
    item.save()

    result = _fetch_raw(item, staging_dir, config, url_override)
    if result is None:
        return False

    item.status = "processing"
    item.save()

    try:
        # --- Dedup (on raw file before transcoding) ---
        fp, duration = fingerprint_file(result.raw_path)
        matched = find_duplicate(fp, duration, config.dedup)

        # local_folder items prime a placeholder LibraryTrack (file_path = original path,
        # source_item = None) at discovery time, in LocalFolderSource.poll() — so this
        # item's own fingerprint will match that placeholder almost exactly. That's not a
        # real duplicate, it's this file settling into its final, processed row. Compare
        # resolved paths rather than raw strings so this can't misfire on incidental
        # formatting differences (trailing slash, symlink, etc.) between the two.
        is_self_placeholder = (
            matched is not None
            and matched.source_item is None
            and Path(matched.file_path).resolve() == Path(item.url).resolve()
        )

        if matched is not None and is_self_placeholder:
            logger.debug("Self-placeholder resolved: {}", item.url)
        elif matched is not None:
            logger.info("Duplicate of {}: {}", matched.file_path, item.url)
            _cleanup(result.raw_path.parent)
            item.library_track = matched
            item.status = "duplicate"
            item.save()
            update_source_playlist(item, config)
            return False

        track = matched if is_self_placeholder else None

        # --- Essentia: tag raw file, get genre/mood/embedding back ---
        essentia_result = run_essentia(result.raw_path, config.essentia)

        # --- Transcode → preferred codec ---
        result = transcode_to_preferred(result, config.download)

        # --- Write Essentia tags explicitly (ffmpeg doesn't map ©gen reliably) ---
        write_essentia_tags(result.audio_path, essentia_result.genre, essentia_result.mood)

        # --- LLM tagger: clean artist/title, write text tags ---
        artist, title, llm_ok = clean_and_tag(result.audio_path, result.info, config.llm)

        # --- Cover art ---
        if result.thumbnail_path:
            embed_artwork(result.audio_path, result.thumbnail_path)

        # --- Organize: move into the library ---
        final_path = move_to_library(
            result.audio_path,
            library_root,
            config.organize.mode,
            artist,
            title,
        )

        # --- ReplayGain on final library file ---
        run_replaygain(final_path, config.replaygain)

        # --- Embedding, for future nearest-neighbor search ---
        if essentia_result.embedding is not None:
            store_embedding(str(final_path), essentia_result.embedding)

        # --- DB: settle the LibraryTrack row (reconcile the placeholder in place, or create) ---
        if track is not None:
            track.fingerprint = json.dumps(fp)
            track.fingerprint_duration = duration
            track.file_path = str(final_path)
            track.artist = artist
            track.title = title
            track.source_item = item
            track.save()
        else:
            track = LibraryTrack.create(
                fingerprint=json.dumps(fp),
                fingerprint_duration=duration,
                file_path=str(final_path),
                artist=artist,
                title=title,
                source_item=item,
            )

        if not llm_ok:
            PendingRetag.flag(track, result.info)
            logger.error(
                "{} kept its raw tags — flagged, {} track(s) now waiting for `mlm-retag --apply`",
                final_path.name, PendingRetag.select().count(),
            )

        _cleanup(result.raw_path.parent)

        item.library_track = track
        item.status = "done"
        item.save()
        update_source_playlist(item, config)
        logger.info("Done: {} — {} → {}", artist, title, final_path.name)
        return True

    except Exception as e:
        logger.exception("Processing failed for {}: {}", item.url, e)
        item.status = "error"
        item.error_msg = str(e)
        item.save()
        try:
            _cleanup(result.raw_path.parent)
        except Exception:
            pass
        return False


def process_pending(config: Config) -> int:
    """Process all queued items in order, re-querying after each batch so items queued by a
    concurrently-running poll (which lost the race for _worker_lock) aren't stranded until
    that source's next scheduled poll. Returns count successfully processed (manual jobs
    from the web UI that changed the library included). Caller holds the worker lock.

    Manual jobs are run before each item, so a fix requested from the UI waits for at most
    one track, not for a whole (possibly hours-long) import batch."""
    successes = run_pending_manual_jobs(config)
    while not stopping.is_set():
        queued = list(
            SourceItem.select()
            .where(SourceItem.status == "queued")
            .order_by(SourceItem.created_at)
        )
        if not queued:
            return successes

        logger.info("Processing {} queued item(s)", len(queued))
        for item in queued:
            if stopping.is_set():
                break
            successes += run_pending_manual_jobs(config)
            item = SourceItem.get_or_none(SourceItem.id == item.id)
            if item is None or item.status != "queued":   # e.g. handled by an ingest job
                continue
            if process_item(item, config):
                successes += 1
    return successes


def _cleanup(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except Exception as e:
        logger.warning("Could not remove staging dir {}: {}", directory, e)
