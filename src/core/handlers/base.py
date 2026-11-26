"""Base class, generic fallback, and lightweight shared I/O utilities for metadata handlers."""

from __future__ import annotations

import ctypes
import logging
import os
import struct
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.core.models import ProcessOptions, TimeRule, TimestampSet, TraceFinding

logger = logging.getLogger(__name__)

_WIN_ATTR_READONLY = 0x00000001
_WIN_ATTR_HIDDEN = 0x00000002
_WIN_ATTR_SYSTEM = 0x00000004
_WIN_ATTR_PROTECTED_MASK = _WIN_ATTR_READONLY | _WIN_ATTR_HIDDEN | _WIN_ATTR_SYSTEM
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

ZIP_EXTRA_ZIP64 = 0x0001
ZIP_EXTRA_NTFS = 0x000A
ZIP_EXTRA_PKWARE_UNIX = 0x000D
ZIP_EXTRA_UT = 0x5455
ZIP_EXTRA_IZ_UNIX = 0x5855
ZIP_TIME_AND_Z64_EXTRA_IDS = frozenset(
    {ZIP_EXTRA_ZIP64, ZIP_EXTRA_NTFS, ZIP_EXTRA_PKWARE_UNIX, ZIP_EXTRA_UT, ZIP_EXTRA_IZ_UNIX}
)


def make_sibling_tmp_path(path: Path) -> Path:
    """Create a collision-free sibling temporary file path using PID + random UUID."""
    return path.with_name(f".{path.name}.tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}")


def _win_get_attrs(path: Path) -> Optional[int]:
    if os.name != "nt":
        return None
    attrs = ctypes.windll.kernel32.GetFileAttributesW(os.fspath(path))
    if attrs == _INVALID_FILE_ATTRIBUTES:
        return None
    return int(attrs)


def _win_set_attrs(path: Path, attrs: int) -> None:
    if os.name != "nt":
        return
    ctypes.windll.kernel32.SetFileAttributesW(os.fspath(path), int(attrs))


def safe_atomic_replace(tmp_path: Path, target_path: Path) -> None:
    """Atomically replace target_path with tmp_path, handling Windows R/H/S attributes safely."""
    orig_attrs = _win_get_attrs(target_path) if target_path.exists() else None
    cleared = False
    if orig_attrs is not None and (orig_attrs & _WIN_ATTR_PROTECTED_MASK):
        _win_set_attrs(target_path, orig_attrs & ~_WIN_ATTR_PROTECTED_MASK)
        cleared = True
    try:
        os.replace(tmp_path, target_path)
    except Exception:
        if cleared and orig_attrs is not None and target_path.exists():
            try:
                _win_set_attrs(target_path, orig_attrs)
            except Exception as restore_exc:
                logger.debug("Failed to restore attributes on %s after replace error: %s", target_path, restore_exc)
        raise

    if orig_attrs is not None and (orig_attrs & _WIN_ATTR_PROTECTED_MASK):
        try:
            cur_attrs = _win_get_attrs(target_path)
            restored = (
                (cur_attrs | (orig_attrs & _WIN_ATTR_PROTECTED_MASK))
                if cur_attrs is not None
                else orig_attrs
            )
            _win_set_attrs(target_path, restored)
        except Exception as restore_exc:
            logger.debug("Failed to restore attributes on %s: %s", target_path, restore_exc)


def strip_zip_extra_ids(extra: bytes, drop_ids: frozenset[int] | set[int]) -> bytes:
    """Strip specified extra-field header IDs from a ZIP extra buffer while keeping others intact."""
    if not extra:
        return b""
    out = bytearray()
    pos = 0
    n = len(extra)
    while pos + 4 <= n:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        end = pos + 4 + data_size
        if end > n:
            break
        if header_id not in drop_ids:
            out.extend(extra[pos:end])
        pos = end
    return bytes(out)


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
