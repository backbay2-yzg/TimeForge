"""Handler for legacy OLE2 compound binary documents (.doc, .xls, .ppt, legacy .wps/.et/.dps)."""

from __future__ import annotations

import struct
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import olefile

from src.core.handlers.base import MetadataHandler
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
)
from src.core.win_fs import datetime_to_filetime

OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
OLE2_EXTS = {".doc", ".xls", ".ppt", ".dot", ".xlt", ".pot", ".wps", ".et", ".dps"}

FMTID_SUMMARY_INFO = uuid.UUID("F29F85E0-4FF9-1068-AB91-08002B27B3D9").bytes_le
PIDSI_LASTPRINTED = 0x0B
PIDSI_CREATE_DTM = 0x0C
PIDSI_LASTSAVE_DTM = 0x0D
VT_FILETIME = 0x0040


def _stream_offset_to_physical(
    ole: olefile.OleFileIO,
    start_sect: int,
    stream_size: int,
    stream_offset: int,
) -> int:
    """Map a logical byte offset inside an OLE2 stream to a physical file byte offset."""
    if stream_offset < 0 or stream_offset >= stream_size:
        raise ValueError(f"Stream offset {stream_offset} out of bounds (size={stream_size})")

    if stream_size < ole.minisectorcutoff:
        if not ole.minifat:
            ole.loadminifat()
        mini_idx = stream_offset // ole.mini_sector_size
        mini_in_off = stream_offset % ole.mini_sector_size
        cur_mini = start_sect
        for _ in range(mini_idx):
            if cur_mini < 0 or cur_mini >= len(ole.minifat):
                raise ValueError(f"Broken MiniFAT chain at sector {cur_mini}")
            cur_mini = ole.minifat[cur_mini]
        if cur_mini >= olefile.MAXREGSECT:
            raise ValueError(f"Unexpected MiniFAT sentinel {cur_mini:#x}")

        root_offset = cur_mini * ole.mini_sector_size + mini_in_off
        sect_idx = root_offset // ole.sector_size
        in_sect_off = root_offset % ole.sector_size
        cur_fat = ole.root.isectStart
        for _ in range(sect_idx):
            if cur_fat < 0 or cur_fat >= len(ole.fat):
                raise ValueError(f"Broken Root FAT chain at sector {cur_fat}")
            cur_fat = ole.fat[cur_fat]
        if cur_fat >= olefile.MAXREGSECT:
            raise ValueError(f"Unexpected Root FAT sentinel {cur_fat:#x}")
        return (cur_fat + 1) * ole.sector_size + in_sect_off

    sect_idx = stream_offset // ole.sector_size
    in_sect_off = stream_offset % ole.sector_size
    cur_fat = start_sect
    for _ in range(sect_idx):
        if cur_fat < 0 or cur_fat >= len(ole.fat):
            raise ValueError(f"Broken FAT chain at sector {cur_fat}")
        cur_fat = ole.fat[cur_fat]
    if cur_fat >= olefile.MAXREGSECT:
        raise ValueError(f"Unexpected FAT sentinel {cur_fat:#x}")
    return (cur_fat + 1) * ole.sector_size + in_sect_off


def _find_summary_property_offsets(stream_bytes: bytes) -> dict[int, int]:
    """Locate byte offsets of VT_FILETIME payloads for PIDSI_* properties in SummaryInformation."""
    offsets: dict[int, int] = {}
    if len(stream_bytes) < 48:
        return offsets

    byte_order, _fmt_ver = struct.unpack_from("<HH", stream_bytes, 0)
    if byte_order != 0xFFFE:
        return offsets
    num_sets = struct.unpack_from("<I", stream_bytes, 24)[0]
    sec_offset: Optional[int] = None
    for i in range(num_sets):
        pos = 28 + i * 20
        if pos + 20 > len(stream_bytes):
            break
        fmtid = stream_bytes[pos : pos + 16]
        off = struct.unpack_from("<I", stream_bytes, pos + 16)[0]
        if fmtid == FMTID_SUMMARY_INFO:
            sec_offset = off
            break

    if sec_offset is None or sec_offset + 8 > len(stream_bytes):
        return offsets

    _sec_size, prop_count = struct.unpack_from("<II", stream_bytes, sec_offset)
    for i in range(prop_count):
        entry_pos = sec_offset + 8 + i * 8
        if entry_pos + 8 > len(stream_bytes):
            break
        prop_id, rel_off = struct.unpack_from("<II", stream_bytes, entry_pos)
        if prop_id not in (PIDSI_CREATE_DTM, PIDSI_LASTSAVE_DTM, PIDSI_LASTPRINTED):
            continue
        prop_abs = sec_offset + rel_off
        if prop_abs + 12 > len(stream_bytes):
            continue
        prop_type = struct.unpack_from("<I", stream_bytes, prop_abs)[0]
        if prop_type == VT_FILETIME:
            offsets[prop_id] = prop_abs + 4
    return offsets


