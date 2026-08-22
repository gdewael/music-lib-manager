from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from mutagen import File as MutagenFile

from .config import Config, load_config
from .db import init_db
from .embeddings_db import init_embeddings_db, store_embedding
from .logging_setup import configure_logging
from .pipeline.analyze import run_essentia, write_essentia_tags
from .pipeline.fingerprint import index_if_new
from .pipeline.paths import AUDIO_EXTS
from .pipeline.replaygain import run_replaygain
from .pipeline.tagger import clean_and_tag
from .pipeline.tags import get_tag, get_tag_value


@dataclass
class ImportOptions:
    essentia: bool = False
    force_essentia: bool = False
    replaygain: bool = False
    force_rg: bool = False
    fix_tags: bool = False
    transcode: bool = False
    dry_run: bool = False
    workers: int = 1


def _has_genre_and_mood(path: Path) -> bool:
    audio = MutagenFile(path)
    if audio is None:
        return False
    genre = get_tag_value(audio, "GENRE", "TCON", "\xa9gen")
    mood = get_tag_value(audio, "MOOD", "----:com.apple.iTunes:MOOD")
    return bool(genre) and bool(mood)


def _has_replaygain(path: Path) -> bool:
    return bool(get_tag(path, "REPLAYGAIN_TRACK_GAIN", "TXXX:REPLAYGAIN_TRACK_GAIN"))


def _transcode_in_place(path: Path) -> Path:
    """Convert to Opus, keeping the original alongside as `<name>.orig<ext>`."""
    backup = path.with_suffix(f".orig{path.suffix}")
    dest = path.with_suffix(".opus")
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(path), "-vn", "-c:a", "libopus", "-map_metadata", "0", str(dest)],
        check=True, capture_output=True,
    )
    path.rename(backup)
    logger.info("Transcoded {} -> {} (original kept as {})", path.name, dest.name, backup.name)
    return dest


def _process_one(f: Path, config: Config, opts: ImportOptions) -> None:
    if opts.dry_run:
        needs_essentia = opts.force_essentia or (opts.essentia and not _has_genre_and_mood(f))
        needs_rg = opts.force_rg or (opts.replaygain and not _has_replaygain(f))
        logger.info(
            "[dry-run] {} — essentia={} replaygain={} fix_tags={} transcode={}",
            f, needs_essentia, needs_rg, opts.fix_tags, opts.transcode and f.suffix.lower() != ".opus",
        )
        return

    logger.info("Processing: {}", f)

    # 1. fingerprint + index (skip if already indexed)
    try:
        index_if_new(f)
    except Exception as e:
        logger.warning("Could not fingerprint {}: {}", f, e)

    # 2. Essentia (run_essentia handles non-M4A/MP3/FLAC formats internally now)
    if opts.essentia or opts.force_essentia:
        if opts.force_essentia or not _has_genre_and_mood(f):
            try:
                result = run_essentia(f, config.essentia)
                write_essentia_tags(f, result.genre, result.mood)
                if result.embedding is not None:
                    store_embedding(str(f), result.embedding)
            except Exception as e:
                # One bad file must not abort the whole import run.
                logger.exception("Essentia step failed for {}: {}", f, e)

    # 3. ReplayGain
    if opts.replaygain or opts.force_rg:
        if opts.force_rg or not _has_replaygain(f):
            run_replaygain(f, config.replaygain)

    # 4. LLM tag fix (opt-in — risky on an already well-tagged library)
    if opts.fix_tags:
        audio = MutagenFile(f)
        info = {
            "title": get_tag_value(audio, "TITLE", "\xa9nam") if audio else "",
            "uploader": get_tag_value(audio, "ARTIST", "\xa9ART") if audio else "",
        }
        clean_and_tag(f, info, config.llm)

    # 5. Transcode to Opus in place
    if opts.transcode and f.suffix.lower() != ".opus":
        try:
            _transcode_in_place(f)
        except Exception as e:
            logger.exception("Transcode failed for {}: {}", f, e)


def import_library(root: Path, config: Config, opts: ImportOptions) -> None:
    audio_files = sorted(f for f in root.rglob("*") if f.suffix.lower() in AUDIO_EXTS)
    logger.info("Found {} audio file(s) under {}", len(audio_files), root)

    if opts.workers > 1 and (opts.essentia or opts.force_essentia):
        logger.warning(
            "--workers {} requested but Essentia is enabled (~2-3GB RAM per instance) — "
            "forcing workers=1", opts.workers,
        )
        opts.workers = 1

    if opts.workers <= 1:
        for f in audio_files:
            _process_one(f, config, opts)
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=opts.workers) as executor:
            list(executor.map(lambda f: _process_one(f, config, opts), audio_files))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import an existing music library into the mlm ecosystem (fingerprint, "
        "tag, ReplayGain) without re-downloading anything."
    )
    parser.add_argument("root", type=Path, help="path to the existing library")
    parser.add_argument("--config", default=os.getenv("CONFIG_PATH", "config.yaml"))
    parser.add_argument("--essentia", action="store_true", help="run Essentia on files missing GENRE/MOOD")
    parser.add_argument("--force-essentia", action="store_true", help="run Essentia on all files")
    parser.add_argument("--replaygain", action="store_true", help="run rsgain on files missing REPLAYGAIN_TRACK_GAIN")
    parser.add_argument("--force-rg", action="store_true", help="run rsgain on all files")
    parser.add_argument("--fix-tags", action="store_true", help="run LLM cleanup on ARTIST/TITLE (careful)")
    parser.add_argument("--transcode", action="store_true", help="convert to Opus in place (keeps .orig backup)")
    parser.add_argument("--dry-run", action="store_true", help="log what would happen, write nothing")
    parser.add_argument("--workers", type=int, default=1, help="parallel files (forced to 1 if --essentia)")
    args = parser.parse_args()

    if not args.root.is_dir():
        print(f"Not a directory: {args.root}", file=sys.stderr)
        sys.exit(1)

    configure_logging()
    config = load_config(args.config)
    db_path = os.getenv("DB_PATH", "/data/mlm.db")
    init_db(db_path)
    init_embeddings_db(os.getenv("EMBEDDINGS_DB_PATH", "/music/embeddings.db"))

    opts = ImportOptions(
        essentia=args.essentia,
        force_essentia=args.force_essentia,
        replaygain=args.replaygain,
        force_rg=args.force_rg,
        fix_tags=args.fix_tags,
        transcode=args.transcode,
        dry_run=args.dry_run,
        workers=args.workers,
    )
    import_library(args.root, config, opts)


if __name__ == "__main__":
    main()
