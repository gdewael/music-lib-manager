"""mlm web UI: Navidrome link, config editor + worker restart, library manager (replace a
wrongly-downloaded track from a URL, edit tags, delete), and the music map.

Deliberately light (runs alongside the worker on a small home server): FastAPI + peewee +
mutagen only in the server process; the map is computed by a niced subprocess (see
projection.py). Anything that needs the heavy pipeline (yt-dlp, Essentia, ffmpeg) is queued
as a ManualJob for the mlm worker instead of run here.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import os
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from .. import control
from ..config import Config, load_config
from ..db import LibraryTrack, ManualJob, SourceItem, init_db
from ..embeddings_db import TrackEmbedding, init_embeddings_db
from ..navidrome import NavidromeClient
from ..pipeline.playlists import rewrite_playlists
from ..pipeline.tags import read_text_tags, write_text_tags
from .mapjob import MapManager

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config.yaml")
DB_PATH = os.environ.get("DB_PATH", "/data/mlm.db")
EMBEDDINGS_DB_PATH = os.environ.get("EMBEDDINGS_DB_PATH", "/music/embeddings.db")
WEB_DATA_DIR = Path(os.environ.get("WEB_DATA_DIR", "/data/web"))
STATIC_DIR = Path(__file__).parent / "static"


# --------------------------------------------------------------------------- auth
_basic = HTTPBasic(auto_error=False)
_WEB_USER = os.environ.get("WEB_USERNAME", "admin")
_WEB_PASS = os.environ.get("WEB_PASSWORD", "")


def _auth(creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if not _WEB_PASS:
        return
    ok = creds is not None and secrets.compare_digest(creds.username, _WEB_USER) \
        and secrets.compare_digest(creds.password, _WEB_PASS)
    if not ok:
        raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": 'Basic realm="mlm"'})


# ------------------------------------------------------------------------- helpers
_cfg_cache: tuple[float, Config] | None = None


def cfg() -> Config:
    """The config as currently on disk (re-read when the file changes). If someone broke
    the file by hand, keep using the last good version rather than failing every request."""
    global _cfg_cache
    mtime = os.stat(CONFIG_PATH).st_mtime
    if _cfg_cache is None or _cfg_cache[0] != mtime:
        try:
            _cfg_cache = (mtime, load_config(CONFIG_PATH))
        except Exception:
            if _cfg_cache is None:
                raise
    return _cfg_cache[1]


def library_root() -> Path:
    return Path(cfg().library_root)


def _in_library(p: Path) -> bool:
    try:
        return library_root().resolve() in p.resolve().parents
    except OSError:
        return False


def _trigger_scan() -> None:
    try:
        NavidromeClient(cfg().navidrome).trigger_scan()
    except Exception:
        pass


mapper = MapManager(WEB_DATA_DIR, EMBEDDINGS_DB_PATH, DB_PATH, lambda: str(library_root()))


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    init_db(DB_PATH)
    init_embeddings_db(EMBEDDINGS_DB_PATH)
    WEB_DATA_DIR.mkdir(parents=True, exist_ok=True)
    mapper.start()
    yield


app = FastAPI(title="mlm", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)


# ---------------------------------------------------------------------- info/status
@app.get("/api/info", dependencies=[Depends(_auth)])
def info() -> dict:
    return {
        "navidrome_url": os.environ.get("NAVIDROME_PUBLIC_URL", ""),
        "navidrome_port": os.environ.get("NAVIDROME_PORT", "4533"),
    }


@app.get("/api/status", dependencies=[Depends(_auth)])
def status() -> dict:
    hb = control.read_heartbeat()
    now = time.time()
    worker = {"state": "unknown", "busy": False, "since": None}
    if hb:
        alive = now - hb.get("ts", 0) < 30
        worker = {
            "state": hb.get("state", "running") if alive else "offline",
            "busy": bool(hb.get("busy")) and alive,
            "since": hb.get("started_at"),
            "last_seen": hb.get("ts"),
        }
    if control.restart_request_path().exists():
        worker["state"] = "restart requested"
    counts = {s: SourceItem.select().where(SourceItem.status == s).count()
              for s in ("queued", "downloading", "processing", "error")}
    current = (SourceItem.select().where(SourceItem.status.in_(["downloading", "processing"]))
               .order_by(SourceItem.updated_at.desc()).first())
    return {
        "worker": worker,
        "queue": counts,
        "current": {"url": current.url, "status": current.status, "title": current.title} if current else None,
        "jobs_pending": ManualJob.select().where(ManualJob.status.in_(["pending", "running"])).count(),
        "tracks": LibraryTrack.select().where(LibraryTrack.file_path.startswith(str(library_root()) + "/")).count(),
        "map": mapper.status(),
    }


# --------------------------------------------------------------------------- config
class ConfigBody(BaseModel):
    text: str
    restart: bool = False


def _validate_config_text(text: str) -> list[str]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [f"YAML syntax error: {e}"]
    if not isinstance(data, dict):
        return ["The config must be a YAML mapping (key: value pairs)."]
    try:
        c = Config(**data)
    except ValidationError as e:
        return [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]
    names = [s.name for s in c.sources]
    dupes = {n for n in names if names.count(n) > 1}
    return [f"Duplicate source name: {n!r} (each source gets its own playlist file)" for n in dupes]


@app.get("/api/config", dependencies=[Depends(_auth)])
def get_config() -> dict:
    p = Path(CONFIG_PATH)
    return {"path": CONFIG_PATH, "text": p.read_text(encoding="utf-8"), "mtime": p.stat().st_mtime}


@app.post("/api/config/validate", dependencies=[Depends(_auth)])
def validate_config(body: ConfigBody) -> dict:
    errs = _validate_config_text(body.text)
    return {"ok": not errs, "errors": errs}


@app.put("/api/config", dependencies=[Depends(_auth)])
def put_config(body: ConfigBody) -> dict:
    errs = _validate_config_text(body.text)
    if errs:
        return JSONResponse({"ok": False, "errors": errs}, status_code=422)
    p = Path(CONFIG_PATH)
    backups = WEB_DATA_DIR / "config-backups"
    backups.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, backups / f"config.{dt.datetime.now():%Y%m%d-%H%M%S}.yaml")
    for old in sorted(backups.glob("config.*.yaml"))[:-20]:
        old.unlink()
    # Rewrite IN PLACE (same inode). config.yaml is a single-file bind mount in both
    # containers; replacing the file (write temp + rename) would leave the worker's mount
    # pointing at the old inode forever.
    text = body.text if body.text.endswith("\n") else body.text + "\n"
    with open(p, "r+", encoding="utf-8") as f:
        f.write(text)
        f.truncate()
    if body.restart:
        control.request_restart()
    return {"ok": True, "restart_requested": body.restart}


@app.post("/api/worker/restart", dependencies=[Depends(_auth)])
def restart_worker() -> dict:
    control.request_restart()
    return {"ok": True}


# --------------------------------------------------------------------------- library
_tagcache: tuple[float, dict] | None = None


def _genre_of(path: str) -> str:
    """Genre from the map's tag cache (avoids opening every file to render a list page)."""
    global _tagcache
    p = WEB_DATA_DIR / "tagcache.json"
    try:
        m = p.stat().st_mtime
        if _tagcache is None or _tagcache[0] != m:
            import json
            _tagcache = (m, json.loads(p.read_text()))
        e = _tagcache[1].get(path)
        return e[4] if e else ""
    except (OSError, ValueError):
        return ""


