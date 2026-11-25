"""Base class and generic fallback for format metadata handlers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.core.models import ProcessOptions, TimeRule, TimestampSet, TraceFinding


class MetadataHandler(ABC):
    """Abstract interface for format-specific internal timestamp inspection and modification."""

    format_name: str = "Unknown"

    @abstractmethod
    def can_handle(self, path: Path, magic: bytes) -> bool:
        """Return True if this handler supports the given file."""

    @abstractmethod
    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        """Inspect internal timestamps and return (internal_created, internal_modified, findings, revision_count)."""

    @abstractmethod
    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        """Apply target timestamps to internal metadata and return list of modified layer names."""


class GenericHandler(MetadataHandler):
    """Fallback handler for formats with filesystem timestamps only."""

    format_name = "通用文件"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        return True

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        return (None, None, [], 0)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        return []
