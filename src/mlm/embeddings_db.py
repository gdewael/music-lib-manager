from __future__ import annotations

from datetime import datetime

import numpy as np
from peewee import BlobField, CharField, DateTimeField, IntegerField, Model, SqliteDatabase

_edb = SqliteDatabase(None)

_MODEL_NAME = "discogs-effnet-bs64-1"


class TrackEmbedding(Model):
    file_path = CharField(unique=True)  # matches LibraryTrack.file_path
    model = CharField(default=_MODEL_NAME)
    dim = IntegerField()
    embedding = BlobField()  # float32.tobytes() — no search/index yet, capture only
    created_at = DateTimeField(default=datetime.now)

    class Meta:
        database = _edb
        table_name = "track_embedding"


def init_embeddings_db(path: str) -> None:
    _edb.init(path, pragmas={"journal_mode": "wal"})
    _edb.connect(reuse_if_open=True)
    _edb.create_tables([TrackEmbedding])


def store_embedding(file_path: str, vector: np.ndarray) -> None:
    """Upsert the embedding for `file_path` — a file can be re-analyzed later
    (e.g. `mlm-import --force-essentia`), which should replace, not duplicate, its row."""
    vector = np.asarray(vector, dtype=np.float32)
    TrackEmbedding.insert(
        file_path=file_path,
        model=_MODEL_NAME,
        dim=vector.size,
        embedding=vector.tobytes(),
    ).on_conflict(
        conflict_target=[TrackEmbedding.file_path],
        update={
            TrackEmbedding.model: _MODEL_NAME,
            TrackEmbedding.dim: vector.size,
            TrackEmbedding.embedding: vector.tobytes(),
            TrackEmbedding.created_at: datetime.now(),
        },
    ).execute()


def get_embedding(file_path: str) -> np.ndarray | None:
    row = TrackEmbedding.get_or_none(TrackEmbedding.file_path == file_path)
    if row is None:
        return None
    return np.frombuffer(row.embedding, dtype=np.float32)