def _source_name(source_id: str) -> str:
    for s in cfg().sources:
        if s.source_id == source_id:
            return s.name
    return source_id.split(":", 1)[0]


def _job_dict(j: ManualJob) -> dict:
    return {
        "id": j.id, "kind": j.kind, "url": j.url, "status": j.status, "message": j.message,
        "track_id": j.library_track_id, "source_item_id": j.source_item_id,
        "created_at": j.created_at.isoformat(timespec="seconds"),
        "updated_at": j.updated_at.isoformat(timespec="seconds"),
    }


def _track_dict(t: LibraryTrack, jobs: dict[int, ManualJob] | None = None) -> dict:
    p = Path(t.file_path)
    si = t.source_item
    job = (jobs or {}).get(t.id)
    return {
        "id": t.id,
        "artist": t.artist or "",
        "title": t.title or p.stem,
        "file": p.name,
        "rel": str(p.relative_to(library_root())) if _in_library(p) else str(p),
        "added_at": t.added_at.isoformat(timespec="seconds") if t.added_at else None,
        "source": _source_name(si.source_id) if si else None,
        "source_url": si.url if si and si.url.startswith("http") else None,
        "genre": _genre_of(t.file_path),
        "job": _job_dict(job) if job else None,
    }


@app.get("/api/tracks", dependencies=[Depends(_auth)])
def list_tracks(q: str = "", page: int = 1, per_page: int = 50, sort: str = "added") -> dict:
    root = str(library_root()) + "/"
    query = LibraryTrack.select().where(LibraryTrack.file_path.startswith(root))
    for word in q.split():
        like = f"%{word}%"
        query = query.where(
            LibraryTrack.artist ** like | LibraryTrack.title ** like | LibraryTrack.file_path ** like
        )
    order = {
        "added": [LibraryTrack.added_at.desc(), LibraryTrack.id.desc()],
        "artist": [LibraryTrack.artist, LibraryTrack.title],
        "title": [LibraryTrack.title, LibraryTrack.artist],
    }.get(sort, [LibraryTrack.added_at.desc()])
    total = query.count()
    per_page = max(1, min(per_page, 200))
    rows = list(query.order_by(*order).paginate(max(page, 1), per_page))
    jobs: dict[int, ManualJob] = {}
    if rows:
        for j in (ManualJob.select().where(ManualJob.library_track.in_([r.id for r in rows]))
                  .order_by(ManualJob.created_at)):
            jobs[j.library_track_id] = j  # latest wins
    return {"total": total, "page": page, "per_page": per_page, "items": [_track_dict(r, jobs) for r in rows]}


