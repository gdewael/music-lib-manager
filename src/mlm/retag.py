"""`mlm-retag`: run the LLM tagger again on tracks that kept their raw tags because it failed.

    docker compose exec mlm mlm-retag                              # preview flagged tracks
    docker compose exec mlm mlm-retag --since 2026-12-04           # ... plus all added since then
    docker compose exec mlm mlm-retag --since 2026-12-04 --apply   # write the tags

Only tags (and the DB's artist/title) change. The filename is kept on purpose: it's the track's
identity for Navidrome and the playlists. Old tags are saved to a retag-backup-*.jsonl file next
to the DB.

Tracks whose tags no longer match their filename were edited by hand (the pipeline names files
after the tags, the web UI's tag editor doesn't rename) or already re-tagged, and are skipped.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from loguru import logger
from peewee import JOIN

from .config import Config, load_config
from .db import LibraryTrack, PendingRetag, SourceItem, init_db
from .logging_setup import configure_logging
from .navidrome import NavidromeClient
from .pipeline.paths import safe_filename
from .pipeline.tagger import _call_llm
from .pipeline.tags import read_text_tags, write_text_tags


def _candidates(since: datetime | None) -> list[LibraryTrack]:
    flagged = PendingRetag.select(PendingRetag.library_track)
    where = LibraryTrack.id.in_(flagged)
    if since is not None:
        # Every real library track has a source_item; primed local_folder placeholders don't.
        # updated_at: a placeholder's added_at is when it was discovered, not processed.
        where |= LibraryTrack.source_item.is_null(False) & (
            (LibraryTrack.added_at >= since)
            | ((SourceItem.status == "done") & (SourceItem.updated_at >= since))
        )
    return list(
        LibraryTrack.select()
        .join(SourceItem, JOIN.LEFT_OUTER, on=(LibraryTrack.source_item == SourceItem.id))
        .where(where)
        .order_by(LibraryTrack.added_at)
    )


def _has_pipeline_tags(path: Path, tags: dict) -> bool:
    """False if the tags were changed after the pipeline named the file after them."""
    expected = safe_filename(f"{', '.join(tags['artists'])} - {tags['title']}")
    return path.stem == expected or re.fullmatch(re.escape(expected) + r" \(\d+\)", path.stem) is not None


def retag(config: Config, since: datetime | None, apply: bool, backup: Path) -> dict[str, int]:
    counts = {"changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}

    for track in _candidates(since):
        path = Path(track.file_path)
        flag = PendingRetag.get_or_none(PendingRetag.library_track == track)
        try:
            if not path.exists():
                print(f"SKIP  (file missing)    {path.name}")
                counts["skipped"] += 1
                continue

            tags = read_text_tags(path)
            if not _has_pipeline_tags(path, tags):
                print(f"SKIP  (edited by hand)  {path.name}")
                counts["skipped"] += 1
                if apply and flag:
                    flag.delete_instance()
                continue

            # Without a flag there's no stored input, but the raw tags *are* the input.
            info = json.loads(flag.info) if flag else {
                "title": tags["title"], "uploader": ", ".join(tags["artists"]),
            }
            result = _call_llm(info, config.llm)
            if result is None:
                print(f"FAIL  (see log)         {path.name}")
                counts["failed"] += 1
                continue
            artists, title = result

            if (artists, title) == (tags["artists"], tags["title"]):
                print(f"OK    (no change)       {path.name}")
                counts["unchanged"] += 1
            else:
                print(f"FIX   {'; '.join(tags['artists'])} | {tags['title']}\n"
                      f"   -> {'; '.join(artists)} | {title}")
                if apply:
                    with backup.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"file_path": str(path), **tags}, ensure_ascii=False) + "\n")
                    write_text_tags(path, artists, title, albumartist=artists[0],
                                    album=tags["album"] or "Singles")
                    track.artist = ", ".join(artists)
                    track.title = title
                    # Only these columns: the worker may be updating the row meanwhile.
                    track.save(only=[LibraryTrack.artist, LibraryTrack.title])
                counts["changed"] += 1
            if apply and flag:
                flag.delete_instance()
        except Exception as e:
            # One bad file must not abort the rest.
            logger.exception("Re-tag failed for {}: {}", path, e)
            counts["failed"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(prog="mlm-retag", description="Re-run the LLM tagger on tracks that kept raw tags.")
    parser.add_argument("--since", type=datetime.fromisoformat, metavar="YYYY-MM-DD",
                        help="also include every track added since this date, flagged or not")
    parser.add_argument("--apply", action="store_true", help="write the tags (default: preview only)")
    args = parser.parse_args()

    configure_logging()
    config = load_config(os.getenv("CONFIG_PATH", "/config.yaml"))
    db_path = os.getenv("DB_PATH", "/data/mlm.db")
    init_db(db_path)
    backup = Path(db_path).parent / f"retag-backup-{datetime.now():%Y%m%d-%H%M%S}.jsonl"

    counts = retag(config, args.since, args.apply, backup)
    print("\n" + ", ".join(f"{n} {k}" for k, n in counts.items()))
    if not args.apply:
        print("Preview only, nothing was written. Add --apply to write the tags.")
    elif counts["changed"]:
        print(f"Old tags saved to {backup}")
        NavidromeClient(config.navidrome).trigger_scan()
    sys.exit(1 if counts["failed"] else 0)


if __name__ == "__main__":
    main()
