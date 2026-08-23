from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from .paths import safe_filename


def _destination(
    library_root: Path, mode: str, artist: str, title: str, suffix: str, now: datetime
) -> Path:
    name = safe_filename(f"{artist} - {title}") + suffix

    if mode == "by_month":
        folder = library_root / now.strftime("%Y-%m")
    else:
        folder = library_root

    dest = folder / name
    if not dest.exists():
        return dest

    stem = Path(name).stem
    for i in range(2, 1000):
        candidate = folder / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Too many filename collisions for {name}")


def move_to_library(
    src: Path,
    library_root: Path,
    mode: str,
    artist: str,
    title: str,
    now: datetime | None = None,
) -> Path:
    if now is None:
        now = datetime.now()
    dest = _destination(library_root, mode, artist, title, src.suffix, now)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return dest
