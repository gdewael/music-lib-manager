"""Keeps the music map fresh, lazily.

- No map yet → compute right away (the only time the UI shows "Computing…").
- Otherwise the existing map is always served. A background thread checks every few minutes,
  and recomputes only if the library changed (new/replaced/deleted embeddings, or a tag edit)
  AND the current map is older than MAP_REFRESH_HOURS (default 72 h = every 3 days at most).
- The *Recompute* button forces a run at any time.
Runs in a niced subprocess, one at a time; the old map stays visible until the new one is ready."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

CHECK_EVERY_S = 300
from .projection import LAYOUT_VERSION, UMAP_PARAMS  # noqa: E402  (numpy-only import; umap stays lazy)

REFRESH_S = float(os.environ.get("MAP_REFRESH_HOURS", "72")) * 3600


class MapManager:
    def __init__(self, out_dir: Path, embeddings_db: str, main_db: str, library_root: Callable[[], str]):
        self.out_dir = out_dir
        self.embeddings_db = embeddings_db
        self.main_db = main_db
        self.library_root = library_root
        self._lock = threading.Lock()
        self._running = False
        self._dirty = False
        self._last_error: str | None = None
        self._started: float | None = None
        self._wake = threading.Event()

    # -- public -----------------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="map-refresh").start()

    def mark_dirty(self) -> None:
        self._dirty = True

    def trigger(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._started = time.time()
        threading.Thread(target=self._run, daemon=True, name="map-compute").start()

    def status(self) -> dict:
        meta = self._meta()
        return {
            "running": self._running,
            "running_since": self._started if self._running else None,
            "exists": meta is not None,
            "generated_at": meta.get("generated_at") if meta else None,
            "n": meta.get("n") if meta else 0,
            "compute_seconds": meta.get("seconds") if meta else None,
            "stale": self._stale(meta),
            "next_refresh_at": (meta["generated_at"] + REFRESH_S) if meta and meta.get("generated_at") else None,
            "error": self._last_error,
        }

    # -- internals ----------------------------------------------------------------------
    def _meta(self) -> dict | None:
        try:
            return json.loads((self.out_dir / "map.meta.json").read_text())
        except (OSError, ValueError):
            return None

    def _current_sig(self) -> str | None:
        from .projection import signature_of
        try:
            return signature_of(self.embeddings_db, self.library_root())
        except Exception:
            return None

    def _stale(self, meta: dict | None) -> bool:
        if meta is None:
            return True
        sig = self._current_sig()
        return self._dirty or (sig is not None and sig != meta.get("signature"))

    def _loop(self) -> None:
        time.sleep(5)
        while True:
            meta = self._meta()
            if not os.path.exists(self.embeddings_db):
                pass  # nothing analysed yet
            elif meta is None or not (self.out_dir / "map.json.gz").exists():
                self.trigger()
            elif meta.get("layout_version") != LAYOUT_VERSION or meta.get("umap") != UMAP_PARAMS:
                self.trigger()   # map algorithm/settings changed: redo now, old map stays up
            elif self._stale(meta) and time.time() - meta.get("generated_at", 0) >= REFRESH_S:
                self.trigger()
            self._wake.wait(CHECK_EVERY_S)

    def _run(self) -> None:
        self._dirty = False
        try:
            cmd = [sys.executable, "-m", "mlm.web.projection",
                   "--embeddings-db", self.embeddings_db, "--db", self.main_db,
                   "--out", str(self.out_dir), "--library-root", self.library_root()]
            if hasattr(os, "nice"):
                cmd = ["nice", "-n", "15", *cmd]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
            if proc.returncode != 0:
                tail = [l for l in proc.stderr.splitlines() if l.strip()][-5:]
                raise RuntimeError("\n".join(tail) or f"exit {proc.returncode}")
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            (self.out_dir / "map.meta.json").write_text(json.dumps(res))
            self._last_error = None
        except Exception as e:
            self._last_error = str(e)[:1000]
        finally:
            with self._lock:
                self._running = False
