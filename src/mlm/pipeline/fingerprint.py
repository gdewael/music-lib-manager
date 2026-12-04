from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from ..config import DedupConfig
from ..db import LibraryTrack


def _run_fpcalc(path: Path) -> tuple[list[int], float]:
    result = subprocess.run(
        ["fpcalc", "-json", "-raw", "-length", "120", str(path)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # subprocess.CalledProcessError's default str() drops stderr, which is where
        # fpcalc/ffmpeg actually explains the decode failure — surface it explicitly so
        # callers logging the exception get something actionable.
        raise RuntimeError(
            f"fpcalc exit {result.returncode}: {result.stderr.strip() or '(no stderr output)'}"
        )
    data = json.loads(result.stdout)
    return data["fingerprint"], data["duration"]


def fingerprint_file(path: Path) -> tuple[list[int], float]:
    """Run fpcalc and return (raw_int_fingerprint, duration_seconds).

    Some MP3s trip ffmpeg's generic container auto-probe (which fpcalc's libavformat
    decoding is built on) into misdetecting them as an MPEG Program Stream — byte
    sequences elsewhere in the raw MP3 data coincidentally match MPEG-PS packet start
    codes, even though the MP3 elementary stream itself is intact and plays fine
    everywhere else. Forcing the mp3 demuxer (`ffmpeg -f mp3`) instead of auto-probing
    sidesteps the misdetection, so on a failed .mp3 fingerprint attempt, fully decode
    through that once into a temp WAV and retry before giving up. Must be a real decode
    (`-c copy` packet-copy isn't enough — verified by hand that copy still fails on an
    affected file while decoding all the way through, the way any player does, succeeds)
    and WAV sidesteps re-encoding into another ambiguity-prone MP3 container.
    """
    try:
        return _run_fpcalc(path)
    except RuntimeError:
        if path.suffix.lower() != ".mp3":
            raise
        with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
            remux = subprocess.run(
                ["ffmpeg", "-y", "-f", "mp3", "-i", str(path), tmp.name],
                capture_output=True,
                text=True,
            )
            if remux.returncode != 0:
                raise
            return _run_fpcalc(Path(tmp.name))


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
            return track
    return None