def _get_track(track_id: int) -> LibraryTrack:
    t = LibraryTrack.get_or_none(LibraryTrack.id == track_id)
    if t is None or not _in_library(Path(t.file_path)):
        raise HTTPException(404, "Track not found in the library")
    return t


def _busy(t: LibraryTrack) -> bool:
    return ManualJob.select().where(
        (ManualJob.library_track == t) & ManualJob.status.in_(["pending", "running"])
    ).exists()


@app.get("/api/tracks/{track_id}", dependencies=[Depends(_auth)])
def get_track(track_id: int) -> dict:
    t = _get_track(track_id)
    d = _track_dict(t)
    try:
        tags = read_text_tags(Path(t.file_path))
    except Exception:
        tags = {}
    d["tags"] = tags
    d["history"] = [_job_dict(j) for j in ManualJob.select().where(ManualJob.library_track == t)
                    .order_by(ManualJob.created_at.desc()).limit(10)]
    return d


_MIME = {".opus": "audio/ogg", ".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
         ".flac": "audio/flac", ".wav": "audio/wav"}


@app.get("/api/tracks/{track_id}/audio", dependencies=[Depends(_auth)])
def track_audio(track_id: int) -> FileResponse:
    p = Path(_get_track(track_id).file_path)
    if not p.exists():
        raise HTTPException(404, "File missing on disk")
    return FileResponse(p, media_type=_MIME.get(p.suffix.lower(), "application/octet-stream"))


@app.get("/api/tracks/{track_id}/cover", dependencies=[Depends(_auth)])
def track_cover(track_id: int) -> Response:
    from mutagen import File as MutagenFile

    p = Path(_get_track(track_id).file_path)
    data = None
    try:
        audio = MutagenFile(p)
        if audio is not None and audio.tags is not None:
            if hasattr(audio.tags, "getall") and audio.tags.getall("APIC"):
                data = audio.tags.getall("APIC")[0].data
            elif getattr(audio, "pictures", None):
                data = audio.pictures[0].data
            elif "covr" in audio.tags:
                data = bytes(audio.tags["covr"][0])
            else:
                block = audio.get("METADATA_BLOCK_PICTURE")
                if block:
                    from mutagen.flac import Picture
                    data = Picture(base64.b64decode(block[0])).data
    except (ValueError, KeyError, binascii.Error, OSError):
        data = None
    if not data:
        raise HTTPException(404, "No cover art")
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    return Response(data, media_type=mime, headers={"Cache-Control": "max-age=300"})


class TagBody(BaseModel):
    artists: list[str]
    title: str


@app.patch("/api/tracks/{track_id}", dependencies=[Depends(_auth)])
def edit_tags(track_id: int, body: TagBody) -> dict:
    t = _get_track(track_id)
    if _busy(t):
        raise HTTPException(409, "A replacement is queued for this track; wait for it to finish")
    artists = [a.strip() for a in body.artists if a.strip()]
    title = body.title.strip()
    if not artists or not title:
        raise HTTPException(422, "Artist and title are required")
    p = Path(t.file_path)
    old = read_text_tags(p)
    write_text_tags(p, artists, title, albumartist=artists[0], album=old["album"] or "Singles")
    t.artist = ", ".join(artists)
    t.title = title
    t.save()
    mapper.mark_dirty()
    _trigger_scan()
    return _track_dict(t)


class ReplaceBody(BaseModel):
    url: str
    artists: list[str] | None = None
    title: str | None = None


def _check_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "Enter a full http(s) URL (YouTube, SoundCloud, Bandcamp, …)")
    return url


@app.post("/api/tracks/{track_id}/replace", dependencies=[Depends(_auth)])
def replace_track(track_id: int, body: ReplaceBody) -> dict:
    t = _get_track(track_id)
    if _busy(t):
        raise HTTPException(409, "A replacement is already queued for this track")
    artists = [a.strip() for a in (body.artists or []) if a.strip()]
    job = ManualJob.create(
        kind="replace", url=_check_url(body.url), library_track=t,
        artist="; ".join(artists) or None, title=(body.title or "").strip() or None,
    )
    return _job_dict(job)


