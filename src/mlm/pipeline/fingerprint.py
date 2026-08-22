from __future__ import annotations

import json
import subprocess
from pathlib import Path

from loguru import logger

from ..config import DedupConfig
from ..db import LibraryTrack


def fingerprint_file(path: Path) -> tuple[list[int], float]:
    """Run fpcalc and return (raw_int_fingerprint, duration_seconds)."""
    result = subprocess.run(
        ["fpcalc", "-json", "-raw", "-length", "120", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(result.stdout)
    return data["fingerprint"], data["duration"]


def _similarity(fp1: list[int], fp2: list[int]) -> float:
    n = min(len(fp1), len(fp2))
    if n == 0:
        return 0.0
    matching_bits = sum(32 - bin(fp1[i] ^ fp2[i]).count("1") for i in range(n))
    return matching_bits / (n * 32)


def index_if_new(path: Path) -> LibraryTrack:
    """Fingerprint `path` and insert a LibraryTrack row for it if one doesn't already
    exist (matched by file_path) — a no-op if it's already indexed. Raises whatever
    fingerprint_file() raises; callers are expected to catch and log per-file."""
    existing = LibraryTrack.get_or_none(LibraryTrack.file_path == str(path))
    if existing is not None:
        return existing
    fp, dur = fingerprint_file(path)
    return LibraryTrack.create(
        fingerprint=json.dumps(fp), fingerprint_duration=dur, file_path=str(path)
    )


def find_duplicate(fingerprint: list[int], duration: float, config: DedupConfig) -> LibraryTrack | None:
    """Return the matching LibraryTrack if `fingerprint` is a near-duplicate of one
    already stored (within fingerprint_match_threshold), else None."""
    tol = config.duration_tolerance_seconds
    candidates = LibraryTrack.select().where(
        LibraryTrack.fingerprint_duration.between(duration - tol, duration + tol)
    )
    for track in candidates:
        stored = json.loads(track.fingerprint)
        sim = _similarity(fingerprint, stored)
        if sim >= config.fingerprint_match_threshold:
            logger.info(
                "Duplicate of {} (similarity={:.3f})", track.file_path, sim
            )
            return track
    return None
