import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from mlm import db, retag as retag_mod
from mlm.config import Config
from mlm.db import LibraryTrack, PendingRetag, SourceItem
from mlm.pipeline.paths import safe_filename
from mlm.pipeline.tags import read_text_tags, write_text_tags

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

SINCE = datetime(2026, 12, 4)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "t.db"))
    monkeypatch.setattr(retag_mod, "_call_llm", lambda info, cfg: (["Clean", "Two"], "Song"))

    def add(artist, title, added=datetime(2026, 12, 5)):
        path = tmp_path / (safe_filename(f"{artist} - {title}") + ".opus")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=0.2", str(path)], check=True)
        write_text_tags(path, [artist], title, artist, "Singles")
        item = SourceItem.create(url=str(path), source_id="x", status="done", updated_at=added)
        SourceItem.update(updated_at=added).where(SourceItem.id == item.id).execute()
        return LibraryTrack.create(fingerprint="[]", fingerprint_duration=1, file_path=str(path),
                                   artist=artist, title=title, source_item=item, added_at=added)

    yield add, tmp_path
    db._db.close()


def run(tmp_path, since=SINCE, apply=True):
    return retag_mod.retag(Config(library_root=str(tmp_path), staging_dir=str(tmp_path), sources=[]),
                           since, apply, tmp_path / "b.jsonl")


def test_preview_writes_nothing(env):
    add, tmp = env
    t = add("Label", "A - B: C")
    assert run(tmp, apply=False)["changed"] == 1
    assert read_text_tags(Path(t.file_path))["artists"] == ["Label"]
    assert not (tmp / "b.jsonl").exists()


def test_apply_keeps_path_and_is_idempotent(env):
    add, tmp = env
    t = add("Label", "A - B: C")
    assert run(tmp)["changed"] == 1
    assert read_text_tags(Path(t.file_path))["artists"] == ["Clean", "Two"]
    again = LibraryTrack.get_by_id(t.id)
    assert (again.artist, again.title, again.file_path) == ("Clean, Two", "Song", t.file_path)
    assert (tmp / "b.jsonl").exists()
    assert run(tmp)["skipped"] == 1


def test_skips_hand_edited_and_older(env):
    add, tmp = env
    t = add("Label", "X")
    write_text_tags(Path(t.file_path), ["Me"], "X", "Me", "Singles")
    add("Old", "Y", added=datetime(2026, 11, 1))
    assert run(tmp) == {"changed": 0, "unchanged": 0, "skipped": 1, "failed": 0}


def test_flag_is_cleared_on_success_only(env, monkeypatch):
    add, tmp = env
    t = add("Label", "X", added=datetime(2026, 1, 1))
    PendingRetag.flag(t, {"title": "raw", "uploader": "up"})
    PendingRetag.flag(t, {"title": "raw", "uploader": "up"})
    assert PendingRetag.select().count() == 1
    with monkeypatch.context() as m:
        m.setattr(retag_mod, "_call_llm", lambda *a: None)
        assert run(tmp, since=None)["failed"] == 1
    assert PendingRetag.select().count() == 1
    assert run(tmp, since=None)["changed"] == 1
    assert PendingRetag.select().count() == 0


def test_deleting_a_flagged_track_clears_the_flag(env):
    add, tmp = env
    t = add("Label", "X")
    PendingRetag.flag(t, {})
    t.delete_instance()
    assert PendingRetag.select().count() == 0
