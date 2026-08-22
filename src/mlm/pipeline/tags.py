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
