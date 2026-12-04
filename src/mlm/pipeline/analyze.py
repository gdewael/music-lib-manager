from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from loguru import logger

from ..config import EssentiaConfig
from .tags import get_tag_value

_TF_NOISE = {
    "libcudart", "libcuda", "cuInit", "cudart_stub",
    "cuda_diagnostics", "cuda_driver", "oneDNN",
    "TensorflowPredict", "MusicExtractorSVM",
    "tensorflow/", "dlerror:", "kernel driver",
    "rebuild TensorFlow",
}

# Formats Essentia's TensorFlow models can read directly. Anything else (notably Opus/WebM,
# which segfault Essentia+TensorFlow) gets transcoded to a throwaway temp M4A for analysis.
_ESSENTIA_COMPATIBLE_EXTS = {".mp3", ".m4a", ".flac"}


@dataclass
class EssentiaResult:
    genre: str = ""
    mood: str = ""
    embedding: np.ndarray | None = None  # mean-pooled Discogs-EffNet embedding, shape (1280,)


def _transcode_for_analysis(path: Path) -> Path | None:
    """Throwaway temp M4A so Essentia can read a format it otherwise segfaults on."""
    temp = path.with_suffix(".essentia-temp.m4a")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(path), "-vn", "-c:a", "aac", str(temp)],
            check=True, capture_output=True,
        )
        return temp
    except subprocess.CalledProcessError as e:
        logger.warning("Could not transcode {} for Essentia analysis: {}", path.name, e.stderr)
        return None


def run_essentia(path: Path, config: EssentiaConfig) -> EssentiaResult:
    """
    Run Essentia on `path` (any format — non-M4A/MP3/FLAC is transcoded to a temp M4A for
    analysis internally, since Essentia+TensorFlow segfaults on Opus/WebM). Tags are written
    into the analyzed file AND returned as genre/mood strings for the caller to write
    explicitly to the final (possibly different) target file. Also returns the penultimate
    -layer embedding Essentia computes en route to genre/mood, for nearest-neighbor search.
    """
    if not config.script_path:
        logger.debug("Essentia script_path not set, skipping")
        return EssentiaResult()

    script = Path(config.script_path)
    if not script.exists():
        logger.warning("Essentia script not found at {}, skipping", script)
        return EssentiaResult()

    temp_source = None
    analysis_target = path
    if path.suffix.lower() not in _ESSENTIA_COMPATIBLE_EXTS:
        temp_source = _transcode_for_analysis(path)
        if temp_source is None:
            return EssentiaResult()
        analysis_target = temp_source

    try:
        log_dir = path.parent  # write Essentia's log file next to the audio in staging, not cwd
        embedding_out = analysis_target.with_suffix(".embedding.npy")
        cmd = [
            sys.executable, str(script),
            str(analysis_target),
            "--auto", "--single-file",
            "--genres", str(config.genre_count),
            "--genre-threshold", str(config.genre_threshold_pct),
            "--mood-threshold", str(config.mood_threshold_pct),
            "--genre-format", config.genre_format,
            "--overwrite",   # always replace pre-existing genre/mood (e.g. YouTube's generic tags)
            "--log-dir", str(log_dir),
            "--embedding-out", str(embedding_out),
            "--quiet",
        ]

        proc = subprocess.run(cmd, capture_output=True, text=True)

        if proc.returncode != 0:
            real_errors = [
                line for line in proc.stderr.splitlines()
                if line and not any(noise in line for noise in _TF_NOISE)
            ]
            # Always warn on a nonzero exit, even if every stderr line happened to match a
            # noise pattern (e.g. a real error mentioning the TensorflowPredict* algorithm
            # name) — silently falling through here previously masked failures as "genre=—
            # mood=—" with no warning logged anywhere.
            logger.warning(
                "Essentia failed for {} (exit {}): {}",
                path.name, proc.returncode,
                "\n".join(real_errors) if real_errors else proc.stderr[-2000:],
            )
            return EssentiaResult()

        # Read back what Essentia wrote so caller can forward them to the final file
        from mutagen import File as MutagenFile
        audio = MutagenFile(analysis_target)
        genre = get_tag_value(audio, "GENRE", "\xa9gen") if audio else ""
        mood  = get_tag_value(audio, "MOOD",  "----:com.apple.iTunes:MOOD") if audio else ""

        embedding = None
        if embedding_out.exists():
            try:
                embedding = np.load(embedding_out)
            except Exception as e:
                logger.warning("Could not read Essentia embedding for {}: {}", path.name, e)
            finally:
                embedding_out.unlink(missing_ok=True)

        logger.info("Essentia tagged: {} | genre={} mood={}", path.name, genre[:40] or "—", mood[:30] or "—")
        return EssentiaResult(genre=genre, mood=mood, embedding=embedding)
    finally:
        if temp_source and temp_source.exists():
            temp_source.unlink()


def write_essentia_tags(path: Path, genre: str, mood: str) -> None:
    """Write Essentia genre/mood into an already-transcoded file (e.g. Opus)."""
    if not genre and not mood:
        return
    from mutagen import File as MutagenFile
    from mutagen.id3 import ID3Tags
    audio = MutagenFile(path)
    if audio is None or audio.tags is None:
        return
    if isinstance(audio.tags, ID3Tags):
        if genre:
            from mutagen.id3 import TCON
            audio.tags.add(TCON(encoding=3, text=[genre]))
        if mood:
            from mutagen.id3 import COMM
            audio.tags.add(COMM(encoding=3, lang="eng", desc="Mood", text=[mood]))
    else:
        if genre:
            audio["GENRE"] = [genre]
        if mood:
            audio["MOOD"] = [mood]
    audio.save()
