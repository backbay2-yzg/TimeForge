"""Handler for legacy OLE2 compound binary documents (.doc, .xls, .ppt, legacy .wps/.et/.dps)."""

from __future__ import annotations

import logging
import shutil
import struct
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import olefile

from src.core.handlers.base import (
    MetadataHandler,
    make_sibling_tmp_path,
    safe_atomic_replace,
)
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
)
from src.core.win_fs import datetime_to_filetime, filetime_to_datetime

logger = logging.getLogger(__name__)

OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
OLE2_EXTS = {".doc", ".xls", ".ppt", ".dot", ".xlt", ".pot", ".wps", ".et", ".dps"}

FMTID_SUMMARY_INFO = uuid.UUID("F29F85E0-4FF9-1068-AB91-08002B27B3D9").bytes_le
FMTID_DOC_SUMMARY_INFO = uuid.UUID("D5CDD502-2E9C-101B-9397-08002B2CF9AE").bytes_le
FMTID_USER_DEFINED = uuid.UUID("D5CDD505-2E9C-101B-9397-08002B2CF9AE").bytes_le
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

    try:
        minisectorcutoff = ole.minisectorcutoff
        sector_size = ole.sector_size
        mini_sector_size = ole.mini_sector_size
        fat = ole.fat
    except AttributeError as exc:
        logger.error("Incompatible olefile internal layout while mapping OLE2 sector: %s", exc)
        raise RuntimeError(f"olefile 内部结构不兼容，无法安全映射扇区偏移: {exc}") from exc

    if stream_size < minisectorcutoff:
        try:
            minifat = getattr(ole, "minifat", None)
            if not minifat:
                loadminifat = getattr(ole, "loadminifat", None)
                if callable(loadminifat):
                    loadminifat()
                minifat = getattr(ole, "minifat", None)
            root_entry = getattr(ole, "root", None)
            root_start = getattr(root_entry, "isectStart", None) if root_entry is not None else None
        except AttributeError as exc:
            logger.error("Incompatible olefile MiniFAT layout: %s", exc)
            raise RuntimeError(f"olefile MiniFAT 结构不兼容: {exc}") from exc
        if minifat is None or root_start is None:
            raise RuntimeError("olefile 缺少 MiniFAT 或 Root 目录扇区信息，无法安全更新")

        mini_idx = stream_offset // mini_sector_size
        mini_in_off = stream_offset % mini_sector_size
        cur_mini = start_sect
        for _ in range(mini_idx):
            if cur_mini < 0 or cur_mini >= len(minifat):
                raise ValueError(f"Broken MiniFAT chain at sector {cur_mini}")
            cur_mini = minifat[cur_mini]
        if cur_mini >= olefile.MAXREGSECT:
            raise ValueError(f"Unexpected MiniFAT sentinel {cur_mini:#x}")

        root_offset = cur_mini * mini_sector_size + mini_in_off
        sect_idx = root_offset // sector_size
        in_sect_off = root_offset % sector_size
        cur_fat = root_start
        for _ in range(sect_idx):
            if cur_fat < 0 or cur_fat >= len(fat):
                raise ValueError(f"Broken Root FAT chain at sector {cur_fat}")
            cur_fat = fat[cur_fat]
        if cur_fat >= olefile.MAXREGSECT:
            raise ValueError(f"Unexpected Root FAT sentinel {cur_fat:#x}")
        return (cur_fat + 1) * sector_size + in_sect_off

    sect_idx = stream_offset // sector_size
    in_sect_off = stream_offset % sector_size
    cur_fat = start_sect
    for _ in range(sect_idx):
        if cur_fat < 0 or cur_fat >= len(fat):
            raise ValueError(f"Broken FAT chain at sector {cur_fat}")
        cur_fat = fat[cur_fat]
    if cur_fat >= olefile.MAXREGSECT:
        raise ValueError(f"Unexpected FAT sentinel {cur_fat:#x}")
    return (cur_fat + 1) * sector_size + in_sect_off


