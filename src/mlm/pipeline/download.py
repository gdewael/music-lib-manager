from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yt_dlp
from loguru import logger
from mutagen import File as MutagenFile

from ..config import DownloadConfig
from .artwork import extract_embedded_artwork
from .paths import LOSSLESS_EXTS
from .tags import get_tag_value

# Deliberately separate from pipeline.paths.AUDIO_EXTS: this recognizes yt-dlp's own raw
# download output (hence .webm/.mp4), not "is this a valid pre-existing library file".
_AUDIO_EXTS = {".opus", ".mp3", ".m4a", ".ogg", ".webm", ".flac", ".wav", ".mp4"}
_THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

# Below this, the best-scoring YouTube search result doesn't look like the requested track at
# all (e.g. a same-artist but different song) — refuse to download it rather than silently
# mistagging whatever came back highest-ranked.
_MIN_SEARCH_MATCH_SIMILARITY = 0.3
_WEAK_SEARCH_MATCH_SIMILARITY = 0.6


@dataclass
class DownloadResult:
    raw_path: Path            # M4A (or best native format) — run Essentia on this
    audio_path: Path          # final Opus (after transcode) — LLM/art/rsgain go here
    info: dict
    thumbnail_path: Path | None


def download_track(
    url: str, staging_dir: Path, config: DownloadConfig, title: str = "", uploader: str = "",
) -> DownloadResult:
    """
    Download `url` into staging.

    Spotify never serves raw audio at all — every Spotify track is resolved via a
    YouTube search using its known (uploader, title). SoundCloud tracks that fail
    outright (e.g. Go+/DRM-restricted, "not streamable" errors) get the same search
    fallback, since many SoundCloud uploads are also available on YouTube.
    """
    track_dir = staging_dir / _url_hash(url)
    track_dir.mkdir(parents=True, exist_ok=True)

    if "open.spotify.com" in url:
        if not title:
            raise RuntimeError(f"Cannot resolve Spotify track without a title: {url}")
        logger.info("Spotify track (no direct audio) — searching YouTube for: {} — {}", uploader, title)
        return _search_and_download(track_dir, config, title, uploader)

    logger.info("Downloading: {}", url)
    try:
        return _download(url, track_dir, config)
    except Exception as e:
        if "soundcloud.com" not in url or not title:
            raise
        uploader = uploader or _soundcloud_oembed_author(url)
        logger.warning(
            "SoundCloud download failed ({}). Falling back to YouTube search for: {} — {}",
            e, uploader, title,
        )
        _clear_dir(track_dir)
        try:
            return _search_and_download(track_dir, config, title, uploader)
        except Exception as fallback_e:
            raise RuntimeError(
                f"SoundCloud download failed ({e}); YouTube fallback also failed ({fallback_e})"
            ) from fallback_e


def copy_local_track(path: Path, staging_dir: Path) -> DownloadResult:
    """
    Bring a local_folder source file into staging the same way a URL download does —
    except by copying rather than fetching, and the original is never touched. Initial
    title/uploader for the tagger come from the file's own existing TITLE/ARTIST tags
    (falling back to the filename), and any embedded cover art is extracted up front so it
    survives the transcode step later (which strips embedded pictures via ffmpeg's -vn).
    """
    track_dir = staging_dir / _url_hash(str(path))
    track_dir.mkdir(parents=True, exist_ok=True)

    raw_path = track_dir / f"raw{path.suffix.lower()}"
    shutil.copy2(path, raw_path)

    audio = MutagenFile(path)
    title = (get_tag_value(audio, "TITLE", "TIT2", "\xa9nam") if audio else "") or path.stem
    uploader = get_tag_value(audio, "ARTIST", "TPE1", "\xa9ART") if audio else ""

    thumbnail_path = extract_embedded_artwork(path, track_dir / "cover")

    return DownloadResult(
        raw_path=raw_path,
        audio_path=raw_path,
        info={"title": title, "uploader": uploader},
        thumbnail_path=thumbnail_path,
    )


def _search_and_download(
    track_dir: Path, config: DownloadConfig, title: str, uploader: str
) -> DownloadResult:
    """
    Resolve (uploader, title) to a concrete YouTube video and download it. The caller's
    title/uploader are already-verified (from SoundCloud/Spotify metadata) — overwrite
    the matched video's own info with them rather than trusting it, since search results
    are frequently mistitled reposts. But only after confirming the *audio* we're about to
    grab plausibly matches — a "- Topic" channel result that's some other song by the same
    artist would otherwise get force-labeled with the wrong title (see _resolve_search_url).
    """
    query = f"{uploader} {title}".strip() if uploader else title
    resolved = _resolve_search_url(query)
    if resolved is None:
        raise RuntimeError(f"No YouTube search results for: {query!r}")

    resolved_url, similarity = resolved
    if similarity < _MIN_SEARCH_MATCH_SIMILARITY:
        raise RuntimeError(
            f"Best YouTube match for {query!r} doesn't look like the requested track "
            f"(title similarity={similarity:.2f}) — refusing to download a likely-wrong song"
        )
    if similarity < _WEAK_SEARCH_MATCH_SIMILARITY:
        logger.warning("Weak YouTube search match for {!r} (similarity={:.2f})", query, similarity)

    result = _download(resolved_url, track_dir, config)
    if title:
        result.info["title"] = title
    if uploader:
        result.info["uploader"] = uploader
    return result


