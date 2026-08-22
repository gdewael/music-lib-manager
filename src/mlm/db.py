from __future__ import annotations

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


def init_db(path: str) -> None:
    _db.init(path, pragmas={"journal_mode": "wal", "foreign_keys": 1})
    _db.connect()
    _db.create_tables([SourceItem, LibraryTrack])
