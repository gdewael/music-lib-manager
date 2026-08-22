from __future__ import annotations

import hashlib
import secrets

import httpx
from loguru import logger

from .config import NavidromeConfig


class NavidromeClient:
    def __init__(self, config: NavidromeConfig) -> None:
        self.config = config

    def trigger_scan(self) -> None:
        if not self.config.url or not self.config.trigger_scan_after_ingest:
            return
        try:
            # Subsonic token auth (token = md5(password + salt)) instead of sending
            # the password itself as a plaintext query param.
            salt = secrets.token_hex(6)
            token = hashlib.md5((self.config.password + salt).encode()).hexdigest()
            params = {
                "u": self.config.username,
                "t": token,
                "s": salt,
                "v": "1.16.1",
                "c": "mlm",
                "f": "json",
            }
            r = httpx.get(
                f"{self.config.url}/rest/startScan",
                params=params,
                timeout=10,
            )
            r.raise_for_status()
            logger.info("Navidrome scan triggered")
        except Exception as e:
            logger.warning("Could not trigger Navidrome scan: {}", e)
