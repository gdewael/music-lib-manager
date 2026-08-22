from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..config import SourceConfig
from ..db import SourceItem


@dataclass
class SourceTrack:
    url: str
    source_id: str
    title: str = ""
    uploader: str = ""


def seen_urls() -> set[str]:
    """URLs (or, for local_folder, file paths) already queued as a SourceItem — a
    source's poll() should skip these when deciding what's new."""
    return set(item.url for item in SourceItem.select(SourceItem.url))


class BaseSource(ABC):
    def __init__(self, config: SourceConfig) -> None:
        self.config = config

    @property
    def source_id(self) -> str:
        return self.config.source_id

    @abstractmethod
    def poll(self) -> list[SourceTrack]:
        """Return tracks not yet seen in the DB."""
        ...
