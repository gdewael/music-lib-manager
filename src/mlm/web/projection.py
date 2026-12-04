"""Compute the "music map": a 2-D UMAP of every track's Discogs-EffNet embedding (the genre
classifier's penultimate layer, captured by the pipeline into embeddings.db), plus soft
per-genre density layers and nearest neighbours, written to a single gzipped JSON the
browser renders.

Run as a short-lived subprocess (`python -m mlm.web.projection`) by the web app, never in
the web server process itself: numba/UMAP/pynndescent cost a few hundred MB while running,
and all of it is returned to the OS when the subprocess exits. Idle web server ≈ 50 MB.

Cheap re-runs:
- tag cache (path → mtime/size/artist/title/genre/mood): only new or modified files are
  opened with mutagen (a cold read of a 5-6k track library is ~2 min on spinning disks).
- stable layout: the previous run's coordinates seed UMAP's init (new tracks start at the
  mean position of their nearest already-placed neighbours), so the map doesn't reshuffle
  every time a track is added. Genre colours are kept per genre name for the same reason.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import sqlite3
import time
from collections import Counter
from pathlib import Path

import numpy as np

TOP_GENRES = 40
GRID = 160
NEIGHBOURS = 8
# Bump when the layout algorithm changes: the previous run's coordinates and colours are
# then discarded instead of seeding the new layout.
LAYOUT_VERSION = 4

# UMAP settings. Defaults chosen on the real library (Dec 2026): the genre model's embedding
# separates some genres (Drum n Bass, Hard Techno/Schranz) sharply, and UMAP's defaults
# (n_neighbors 15, min_dist 0.1) put those on islands half the map away. Many neighbours +
# weak repulsion keep them as islands but much closer (DnB gap ~50% → ~22% of map width).
#   n_neighbors  higher = more global structure, clusters hang together
#   min_dist     higher = looser packing *within* clusters (does not shrink gaps between them)
#   repulsion    lower  = less push between clusters (UMAP default 1.0)
#   neg_rate     lower  = fewer repulsive samples per step (UMAP default 5)
UMAP_PARAMS = {
    "n_neighbors": int(os.environ.get("MAP_UMAP_N_NEIGHBORS", "200")),
    "min_dist": float(os.environ.get("MAP_UMAP_MIN_DIST", "0.5")),
    "repulsion_strength": float(os.environ.get("MAP_UMAP_REPULSION", "0.1")),
    "negative_sample_rate": int(os.environ.get("MAP_UMAP_NEG_RATE", "2")),
}

# 40 colours for the genre blobs: 20 hues × (bright, deep). Far past what colour alone can
# separate, so identity is also carried by direct labels on the map and by legend
# hover/click isolation. Assigned so that genres whose blobs are neighbours get clearly
# different colours (see _assign_colors), and kept per genre name across re-runs.
PALETTE = [
    "#e63737", "#9c2f1c", "#e66c37", "#9c551c", "#e6a037", "#9c7c1c", "#e6d537", "#969c1c",
    "#c3e637", "#6f9c1c", "#8fe637", "#499c1c", "#5ae637", "#229c1c", "#37e649", "#1c9c3c",
    "#37e67d", "#1c9c62", "#37e6b2", "#1c9c89", "#37e6e6", "#1c899c", "#37b2e6", "#1c629c",
    "#377de6", "#1c3c9c", "#3749e6", "#221c9c", "#5a37e6", "#491c9c", "#8f37e6", "#6f1c9c",
    "#c337e6", "#961c9c", "#e637d5", "#9c1c7c", "#e637a0", "#9c1c55", "#e6376c", "#9c1c2f",
]


def _rewrite(path: str) -> str:
    """MLM_PATH_REWRITE="/music/=/mnt/music/" — dev only: read a DB whose paths are
    container paths from the host."""
    rw = os.environ.get("MLM_PATH_REWRITE")
    if rw and "=" in rw:
        a, b = rw.split("=", 1)
        if path.startswith(a):
            return b + path[len(a):]
    return path


def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def _atomic_write(p: Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def read_tags(paths: list[str], cache_path: Path) -> dict[str, list]:
    from ..pipeline.tags import read_text_tags

    cache: dict[str, list] = _load_json(cache_path, {})
    out: dict[str, list] = {}
    dirty = False
    for p in paths:
        real = _rewrite(p)
        try:
            st = os.stat(real)
        except OSError:
            continue
        hit = cache.get(p)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            out[p] = hit
            continue
        try:
            t = read_text_tags(Path(real))
        except Exception:
            t = {"artists": [], "title": "", "genre": "", "mood": ""}
        entry = [st.st_mtime, st.st_size, ", ".join(t["artists"]), t["title"], t["genre"], t["mood"]]
        out[p] = cache[p] = entry
        dirty = True
    if dirty or len(cache) != len(out):
        _atomic_write(cache_path, json.dumps(out).encode())  # also prunes deleted files
    return out


def _gaussian_blur(a: np.ndarray, sigma: float) -> np.ndarray:
    r = int(3 * sigma)
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    a = np.apply_along_axis(lambda m: np.convolve(m, k, mode="same"), 0, a)
    return np.apply_along_axis(lambda m: np.convolve(m, k, mode="same"), 1, a)


def _nearest(X: np.ndarray, Q: np.ndarray, k: int, exclude_self: bool) -> np.ndarray:
    """Top-k cosine neighbours of each row of Q among rows of X (both L2-normalised)."""
    out = np.empty((len(Q), k), dtype=np.int32)
    for s in range(0, len(Q), 512):
        sims = Q[s:s + 512] @ X.T
        if exclude_self:
            sims[np.arange(sims.shape[0]), np.arange(s, s + sims.shape[0])] = -np.inf
        idx = np.argpartition(-sims, k, axis=1)[:, :k]
        order = np.take_along_axis(-sims, idx, axis=1).argsort(axis=1)
        out[s:s + 512] = np.take_along_axis(idx, order, axis=1)
    return out


def _oklab(hexcol: str) -> np.ndarray:
    rgb = np.array([int(hexcol[i:i + 2], 16) / 255 for i in (1, 3, 5)])
    lin = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
    lms = np.array([[0.4122214708, 0.5363325363, 0.0514459929],
                    [0.2119034982, 0.6806995451, 0.1073969566],
                    [0.0883024619, 0.2817188376, 0.6299787005]]) @ lin
    return np.array([[0.2104542553, 0.7936177850, -0.0040720468],
                     [1.9779984951, -2.4285922050, 0.4505937099],
                     [0.0259040371, 0.7827717662, -0.8086757660]]) @ np.cbrt(lms)


def _assign_colors(names: list[str], peaks: np.ndarray, old: dict[str, str]) -> dict[str, str]:
    """Keep each genre's previous colour; give new genres the free palette colour that is
    most different (OKLab) from the colours of the genres whose blobs are nearest to it."""
    colors = {g: old[g] for g in names if old.get(g) in PALETTE}
    lab = {c: _oklab(c) for c in PALETTE}
    for i, g in enumerate(names):
        if g in colors:
            continue
        free = [c for c in PALETTE if c not in colors.values()]
        near = np.argsort(np.linalg.norm(peaks - peaks[i], axis=1))[1:6]
        near_cols = [colors[names[j]] for j in near if names[j] in colors]
        if not near_cols:
            colors[g] = free[0]
            continue
        colors[g] = max(free, key=lambda c: min(np.linalg.norm(lab[c] - lab[n]) for n in near_cols))
    return colors


def _layout(X: np.ndarray, paths: list[str], state: dict) -> np.ndarray:
    n = len(X)
    if n < 4:
        return np.zeros((n, 2)) + np.arange(n)[:, None]
    if n < 20:  # UMAP needs a reasonable neighbourhood; PCA is fine for a toy library
        Xc = X - X.mean(0)
        _, _, vt = np.linalg.svd(Xc, full_matrices=False)
        return Xc @ vt[:2].T

    import umap

    init: np.ndarray | str = "spectral"
    prev = dict(zip(state.get("paths", []), zip(state.get("x", []), state.get("y", []))))
    known = np.array([p in prev for p in paths])
    if known.sum() >= max(20, 0.5 * n):
        init = np.zeros((n, 2), dtype=np.float32)
        init[known] = [prev[p] for p, k in zip(paths, known) if k]
        if (~known).any():
            nn = _nearest(X[known], X[~known], min(5, int(known.sum())), exclude_self=False)
            init[~known] = init[known][nn].mean(axis=1)
        init += np.random.default_rng(0).normal(0, 1e-3, init.shape).astype(np.float32)

    reducer = umap.UMAP(
        **{**UMAP_PARAMS, "n_neighbors": min(UMAP_PARAMS["n_neighbors"], n - 1)}, metric="cosine",
        init=init, random_state=42, low_memory=True, n_jobs=1,
    )
    return reducer.fit_transform(X)


def compute(embeddings_db: str, main_db: str | None, out_dir: Path, library_root: str | None) -> dict:
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(f"file:{embeddings_db}?mode=ro", uri=True, timeout=30)
    rows = con.execute("SELECT file_path, embedding FROM track_embedding ORDER BY file_path").fetchall()
    con.close()
    rows = [(p, e) for p, e in rows if os.path.exists(_rewrite(p))]
    if library_root:
        rows = [(p, e) for p, e in rows if p.startswith(library_root.rstrip("/") + "/")]
    paths = [p for p, _ in rows]

    ids: dict[str, int] = {}
    if main_db and os.path.exists(main_db):
        con = sqlite3.connect(f"file:{main_db}?mode=ro", uri=True, timeout=30)
        ids = {p: i for i, p in con.execute("SELECT id, file_path FROM library_track")}
        con.close()

    tags = read_tags(paths, out_dir / "tagcache.json")
    paths = [p for p in paths if p in tags]
    emb = {p: e for p, e in rows}
    X = np.stack([np.frombuffer(emb[p], dtype=np.float32) for p in paths]) if paths else np.zeros((0, 1280), np.float32)
    del rows, emb
    X = X / np.maximum(np.linalg.norm(X, axis=1, keepdims=True), 1e-9)
    n = len(paths)

    state = _load_json(out_dir / "layout_state.json", {})
    if state.get("version") != LAYOUT_VERSION or state.get("umap") != UMAP_PARAMS:
        state = {"colors": state.get("colors", {})} if state.get("version") == LAYOUT_VERSION else {}
    Y = _layout(X, paths, state) if n else np.zeros((0, 2))
    nn = _nearest(X, X, min(NEIGHBOURS, n - 1), exclude_self=True) if n > 1 else np.zeros((n, 0), np.int32)
    del X

    # --- genres: a track's top (first-listed) Essentia genre colours it ---
    full_genres = [tags[p][4] for p in paths]
    top = [g.split(";")[0].strip() for g in full_genres]
    counts = Counter(g for g in top if g)
    legend_names = [g for g, _ in counts.most_common(TOP_GENRES)]
    gidx = {g: i for i, g in enumerate(legend_names)}
    g_of = np.array([gidx.get(g, -1) for g in top], dtype=np.int32)

    # --- density layers ---
    if n:
        lo, hi = Y.min(0), Y.max(0)
    else:
        lo, hi = np.zeros(2), np.ones(2)
    span = np.maximum(hi - lo, 1e-6).max()
    centre = (lo + hi) / 2
    pad = 0.08 * span
    x0, y0 = centre - span / 2 - pad
    x1, y1 = centre + span / 2 + pad
    layers, peaks = [], []
    for i, g in enumerate(legend_names):
        pts = Y[g_of == i]
        h, _, _ = np.histogram2d(pts[:, 1], pts[:, 0], bins=GRID, range=[[y0, y1], [x0, x1]])
        d = _gaussian_blur(h, sigma=GRID * 0.022)
        peak = np.unravel_index(np.argmax(d), d.shape)
        d = d / max(d.max(), 1e-9)
        layers.append(base64.b64encode(np.round(d * 255).astype(np.uint8).tobytes()).decode())
        peaks.append([float(x0 + (peak[1] + 0.5) / GRID * (x1 - x0)), float(y0 + (peak[0] + 0.5) / GRID * (y1 - y0))])
    colors = _assign_colors(legend_names, np.array(peaks).reshape(-1, 2), state.get("colors", {}))
    legend = [{"name": g, "color": colors[g], "count": int(counts[g]), "peak": peaks[i]}
              for i, g in enumerate(legend_names)]

    signature = signature_of(embeddings_db, library_root)
    out = {
        "version": 1,
        "generated_at": time.time(),
        "compute_seconds": None,
        "signature": signature,
        "n": n,
        "legend": legend,
        "other_count": int((g_of == -1).sum()),
        "grid": {"size": GRID, "extent": [float(x0), float(y0), float(x1), float(y1)], "layers": layers},
        "tracks": {
            "id": [ids.get(p) for p in paths],
            "x": [round(float(v), 4) for v in Y[:, 0]],
            "y": [round(float(v), 4) for v in Y[:, 1]],
            "artist": [tags[p][2] or Path(p).stem for p in paths],
            "title": [tags[p][3] for p in paths],
            "file": [Path(p).name for p in paths],
            "g": g_of.tolist(),
            "genres": full_genres,
            "mood": [tags[p][5] for p in paths],
            "nn": nn.tolist(),
        },
    }
    out["compute_seconds"] = round(time.time() - t0, 1)
    _atomic_write(out_dir / "map.json.gz", gzip.compress(json.dumps(out, separators=(",", ":")).encode(), 6))
    _atomic_write(out_dir / "layout_state.json", json.dumps({
        "version": LAYOUT_VERSION, "umap": UMAP_PARAMS, "paths": paths, "x": Y[:, 0].tolist(), "y": Y[:, 1].tolist(), "colors": colors,
    }).encode())
    return {"n": n, "seconds": out["compute_seconds"], "signature": signature, "generated_at": out["generated_at"],
            "layout_version": LAYOUT_VERSION, "umap": UMAP_PARAMS}


def signature_of(embeddings_db: str, library_root: str | None = None) -> str:
    """Changes whenever an embedding is added, replaced or removed — the map is stale then."""
    con = sqlite3.connect(f"file:{embeddings_db}?mode=ro", uri=True, timeout=30)
    try:
        cnt, latest = con.execute("SELECT COUNT(*), MAX(created_at) FROM track_embedding").fetchone()
    finally:
        con.close()
    return f"{cnt}|{latest}|{library_root or ''}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--embeddings-db", default=os.environ.get("EMBEDDINGS_DB_PATH", "/music/embeddings.db"))
    ap.add_argument("--db", default=os.environ.get("DB_PATH", "/data/mlm.db"))
    ap.add_argument("--out", default=os.environ.get("WEB_DATA_DIR", "/data/web"))
    ap.add_argument("--library-root", default=None)
    a = ap.parse_args()
    res = compute(a.embeddings_db, a.db, Path(a.out), a.library_root)
    print(json.dumps(res))


if __name__ == "__main__":
    main()
