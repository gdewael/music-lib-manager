from __future__ import annotations

import re

# Shared by fingerprint.py, importer.py, sources/local_folder.py — anything that needs to
# recognize a file as audio without downloading/decoding it first.
AUDIO_EXTS = {".mp3", ".flac", ".opus", ".ogg", ".m4a", ".wav", ".aiff", ".wv", ".ape"}

LOSSLESS_EXTS = {".flac", ".wav", ".aiff", ".wv", ".ape"}

_UNSAFE = re.compile(r'[/\\:*?"<>|]')


def safe_filename(s: str) -> str:
    """Strip characters unsafe in filenames, cap length, never return empty."""
    return _UNSAFE.sub("_", s).strip(". ")[:200] or "Unknown"
