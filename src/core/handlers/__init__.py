"""Lazy format handler registry and lightweight magic-byte detection router."""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any

from src.core.handlers.base import GenericHandler, MetadataHandler

logger = logging.getLogger(__name__)

_GENERIC_HANDLER = GenericHandler()
_HANDLER_CACHE: dict[str, MetadataHandler] = {}

_HANDLER_SPECS: dict[str, tuple[str, str]] = {
    "ooxml": ("src.core.handlers.ooxml_handler", "OOXMLHandler"),
    "ole2": ("src.core.handlers.ole2_handler", "OLE2Handler"),
    "pdf": ("src.core.handlers.pdf_handler", "PDFHandler"),
    "image": ("src.core.handlers.image_handler", "ImageHandler"),
    "media": ("src.core.handlers.media_handler", "MediaHandler"),
    "zip": ("src.core.handlers.zip_handler", "ZipArchiveHandler"),
}

_CLASS_NAME_TO_KEY: dict[str, str] = {
    cls_name: key for key, (_mod, cls_name) in _HANDLER_SPECS.items()
}

_OOXML_EXTS = frozenset(
    {
        ".docx",
        ".xlsx",
        ".pptx",
        ".docm",
        ".xlsm",
        ".pptm",
        ".dotx",
        ".xltx",
        ".potx",
        ".dotm",
        ".xltm",
        ".potm",
        ".wps",
        ".et",
        ".dps",
    }
)
_NON_OFFICE_ZIP_EXTS = frozenset(
    {
        ".zip",
        ".nupkg",
        ".vsix",
        ".xps",
        ".oxps",
        ".3mf",
        ".jar",
        ".apk",
        ".epub",
        ".odt",
        ".ods",
        ".odp",
    }
)
_OLE2_EXTS = frozenset({".doc", ".xls", ".ppt", ".dot", ".xlt", ".pot", ".wps", ".et", ".dps"})
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"})
_MEDIA_EXTS = frozenset({".mp4", ".mov", ".m4a", ".m4v", ".3gp", ".mp3", ".flac", ".ogg"})

_NON_MEDIA_BMFF_BRANDS = frozenset(
    {
        b"heic",
        b"heix",
        b"hevc",
        b"hevx",
        b"heim",
        b"heis",
        b"hevm",
        b"hevs",
        b"mif1",
        b"msf1",
        b"avif",
        b"avis",
        b"crx ",
        b"jp2 ",
        b"jpx ",
        b"jxl ",
    }
)


def _get_handler(key: str) -> MetadataHandler:
    handler = _HANDLER_CACHE.get(key)
    if handler is None:
        mod_path, cls_name = _HANDLER_SPECS[key]
        mod = importlib.import_module(mod_path)
        handler = getattr(mod, cls_name)()
        _HANDLER_CACHE[key] = handler
    return handler


def _candidate_keys(path: Path, magic: bytes) -> list[str]:
    """Return ordered candidate handler keys using only cheap extension + 32-byte magic checks."""
    ext = path.suffix.lower()
    keys: list[str] = []

    # 1. OOXML (ZIP-based Office docs; exclude plain .zip & non-Office OPC containers)
    if magic.startswith(b"PK\x03\x04") and ext not in _NON_OFFICE_ZIP_EXTS:
        if ext in _OOXML_EXTS or ext == "":
            keys.append("ooxml")

    # 2. Legacy OLE2 Office docs (only known legacy Office extensions, never .msi/.msg/encrypted OOXML)
    if magic.startswith(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1") and ext in _OLE2_EXTS:
        keys.append("ole2")

    # 3. PDF
    if magic.startswith(b"%PDF-") or ext == ".pdf":
        keys.append("pdf")

    # 4. Images (JPEG, PNG, WebP, TIFF)
    if (
        magic.startswith(b"\xff\xd8\xff")
        or magic.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(magic) >= 12 and magic[:4] == b"RIFF" and magic[8:12] == b"WEBP")
        or magic.startswith((b"II*\x00", b"MM\x00*"))
        or ext in _IMAGE_EXTS
    ):
        keys.append("image")

    # 5. Media (ISO-BMFF video/audio excluding HEIC/AVIF/CR3/JP2 image brands, + MP3/FLAC/OGG)
    is_bmff_magic = len(magic) >= 12 and magic[4:8] == b"ftyp"
    if is_bmff_magic:
        major_brand = magic[8:12]
        if major_brand not in _NON_MEDIA_BMFF_BRANDS:
            keys.append("media")
    elif ext in _MEDIA_EXTS:
        keys.append("media")

    # 6. Plain ZIP archives
    if ext == ".zip" and magic.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        keys.append("zip")

    return keys


def detect_handler(path: Path) -> MetadataHandler:
    """Detect the appropriate metadata handler for a file using magic bytes + extension."""
    try:
        with open(path, "rb") as fh:
            magic = fh.read(32)
    except OSError as exc:
        logger.debug("Could not read magic bytes from %s: %s", path, exc)
        magic = b""

    for key in _candidate_keys(path, magic):
        try:
            handler = _get_handler(key)
            if handler.can_handle(path, magic):
                return handler
        except Exception as exc:
            logger.debug("Handler %s.can_handle failed on %s: %s", key, path, exc)
            continue
    return _GENERIC_HANDLER


def __getattr__(name: str) -> Any:
    """Lazy compatibility exports for handler classes if imported from src.core.handlers."""
    if name in _CLASS_NAME_TO_KEY:
        key = _CLASS_NAME_TO_KEY[name]
        mod_path, cls_name = _HANDLER_SPECS[key]
        mod = importlib.import_module(mod_path)
        return getattr(mod, cls_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "GenericHandler",
    "MetadataHandler",
    "detect_handler",
    "ImageHandler",
    "MediaHandler",
    "OLE2Handler",
    "OOXMLHandler",
    "PDFHandler",
    "ZipArchiveHandler",
]
