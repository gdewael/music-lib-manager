from __future__ import annotations

import os
import signal
import threading
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from loguru import logger

from .config import Config, load_config
from .db import SourceItem, init_db
from .embeddings_db import init_embeddings_db
from .logging_setup import configure_logging
from .navidrome import NavidromeClient
from .pipeline.runner import process_pending
from .sources.base import BaseSource
from .sources.local_folder import LocalFolderSource
from .sources.spotify import SpotifySource
from .sources.ytdlp import YtDlpSource

_SOURCE_CLASSES: dict[str, type[BaseSource]] = {
    "youtube_playlist": YtDlpSource,
    "soundcloud_likes": YtDlpSource,
    "soundcloud_playlist": YtDlpSource,
    "spotify_playlist": SpotifySource,
    "local_folder": LocalFolderSource,
}

_worker_lock = threading.Lock()


def _poll_and_process(source: BaseSource, config: Config, navidrome: NavidromeClient) -> None:
    logger.info("Polling: {}", source.config.url)
    try:
        tracks = source.poll()
    except Exception as e:
        logger.exception("Poll failed for {}: {}", source.config.url, e)
        return

    for track in tracks:
        SourceItem.get_or_create(
            url=track.url,
            defaults={
                "source_id": track.source_id,
                "status": "queued",
                "title": track.title,
                "uploader": track.uploader,
            },
        )

    if tracks:
        logger.info("Queued {} new track(s) from {}", len(tracks), source.config.url)

    if not _worker_lock.acquire(blocking=False):
        logger.debug("Worker already running, skipping")
        return
    try:
        n = process_pending(config)
        if n:
            navidrome.trigger_scan()
    finally:
        _worker_lock.release()


def setup(config_path: str, db_path: str) -> Config:
    """Load config, create working directories, and open the DB. Safe to call once per process."""
    configure_logging()
    config = load_config(config_path)

    Path(config.staging_dir).mkdir(parents=True, exist_ok=True)
    Path(config.library_root).mkdir(parents=True, exist_ok=True)
    Path(config.playlists_dir).mkdir(parents=True, exist_ok=True)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    init_db(db_path)
    logger.info("Database ready at {}", db_path)

    embeddings_db_path = os.environ.get("EMBEDDINGS_DB_PATH", "/music/embeddings.db")
    Path(embeddings_db_path).parent.mkdir(parents=True, exist_ok=True)
    init_embeddings_db(embeddings_db_path)
    logger.info("Embeddings database ready at {}", embeddings_db_path)

    if any(s.type == "spotify_playlist" for s in config.sources):
        from .sources.spotify import ensure_client

        ensure_client()

    return config


def serve(config: Config) -> None:
    """Run the poll/download/tag scheduler until interrupted. Blocks until SIGTERM/SIGINT."""
    navidrome = NavidromeClient(config.navidrome)

    scheduler = BackgroundScheduler(timezone="UTC")
    sources: list[BaseSource] = []

    for src_cfg in config.sources:
        cls = _SOURCE_CLASSES.get(src_cfg.type)
        if cls is None:
            logger.warning("Unknown source type: {}", src_cfg.type)
            continue
        source = cls(src_cfg)
        sources.append(source)
        scheduler.add_job(
            _poll_and_process,
            trigger="interval",
            minutes=src_cfg.poll_interval_minutes,
            args=[source, config, navidrome],
            id=f"poll:{source.source_id}",
            next_run_time=datetime.now(),  # run immediately on start
            max_instances=1,
            coalesce=True,
        )

    scheduler.start()
    logger.info("Started with {} source(s). Ctrl-C to stop.", len(sources))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()

    scheduler.shutdown(wait=False)
    logger.info("Shutdown complete")


def main() -> None:
    config_path = os.getenv("CONFIG_PATH", "/config.yaml")
    db_path = os.getenv("DB_PATH", "/data/mlm.db")
    config = setup(config_path, db_path)
    serve(config)


if __name__ == "__main__":
    main()
