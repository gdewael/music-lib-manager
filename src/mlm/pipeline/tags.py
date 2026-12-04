from __future__ import annotations

from pathlib import Path

from mutagen import File as MutagenFile


def get_tag_value(audio, *keys: str) -> str:
    """
    Read the first present value across `keys` from an already-opened mutagen file.

    Handles cross-format quirks: VComment (Opus/FLAC/OGG) raises ValueError, not
    KeyError/None, for a key that doesn't match its own format — e.g. probing an
    MP4-style key like "\xa9gen" against an Opus file. Any format's own keys are safe.
    """
    for key in keys:
        try:
            val = audio.get(key)
        except (ValueError, KeyError):
            continue
        if val:
            v = val[0] if isinstance(val, list) else val
            if isinstance(v, (bytes, bytearray)):
                return v.decode("utf-8", errors="replace").strip()
            s = str(v).strip()
            return s[2:-1] if s.startswith("b'") and s.endswith("'") else s
    return ""


def get_tag(path: Path, *keys: str) -> str:
    """Open `path` and read the first present value across `keys`."""
    audio = MutagenFile(path)
    if audio is None:
        return ""
    return get_tag_value(audio, *keys)


def read_text_tags(path: Path) -> dict:
    """{"artists": [...], "title", "album", "albumartist", "genre", "mood"} — "" / [] when absent."""
    audio = MutagenFile(path)
    if audio is None:
        return {"artists": [], "title": "", "album": "", "albumartist": "", "genre": "", "mood": ""}
    artists: list[str] = []
    for key in ("ARTIST", "TPE1", "\xa9ART"):
        try:
            val = audio.get(key)
        except (ValueError, KeyError):
            continue
        if val:
            vals = getattr(val, "text", val)
            artists = [str(v).strip() for v in (vals if isinstance(vals, list) else [vals]) if str(v).strip()]
            break
    return {
        "artists": artists,
        "title": get_tag_value(audio, "TITLE", "TIT2", "\xa9nam"),
        "album": get_tag_value(audio, "ALBUM", "TALB", "\xa9alb"),
        "albumartist": get_tag_value(audio, "ALBUMARTIST", "TPE2", "aART"),
        "genre": get_tag_value(audio, "GENRE", "TCON", "\xa9gen"),
        "mood": get_tag_value(audio, "MOOD", "----:com.apple.iTunes:MOOD", "COMM:Mood:eng"),
    }


def write_text_tags(path: Path, artists: list[str], title: str, albumartist: str, album: str) -> None:
    """Write ARTIST (multi-valued), TITLE, ALBUMARTIST, ALBUM — shared by the LLM tagger,
    manual replacements and the web UI's tag editor."""
    audio = MutagenFile(path)
    if audio is None:
        raise RuntimeError(f"mutagen cannot open {path}")
    if audio.tags is None:
        audio.add_tags()

    from mutagen.id3 import ID3Tags

    if isinstance(audio.tags, ID3Tags):
        from mutagen.id3 import TALB, TPE1, TPE2, TIT2
        # ID3 TPE1 stores multiple artists as null-separated values in one frame
        audio.tags.add(TIT2(encoding=3, text=[title]))
        audio.tags.add(TPE1(encoding=3, text=artists))
        audio.tags.add(TPE2(encoding=3, text=[albumartist]))
        audio.tags.add(TALB(encoding=3, text=[album]))
    else:
        # VorbisComment (Opus, OGG, FLAC): multiple ARTIST= lines
        audio["TITLE"] = [title]
        audio["ARTIST"] = artists
        audio["ALBUMARTIST"] = [albumartist]
        audio["ALBUM"] = [album]

    audio.save()