def _extract_doc_summary_filetimes(stream_bytes: bytes) -> list[tuple[str, int]]:
    """Extract non-zero VT_FILETIME properties from DocumentSummaryInformation (incl. User-Defined)."""
    results: list[tuple[str, int]] = []
    if len(stream_bytes) < 48:
        return results
    byte_order, _fmt_ver = struct.unpack_from("<HH", stream_bytes, 0)
    if byte_order != 0xFFFE:
        return results
    num_sets = struct.unpack_from("<I", stream_bytes, 24)[0]

    for s_idx in range(min(num_sets, 16)):
        pos = 28 + s_idx * 20
        if pos + 20 > len(stream_bytes):
            break
        fmtid = stream_bytes[pos : pos + 16]
        sec_offset = struct.unpack_from("<I", stream_bytes, pos + 16)[0]
        if sec_offset + 8 > len(stream_bytes):
            continue

        _sec_size, prop_count = struct.unpack_from("<II", stream_bytes, sec_offset)
        # First pass: read optional dictionary (prop_id == 0) & codepage (prop_id == 1)
        codepage = 1252
        dict_offset: Optional[int] = None
        entries: list[tuple[int, int]] = []
        for i in range(min(prop_count, 1024)):
            entry_pos = sec_offset + 8 + i * 8
            if entry_pos + 8 > len(stream_bytes):
                break
            prop_id, rel_off = struct.unpack_from("<II", stream_bytes, entry_pos)
            entries.append((prop_id, rel_off))
            prop_abs = sec_offset + rel_off
            if prop_id == 0:
                dict_offset = prop_abs
            elif prop_id == 1 and prop_abs + 6 <= len(stream_bytes):
                ptype = struct.unpack_from("<I", stream_bytes, prop_abs)[0]
                if ptype == 0x0002:  # VT_I2
                    cp_val = struct.unpack_from("<h", stream_bytes, prop_abs + 4)[0]
                    codepage = cp_val & 0xFFFF

        prop_names: dict[int, str] = {}
        if dict_offset is not None and dict_offset + 4 <= len(stream_bytes):
            num_entries = struct.unpack_from("<I", stream_bytes, dict_offset)[0]
            dpos = dict_offset + 4
            is_utf16 = codepage == 1200
            for _ in range(min(num_entries, 512)):
                if dpos + 8 > len(stream_bytes):
                    break
                pid, char_len = struct.unpack_from("<II", stream_bytes, dpos)
                dpos += 8
                byte_len = char_len * 2 if is_utf16 else char_len
                if dpos + byte_len > len(stream_bytes):
                    break
                raw_name = stream_bytes[dpos : dpos + byte_len]
                dpos += byte_len
                if is_utf16 and (byte_len % 4):
                    dpos += 4 - (byte_len % 4)
                try:
                    if is_utf16:
                        decoded = raw_name.decode("utf-16le", errors="replace").rstrip("\x00")
                    elif codepage == 65001:
                        decoded = raw_name.decode("utf-8", errors="replace").rstrip("\x00")
                    else:
                        decoded = raw_name.decode(f"cp{codepage}", errors="replace").rstrip("\x00")
                except LookupError:
                    decoded = raw_name.decode("latin1", errors="replace").rstrip("\x00")
                if decoded:
                    prop_names[pid] = decoded

        sec_prefix = "UserDefined" if fmtid == FMTID_USER_DEFINED else "DocSummary"
        for prop_id, rel_off in entries:
            if prop_id in (0, 1):
                continue
            prop_abs = sec_offset + rel_off
            if prop_abs + 12 > len(stream_bytes):
                continue
            prop_type = struct.unpack_from("<I", stream_bytes, prop_abs)[0]
            if prop_type == VT_FILETIME:
                ft_val = struct.unpack_from("<Q", stream_bytes, prop_abs + 4)[0]
                if ft_val > 0:
                    label = prop_names.get(prop_id, f"{sec_prefix}:0x{prop_id:x}")
                    results.append((label, ft_val))
    return results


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


def _ole_utc_to_local(dt: datetime) -> Optional[datetime]:
    """Convert naive UTC datetime from olefile metadata to local timezone-aware datetime."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return ensure_local_dt(dt)
    except (OSError, OverflowError, ValueError) as exc:
        logger.debug("Could not convert OLE2 datetime %r to local tz: %s", dt, exc)
        return None


class OLE2Handler(MetadataHandler):
    """Inspect and atomically patch legacy Office OLE2 SummaryInformation timestamps."""

    format_name = "Office OLE2 (旧版)"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        if path.suffix.lower() not in OLE2_EXTS:
            return False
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
                if internal_created is not None:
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
                if internal_modified is not None:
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
                if lp is not None:
                    findings.append(
                        TraceFinding(
                            layer="OLE2 元数据",
                            field="SummaryInformation: last_printed",
                            raw_value=lp.strftime("%Y-%m-%d %H:%M:%S"),
                            parsed_dt=lp,
                        )
                    )

            # Inspect \x05DocumentSummaryInformation for custom VT_FILETIME properties
            if ole.exists("\x05DocumentSummaryInformation"):
                try:
                    with ole.openstream("\x05DocumentSummaryInformation") as dst_st:
                        doc_sum_bytes = dst_st.read()
                    for prop_label, ft_val in _extract_doc_summary_filetimes(doc_sum_bytes):
                        try:
                            dt_prop = filetime_to_datetime(ft_val)
                        except Exception:
                            dt_prop = None
                        if dt_prop is not None:
                            findings.append(
                                TraceFinding(
                                    layer="OLE2 自定义属性",
                                    field=f"DocumentSummaryInformation: {prop_label}",
                                    raw_value=dt_prop.strftime("%Y-%m-%d %H:%M:%S"),
                                    parsed_dt=dt_prop,
                                    editable=False,
                                )
                            )
                except Exception as exc:
                    logger.debug(
                        "Failed to inspect DocumentSummaryInformation on %s: %s", path, exc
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
            try:
                find_fn = getattr(ole, "_find")
                direntries = getattr(ole, "direntries")
                sid = find_fn("\x05SummaryInformation")
                dirent = direntries[sid]
                start_sect = dirent.isectStart
                stream_size = dirent.size
            except (AttributeError, KeyError, IndexError, TypeError) as exc:
                logger.error("Unable to resolve OLE2 directory entry via olefile internals on %s: %s", path, exc)
                raise RuntimeError(f"无法解析 OLE2 目录项结构: {exc}") from exc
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
                # Never forge last_printed when the original property is 0 (never printed)
                if prop_id == PIDSI_LASTPRINTED and stream_off + 8 <= len(stream_bytes):
                    orig_ft = struct.unpack_from("<Q", stream_bytes, stream_off)[0]
                    if orig_ft == 0:
                        continue

                ft_bytes = struct.pack("<Q", target_map[prop_id])
                for idx, b in enumerate(ft_bytes):
                    phys_off = _stream_offset_to_physical(
                        ole, start_sect, stream_size, stream_off + idx
                    )
                    patches.append((phys_off, b))

        if not patches:
            return []

        tmp_path = make_sibling_tmp_path(path)
        try:
            shutil.copyfile(path, tmp_path)
            with open(tmp_path, "r+b") as fh:
                for phys_off, b in patches:
                    fh.seek(phys_off)
                    fh.write(bytes((b,)))
                fh.flush()
            safe_atomic_replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp OLE2 %s: %s", tmp_path, exc)

        return ["OLE2 SummaryInformation (原子二进制更新)"]