@app.delete("/api/tracks/{track_id}", dependencies=[Depends(_auth)])
def delete_track(track_id: int) -> dict:
    """Remove the file, its playlist entries, embedding and DB row. The SourceItem(s) that
    produced it stay marked done/duplicate, so the poller won't download it again."""
    t = _get_track(track_id)
    if _busy(t):
        raise HTTPException(409, "A replacement is queued for this track")
    p = Path(t.file_path)
    n = rewrite_playlists(Path(cfg().playlists_dir), p, None)
    TrackEmbedding.delete().where(TrackEmbedding.file_path == str(p)).execute()
    SourceItem.update(library_track=None).where(SourceItem.library_track == t).execute()
    ManualJob.delete().where(ManualJob.library_track == t).execute()
    t.delete_instance()
    p.unlink(missing_ok=True)
    mapper.mark_dirty()
    _trigger_scan()
    return {"ok": True, "playlists_updated": n}


# --------------------------------------------------------------- failed / manual jobs
@app.get("/api/failed", dependencies=[Depends(_auth)])
def failed_items() -> list[dict]:
    rows = (SourceItem.select().where(SourceItem.status == "error")
            .order_by(SourceItem.updated_at.desc()).limit(500))
    pending = {j.source_item_id: j for j in ManualJob.select().where(
        ManualJob.source_item.in_([r.id for r in rows]) & ManualJob.status.in_(["pending", "running"]))}
    return [{
        "id": r.id, "url": r.url, "title": r.title, "uploader": r.uploader,
        "source": _source_name(r.source_id), "error": (r.error_msg or "")[:500],
        "updated_at": r.updated_at.isoformat(timespec="seconds"),
        "job": _job_dict(pending[r.id]) if r.id in pending else None,
    } for r in rows]


@app.post("/api/failed/{item_id}/retry", dependencies=[Depends(_auth)])
def retry_failed(item_id: int) -> dict:
    n = SourceItem.update(status="queued", error_msg=None).where(
        (SourceItem.id == item_id) & (SourceItem.status == "error")).execute()
    if not n:
        raise HTTPException(404, "No failed item with that id")
    return {"ok": True}


class UrlBody(BaseModel):
    url: str


@app.post("/api/failed/{item_id}/ingest", dependencies=[Depends(_auth)])
def ingest_failed(item_id: int, body: UrlBody) -> dict:
    item = SourceItem.get_or_none((SourceItem.id == item_id) & (SourceItem.status == "error"))
    if item is None:
        raise HTTPException(404, "No failed item with that id")
    if ManualJob.select().where((ManualJob.source_item == item) & ManualJob.status.in_(["pending", "running"])).exists():
        raise HTTPException(409, "Already queued")
    return _job_dict(ManualJob.create(kind="ingest", url=_check_url(body.url), source_item=item))


@app.get("/api/jobs", dependencies=[Depends(_auth)])
def list_jobs() -> list[dict]:
    out = []
    for j in ManualJob.select().order_by(ManualJob.created_at.desc()).limit(30):
        d = _job_dict(j)
        if j.library_track_id:
            t = LibraryTrack.get_or_none(LibraryTrack.id == j.library_track_id)
            d["label"] = f"{t.artist} — {t.title}" if t else "(deleted track)"
        elif j.source_item_id:
            si = SourceItem.get_or_none(SourceItem.id == j.source_item_id)
            d["label"] = (si.title or si.url) if si else "(deleted item)"
        out.append(d)
    return out


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(_auth)])
def cancel_job(job_id: int) -> dict:
    n = ManualJob.delete().where((ManualJob.id == job_id) & (ManualJob.status.in_(["pending", "error", "done"]))).execute()
    if not n:
        raise HTTPException(409, "Job is running (or gone) and can't be removed")
    return {"ok": True}


# -------------------------------------------------------------------------------- map
@app.get("/api/map", dependencies=[Depends(_auth)])
def get_map(request: Request) -> Response:
    p = WEB_DATA_DIR / "map.json.gz"
    if not p.exists():
        raise HTTPException(404, "Map not computed yet")
    etag = f'"{int(p.stat().st_mtime)}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)
    return Response(p.read_bytes(), media_type="application/json",
                    headers={"Content-Encoding": "gzip", "ETag": etag, "Cache-Control": "no-cache"})


@app.post("/api/map/recompute", dependencies=[Depends(_auth)])
def recompute_map() -> dict:
    mapper.trigger()
    return mapper.status()


# ----------------------------------------------------------------------------- static
@app.get("/", dependencies=[Depends(_auth)])
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def main() -> None:
    import uvicorn

    uvicorn.run(
        app, host=os.environ.get("WEB_HOST", "0.0.0.0"), port=int(os.environ.get("WEB_PORT", "8090")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(), access_log=False,
    )


if __name__ == "__main__":
    main()