def _normalize_for_match(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _title_similarity(query: str, candidate_title: str) -> float:
    return difflib.SequenceMatcher(
        None, _normalize_for_match(query), _normalize_for_match(candidate_title)
    ).ratio()


def _resolve_search_url(query: str) -> tuple[str, float] | None:
    """
    Resolve `query` to a concrete YouTube video URL. Search ranking is noisy — the top hit
    can be a mistitled reupload, or worse, a different song entirely by the same artist — so
    every one of the top 5 results is scored against `query` by title similarity, and the
    best-matching one wins. A YouTube Music "<Artist> - Topic" auto-channel upload only
    breaks ties among near-equally-good matches now (clean, deterministic metadata, see
    _initial_tags) — it no longer wins outright just for being a Topic upload, which is what
    previously let a same-artist-wrong-song Topic result through unchecked.

    Returns (url, similarity) so the caller can decide whether to trust a weak match.
    """
    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch5:{query}", download=False)
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                return None

            scored = [(e, _title_similarity(query, e.get("title") or "")) for e in entries]
            best_score = max(s for _, s in scored)
            # Prefer a Topic upload only among near-best matches, not unconditionally.
            near_best = [e for e, s in scored if s >= best_score - 0.05]
            topic_entry = next(
                (e for e in near_best if (e.get("uploader") or e.get("channel") or "").endswith(" - Topic")),
                None,
            )
            best_entry = topic_entry or near_best[0]
            url = best_entry.get("url") or best_entry.get("webpage_url")
            return (url, best_score) if url else None
    except Exception as e:
        logger.debug("YouTube search resolve failed for {!r}: {}", query, e)
        return None


def _download(url: str, track_dir: Path, config: DownloadConfig) -> DownloadResult:
    # Download native audio (prefer M4A — Essentia handles it; avoid WebM)
    ydl_opts: dict = {
        # The android client (below) only ever exposes combined audio+video formats for
        # some videos, not separate audio-only ones — "best" as a final fallback covers
        # that case; ffmpeg strips the video track later regardless.
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best[ext=mp4]/best",
        "outtmpl": str(track_dir / "raw.%(ext)s"),
        "writeinfojson": True,
        "writethumbnail": True,
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": True}],
        "ignoreerrors": False,
        # YouTube's default web client intermittently 403s stream URLs (anti-bot
        # throttling); the android client avoids that signature check entirely.
        "extractor_args": {"youtube": {"player_client": ["android"]}},
    }
    if config.max_filesize_mb:
        ydl_opts["max_filesize"] = config.max_filesize_mb * 1024 * 1024

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    raw_path = _find_file(track_dir, _AUDIO_EXTS, stem="raw")
    if raw_path is None:
        raise RuntimeError(f"No audio file found in {track_dir} after download")

    info_files = list(track_dir.glob("*.info.json"))
    info: dict = {}
    if info_files:
        with open(info_files[0]) as f:
            info = json.load(f)

    thumbnail_path = _find_file(track_dir, _THUMB_EXTS)

    return DownloadResult(
        raw_path=raw_path,
        audio_path=raw_path,   # updated to transcoded path by transcode_to_preferred()
        info=info,
        thumbnail_path=thumbnail_path,
    )


def _soundcloud_oembed_author(url: str) -> str:
    """
    SoundCloud's public oEmbed endpoint returns the uploader's display name even for
    DRM-restricted tracks that yt-dlp's extractor refuses to process at all — this is the
    only reliable way to get an artist hint for the YouTube fallback search in that case.
    """
    try:
        import httpx

        r = httpx.get(
            "https://soundcloud.com/oembed", params={"format": "json", "url": url}, timeout=10
        )
        r.raise_for_status()
        return (r.json().get("author_name") or "").strip()
    except Exception as e:
        logger.debug("SoundCloud oEmbed lookup failed for {}: {}", url, e)
        return ""


def _clear_dir(track_dir: Path) -> None:
    """Remove partial/failed download artifacts before retrying in the same staging dir."""
    for f in track_dir.iterdir():
        if f.is_file():
            f.unlink()


def transcode_to_preferred(result: DownloadResult, config: DownloadConfig) -> DownloadResult:
    """
    Transcode raw_path → preferred codec. Call this AFTER Essentia has tagged raw_path
    so ffmpeg carries the Essentia tags through to the final file.
    Returns a new DownloadResult with audio_path pointing at the transcoded file.
    """
    src = result.raw_path
    if config.preferred_codec == "keep" or src.suffix.lstrip(".") == config.preferred_codec:
        return result
    if config.preserve_lossless and src.suffix.lower() in LOSSLESS_EXTS:
        return result

    ext_map = {"opus": ".opus", "mp3": ".mp3", "aac": ".m4a", "flac": ".flac"}
    suffix = ext_map.get(config.preferred_codec, f".{config.preferred_codec}")
    dest = src.with_suffix(suffix)

    _codec_map = {"opus": "libopus", "mp3": "libmp3lame", "aac": "aac"}
    ffmpeg_codec = _codec_map.get(config.preferred_codec, config.preferred_codec)

    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", ffmpeg_codec,
         "-map_metadata", "0", str(dest)],
        check=True, capture_output=True,
    )

    return DownloadResult(
        raw_path=result.raw_path,
        audio_path=dest,
        info=result.info,
        thumbnail_path=result.thumbnail_path,
    )


def _find_file(directory: Path, extensions: set[str], stem: str | None = None) -> Path | None:
    for f in sorted(directory.iterdir()):
        if f.suffix.lower() in extensions and not f.name.endswith(".info.json"):
            if stem is None or f.stem == stem:
                return f
    return None


def _url_hash(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:16]
