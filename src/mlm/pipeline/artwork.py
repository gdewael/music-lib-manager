from __future__ import annotations

import base64
import io
from pathlib import Path

from loguru import logger
from mutagen import File as MutagenFile
from mutagen.id3 import ID3Tags
from PIL import Image


_MAX_SIZE = (1000, 1000)


def _picture_format(audio) -> str:
    """Which cover-art storage convention `audio` uses: "id3", "flac", or "vorbis"
    (Opus/OGG) — shared by embed_artwork() and extract_embedded_artwork()."""
    if isinstance(audio.tags, ID3Tags):
        return "id3"
    if hasattr(audio, "pictures"):
        return "flac"
    return "vorbis"


def _resize_to_jpeg(image_path: Path) -> bytes:
    with Image.open(image_path) as img:
        img.thumbnail(_MAX_SIZE)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def embed_artwork(audio_path: Path, thumbnail_path: Path) -> None:
    if not thumbnail_path.exists():
        logger.debug("Thumbnail not found: {}", thumbnail_path)
        return

    try:
        jpeg_bytes = _resize_to_jpeg(thumbnail_path)
    except Exception as e:
        logger.warning("Could not process thumbnail {}: {}", thumbnail_path, e)
        return

    audio = MutagenFile(audio_path)
    if audio is None:
        logger.warning("mutagen cannot open {} for artwork", audio_path)
        return
    if audio.tags is None:
        audio.add_tags()

    try:
        fmt = _picture_format(audio)
        if fmt == "id3":
            _embed_id3(audio, jpeg_bytes)
        elif fmt == "flac":
            _embed_flac(audio, jpeg_bytes)
        else:
            _embed_vorbis(audio, jpeg_bytes)
        audio.save()
        logger.debug("Cover art embedded: {}", audio_path.name)
    except Exception as e:
        logger.warning("Could not embed artwork in {}: {}", audio_path.name, e)


def _embed_vorbis(audio, jpeg_bytes: bytes) -> None:
    from mutagen.flac import Picture
    pic = Picture()
    pic.data = jpeg_bytes
    pic.type = 3  # Cover (front)
    pic.mime = "image/jpeg"
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        pic.width, pic.height = img.size
    pic.depth = 24
    audio["METADATA_BLOCK_PICTURE"] = [
        base64.b64encode(pic.write()).decode("ascii")
    ]


def _embed_flac(audio, jpeg_bytes: bytes) -> None:
    from mutagen.flac import Picture
    audio.clear_pictures()
    pic = Picture()
    pic.data = jpeg_bytes
    pic.type = 3
    pic.mime = "image/jpeg"
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        pic.width, pic.height = img.size
    pic.depth = 24
    audio.add_picture(pic)


def _embed_id3(audio, jpeg_bytes: bytes) -> None:
    from mutagen.id3 import APIC
    audio.tags.delall("APIC")
    audio.tags.add(
        APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=jpeg_bytes)
    )


def extract_embedded_artwork(path: Path, dest: Path) -> Path | None:
    """
    Pull an already-embedded cover image out of `path` (a local-library file being copied
    into the pipeline) and save its raw bytes to `dest`, so it can be passed to
    embed_artwork() the same way a downloaded thumbnail is — transcoding with `-vn` strips
    embedded art, so without this a local file's existing cover would just be lost.
    Returns dest on success, None if there's no embedded picture to extract.
    """
    audio = MutagenFile(path)
    if audio is None or audio.tags is None:
        return None

    try:
        data: bytes | None = None
        fmt = _picture_format(audio)
        if fmt == "id3":
            frames = audio.tags.getall("APIC")
            if frames:
                data = frames[0].data
        elif fmt == "flac":
            if audio.pictures:
                data = audio.pictures[0].data
        else:
            from mutagen.flac import Picture
            block = audio.get("METADATA_BLOCK_PICTURE")
            if block:
                data = Picture(base64.b64decode(block[0])).data

        if not data:
            return None
        dest.write_bytes(data)
        return dest
    except Exception as e:
        logger.debug("Could not extract embedded artwork from {}: {}", path.name, e)
        return None
