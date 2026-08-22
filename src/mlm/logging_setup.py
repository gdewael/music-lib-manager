from __future__ import annotations

import os
import sys

from loguru import logger


def configure_logging() -> None:
    """
    Replace loguru's default stderr sink with one whose level is configurable via
    LOG_LEVEL (default INFO). Call once, near the top of each entry point, before
    any other module logs anything.
    """
    logger.remove()
    logger.add(sys.stderr, level=os.environ.get("LOG_LEVEL", "INFO"))
