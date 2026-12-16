from __future__ import annotations

import json
from datetime import datetime

from peewee import (
    CharField,
    DateTimeField,
    DeferredForeignKey,
    FloatField,
    ForeignKeyField,
    Model,
    SqliteDatabase,
    TextField,
)

_db = SqliteDatabase(None)


class _Base(Model):
    class Meta:
        database = _db


class SourceItem(_Base):
    url = CharField(unique=True)
    source_id = CharField()
    title = CharField(default="")     # from source poll; used as YouTube fallback search query
    uploader = CharField(default="")  # from source poll; improves YouTube fallback search accuracy
    # queued | downloading | processing | done | duplicate | error
    status = CharField(default="queued")
    error_msg = TextField(null=True)
    # The LibraryTrack this item resolved to — a newly created track, a genuine dedup match
    # against a different existing track, or (local_folder sources) the reconciled
    # fingerprint-priming placeholder for this same file. Used to build per-source playlists.
    library_track = DeferredForeignKey("LibraryTrack", null=True, backref="source_items")
    created_at = DateTimeField(default=datetime.now)
    updated_at = DateTimeField(default=datetime.now)

    def save(self, *args, **kwargs):
        self.updated_at = datetime.now()
        return super().save(*args, **kwargs)

    class Meta:
        table_name = "source_item"


class LibraryTrack(_Base):
    fingerprint = TextField()
    fingerprint_duration = FloatField()
    file_path = CharField(unique=True)
    artist = CharField(null=True)
    title = CharField(null=True)
    source_item = ForeignKeyField(SourceItem, null=True, backref="tracks")
    added_at = DateTimeField(default=datetime.now)

    class Meta:
        table_name = "library_track"


class ManualJob(_Base):
    """A manual fix requested from the web UI, executed by the mlm worker (the only
    process allowed to run the heavy pipeline — see pipeline/manual.py).

    kind = "replace": swap `library_track`'s audio for the audio at `url`, keeping its
           library path (and therefore its Navidrome identity + playlist entries).
    kind = "ingest":  run the normal pipeline for an errored `source_item`, but fetch
           the audio from `url` instead of the item's own source URL.

    A new table (not a new column), so `create_tables()` adds it to an existing DB file
    without needing a migration.
    """
    kind = CharField()
    url = CharField()
    library_track = ForeignKeyField(LibraryTrack, null=True, backref="manual_jobs", on_delete="CASCADE")
    source_item = ForeignKeyField(SourceItem, null=True, backref="manual_jobs", on_delete="CASCADE")
    artist = CharField(null=True)   # replace only: override tags; None = keep the current ones
    title = CharField(null=True)
    # pending | running | done | error
    status = CharField(default="pending")
    message = TextField(null=True)  # error text, or a note on success (e.g. duplicate warning)
    created_at = DateTimeField(default=datetime.now)
    updated_at = DateTimeField(default=datetime.now)

    def save(self, *args, **kwargs):
        self.updated_at = datetime.now()
        return super().save(*args, **kwargs)

    class Meta:
        table_name = "manual_job"


class PendingRetag(_Base):
    """A track that went into the library with raw tags because the LLM call failed. Cleared
    by `mlm-retag --apply` (mlm/retag.py). A table rather than a column on LibraryTrack, for
    the same no-migration reason as ManualJob."""
    library_track = ForeignKeyField(LibraryTrack, unique=True, backref="pending_retag", on_delete="CASCADE")
    info = TextField()  # JSON: the title/uploader/description the LLM should have seen
    created_at = DateTimeField(default=datetime.now)

    class Meta:
        table_name = "pending_retag"

    @classmethod
    def flag(cls, track: LibraryTrack, info: dict) -> None:
        cls.replace(library_track=track, info=json.dumps({
            "title": info.get("title") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "description": (info.get("description") or "")[:500],
        }, ensure_ascii=False)).execute()


def init_db(path: str) -> None:
    # timeout: the web UI (a second process) writes this DB too — wait for its locks
    # instead of failing with "database is locked".
    _db.init(path, timeout=30, pragmas={"journal_mode": "wal", "foreign_keys": 1})
    _db.connect(reuse_if_open=True)
    _db.create_tables([SourceItem, LibraryTrack, ManualJob, PendingRetag])
