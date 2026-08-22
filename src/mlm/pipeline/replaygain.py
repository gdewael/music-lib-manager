from __future__ import annotations

import subprocess
from pathlib import Path

from loguru import logger

from ..config import ReplayGainConfig


def run_replaygain(path: Path, config: ReplayGainConfig) -> None:
    if not config.enabled:
        return

    try:
        subprocess.run(
            ["rsgain", "custom", "--tagmode=i", "--loudness=-18", str(path)],
            check=True,
            capture_output=True,
            text=True,
        )
        logger.debug("ReplayGain tagged: {}", path.name)
    except FileNotFoundError:
        logger.warning("rsgain not found, skipping ReplayGain")
    except subprocess.CalledProcessError as e:
        logger.warning("rsgain failed for {}: {}", path.name, e.stderr.strip() or e)