def _ole_utc_to_local(dt: datetime) -> datetime:
    """Convert naive UTC datetime from olefile metadata to local timezone-aware datetime."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return ensure_local_dt(dt)


class OLE2Handler(MetadataHandler):
    """Inspect and safely in-place patch OLE2 SummaryInformation timestamps."""

    format_name = "Office OLE2 (旧版)"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        if not magic.startswith(OLE2_MAGIC):
            return False
        return olefile.isOleFile(path)

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        internal_created: Optional[datetime] = None
        internal_modified: Optional[datetime] = None

        with olefile.OleFileIO(path) as ole:
            meta = ole.get_metadata()
            if meta.create_time is not None:
                internal_created = _ole_utc_to_local(meta.create_time)
                findings.append(
                    TraceFinding(
                        layer="OLE2 元数据",
                        field="SummaryInformation: create_time",
                        raw_value=internal_created.strftime("%Y-%m-%d %H:%M:%S"),
                        parsed_dt=internal_created,
                    )
                )
            if meta.last_saved_time is not None:
                internal_modified = _ole_utc_to_local(meta.last_saved_time)
                findings.append(
                    TraceFinding(
                        layer="OLE2 元数据",
                        field="SummaryInformation: last_saved_time",
                        raw_value=internal_modified.strftime("%Y-%m-%d %H:%M:%S"),
                        parsed_dt=internal_modified,
                    )
                )
            if meta.last_printed is not None:
                lp = _ole_utc_to_local(meta.last_printed)
                findings.append(
                    TraceFinding(
                        layer="OLE2 元数据",
                        field="SummaryInformation: last_printed",
                        raw_value=lp.strftime("%Y-%m-%d %H:%M:%S"),
                        parsed_dt=lp,
                    )
                )

        return (internal_created, internal_modified, findings, 0)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        patches: list[tuple[int, int]] = []  # (physical_offset, byte_value)

        with olefile.OleFileIO(path) as ole:
            if not ole.exists("\x05SummaryInformation"):
                return []
            sid = ole._find("\x05SummaryInformation")
            dirent = ole.direntries[sid]
            start_sect = dirent.isectStart
            stream_size = dirent.size
            with ole.openstream("\x05SummaryInformation") as st:
                stream_bytes = st.read()

            prop_offsets = _find_summary_property_offsets(stream_bytes)
            if not prop_offsets:
                return []

            target_map = {
                PIDSI_CREATE_DTM: datetime_to_filetime(target.created),
                PIDSI_LASTSAVE_DTM: datetime_to_filetime(target.modified),
                PIDSI_LASTPRINTED: datetime_to_filetime(target.modified),
            }
            for prop_id, stream_off in prop_offsets.items():
                ft_bytes = struct.pack("<Q", target_map[prop_id])
                for idx, b in enumerate(ft_bytes):
                    phys_off = _stream_offset_to_physical(
                        ole, start_sect, stream_size, stream_off + idx
                    )
                    patches.append((phys_off, b))

        if not patches:
            return []

        with open(path, "r+b") as fh:
            for phys_off, b in patches:
                fh.seek(phys_off)
                fh.write(bytes((b,)))
            fh.flush()

        return ["OLE2 SummaryInformation (二进制原地更新)"]
