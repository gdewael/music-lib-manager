"""Coordination between the mlm worker and the web UI (two processes / containers sharing
the /data volume and the SQLite DBs).

- heartbeat file: the worker writes it every few seconds so the UI can show it's alive/busy.
- restart request: the UI drops a file; the worker finishes its current track (bounded
  wait), then exits so Docker's restart policy brings it back up with the fresh config.yaml.
  No Docker socket access needed by anything.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

from loguru import logger

# Set when the worker is shutting down: process_pending() stops picking up new items.
stopping = threading.Event()


def control_dir() -> Path:
    d = Path(os.environ.get("CONTROL_DIR") or Path(os.environ.get("DB_PATH", "/data/mlm.db")).parent / "control")
    d.mkdir(parents=True, exist_ok=True)
    return d


def heartbeat_path() -> Path:
    return control_dir() / "heartbeat.json"


def restart_request_path() -> Path:
    return control_dir() / "restart.request"


def write_heartbeat(started_at: float, busy: bool, state: str = "running") -> None:
    p = heartbeat_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "ts": time.time(), "started_at": started_at, "busy": busy,
        "pid": os.getpid(), "state": state,
    }))
    os.replace(tmp, p)


def read_heartbeat() -> dict | None:
    try:
        return json.loads(heartbeat_path().read_text())
    except (OSError, ValueError):
        return None


def request_restart() -> None:
    restart_request_path().write_text(str(time.time()))


def consume_restart_request() -> bool:
    p = restart_request_path()
    if p.exists():
        p.unlink(missing_ok=True)
        return True
    return False


_STAGING_DIR_RE = re.compile(r"^[0-9a-f]{16}$")  # download._url_hash() naming


def recover_interrupted(staging_dir: Path) -> None:
    """Called once at startup. A restart (from the UI, `docker restart`, a crash) can kill
    the worker mid-track; such items would otherwise sit in downloading/processing forever,
    since only `queued` items are ever picked up. Requeue them, and clear their half-written
    staging dirs so a retry can't pick up a stale partial file."""
    from .db import ManualJob, SourceItem

    n = (SourceItem.update(status="queued")
         .where(SourceItem.status.in_(["downloading", "processing"])).execute())
    m = ManualJob.update(status="pending").where(ManualJob.status == "running").execute()
    if n or m:
        logger.warning("Requeued {} interrupted item(s) and {} manual job(s)", n, m)

    if staging_dir.is_dir():
        for d in staging_dir.iterdir():
            if d.is_dir() and _STAGING_DIR_RE.match(d.name):
                shutil.rmtree(d, ignore_errors=True)
