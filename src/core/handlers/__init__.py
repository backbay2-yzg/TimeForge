"""Format handler registry and magic-byte detection router."""

from __future__ import annotations

from pathlib import Path

from src.core.handlers.base import GenericHandler, MetadataHandler
from src.core.handlers.image_handler import ImageHandler
from src.core.handlers.media_handler import MediaHandler
from src.core.handlers.ole2_handler import OLE2Handler
from src.core.handlers.ooxml_handler import OOXMLHandler
from src.core.handlers.pdf_handler import PDFHandler
from src.core.handlers.zip_handler import ZipArchiveHandler

_HANDLERS: list[MetadataHandler] = [
    OOXMLHandler(),
    OLE2Handler(),
    PDFHandler(),
    ImageHandler(),
    MediaHandler(),
    ZipArchiveHandler(),
]
_GENERIC_HANDLER = GenericHandler()


def detect_handler(path: Path) -> MetadataHandler:
    """Detect the appropriate metadata handler for a file using magic bytes + extension."""
    try:
        with open(path, "rb") as fh:
            magic = fh.read(32)
    except OSError:
        magic = b""

    for handler in _HANDLERS:
        try:
            if handler.can_handle(path, magic):
                return handler
        except Exception:
            continue
    return _GENERIC_HANDLER
