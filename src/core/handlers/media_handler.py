"""Handler for ISO-BMFF video/audio (MP4/MOV/M4A/M4V/3GP) and MP3/FLAC/OGG audio."""

from __future__ import annotations

import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Optional

import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TDRC, TDOR, TDTG, TYER
from mutagen.mp4 import MP4
from mutagen.oggvorbis import OggVorbis

from src.core.handlers.base import MetadataHandler
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
    get_local_tz,
)

MAC_EPOCH_OFFSET = 2082844800  # Seconds between 1904-01-01 and 1970-01-01
BMFF_EXTS = {".mp4", ".mov", ".m4a", ".m4v", ".3gp"}
AUDIO_EXTS = {".mp3", ".flac", ".ogg"}
CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"udta"}
TIME_BOXES = {b"mvhd", b"tkhd", b"mdhd"}


def datetime_to_mac_ts(dt: datetime) -> int:
    """Convert datetime to seconds since Mac epoch 1904-01-01 UTC."""
    unix_ts = int(ensure_local_dt(dt).astimezone(timezone.utc).timestamp())
    return max(0, unix_ts + MAC_EPOCH_OFFSET)


def mac_ts_to_datetime(ts: int) -> Optional[datetime]:
    """Convert Mac epoch timestamp to local timezone-aware datetime."""
    if ts <= 0:
        return None
    unix_ts = ts - MAC_EPOCH_OFFSET
    try:
        return datetime.fromtimestamp(unix_ts, tz=timezone.utc).astimezone(get_local_tz())
    except (OverflowError, OSError, ValueError):
        return None


def _is_bmff(magic: bytes, ext: str) -> bool:
    if len(magic) >= 8 and magic[4:8] == b"ftyp":
        return True
    return ext in BMFF_EXTS


def _is_ascii_4cc(b: bytes) -> bool:
    return len(b) == 4 and all(32 <= c <= 126 for c in b)


def _iter_bmff_children(
    fh: BinaryIO, start: int, end: int
) -> list[tuple[bytes, int, int, int]]:
    """Return list of (box_type, box_start, payload_start, box_end) inside [start, end)."""
    children: list[tuple[bytes, int, int, int]] = []
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr)
        header_len = 8
        if size == 1:
            ext_hdr = fh.read(8)
            if len(ext_hdr) < 8:
                break
            box_size = struct.unpack(">Q", ext_hdr)[0]
            header_len = 16
        elif size == 0:
            box_size = end - pos
        else:
            box_size = size

        if box_size < header_len:
            break
        box_end = pos + box_size
        if box_end > end:
            break
        children.append((btype, pos, pos + header_len, box_end))
        pos = box_end
    return children


def _walk_time_boxes(
    fh: BinaryIO, start: int, end: int, path_prefix: str = ""
) -> list[tuple[str, int, int, int, int]]:
    """Return list of (box_path, version, ctime_offset, mtime_offset, width_bytes)."""
    found: list[tuple[str, int, int, int, int]] = []
    for btype, _bstart, pstart, bend in _iter_bmff_children(fh, start, end):
        label = btype.decode("latin1", errors="replace")
        full_name = f"{path_prefix}/{label}" if path_prefix else label

        if btype in TIME_BOXES:
            fh.seek(pstart)
            ver_byte = fh.read(1)
            if not ver_byte:
                continue
            ver = ver_byte[0]
            if ver == 0 and (pstart + 12) <= bend:
                found.append((full_name, 0, pstart + 4, pstart + 8, 4))
            elif ver == 1 and (pstart + 20) <= bend:
                found.append((full_name, 1, pstart + 4, pstart + 12, 8))
        elif btype in CONTAINER_BOXES:
            found.extend(_walk_time_boxes(fh, pstart, bend, full_name))
        elif btype == b"meta":
            # Detect whether 'meta' is an ISO FullBox (4-byte version+flags) or QuickTime container
            sub_start = pstart
            if pstart + 12 <= bend:
                fh.seek(pstart + 4)
                probe = fh.read(8)
                if len(probe) == 8 and _is_ascii_4cc(probe[4:8]):
                    sub_start = pstart + 4
            found.extend(_walk_time_boxes(fh, sub_start, bend, full_name))
    return found


class MediaHandler(MetadataHandler):
    """Inspect and modify MP4/MOV/M4A box timestamps and MP3/FLAC/OGG date tags."""

    format_name = "音视频媒体"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        ext = path.suffix.lower()
        return _is_bmff(magic, ext) or ext in AUDIO_EXTS

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        ic: Optional[datetime] = None
        im: Optional[datetime] = None

        with open(path, "rb") as fh:
            magic = fh.read(16)
            fh.seek(0, 2)
            file_size = fh.tell()

        ext = path.suffix.lower()
        if _is_bmff(magic, ext):
            with open(path, "rb") as fh:
                boxes = _walk_time_boxes(fh, 0, file_size)
                for box_path, _ver, c_off, m_off, width in boxes:
                    fmt = ">I" if width == 4 else ">Q"
                    fh.seek(c_off)
                    c_raw = struct.unpack(fmt, fh.read(width))[0]
                    fh.seek(m_off)
                    m_raw = struct.unpack(fmt, fh.read(width))[0]
                    c_dt = mac_ts_to_datetime(c_raw)
                    m_dt = mac_ts_to_datetime(m_raw)
                    if box_path.endswith("mvhd"):
                        if c_dt is not None:
                            ic = c_dt
                        if m_dt is not None:
                            im = m_dt
                    elif ic is None and c_dt is not None:
                        ic = c_dt
                    elif im is None and m_dt is not None:
                        im = m_dt

                    findings.append(
                        TraceFinding(
                            layer="MP4/MOV 原子头",
                            field=f"{box_path} creation_time",
                            raw_value=c_dt.strftime("%Y-%m-%d %H:%M:%S") if c_dt else "0",
                            parsed_dt=c_dt,
                        )
                    )
                    findings.append(
                        TraceFinding(
                            layer="MP4/MOV 原子头",
                            field=f"{box_path} modification_time",
                            raw_value=m_dt.strftime("%Y-%m-%d %H:%M:%S") if m_dt else "0",
                            parsed_dt=m_dt,
                        )
                    )
            try:
                mp4 = MP4(path)
                if mp4.tags and "\xa9day" in mp4.tags:
                    for val in mp4.tags["\xa9day"]:
                        findings.append(
                            TraceFinding("MP4 元数据标签", "©day", str(val), None)
                        )
            except Exception:
                pass
            return (ic, im, findings, 0)

        # Audio formats via mutagen
        try:
            if ext == ".mp3":
                audio = mutagen.File(path)
                if audio is not None and audio.tags is not None:
                    for key in ("TDRC", "TDOR", "TDTG", "TYER"):
                        if key in audio.tags:
                            raw_s = str(audio.tags[key])
                            dt_parsed = _try_parse_tag_dt(raw_s)
                            if ic is None and dt_parsed is not None:
                                ic = dt_parsed
                            findings.append(TraceFinding("MP3 ID3 标签", key, raw_s, dt_parsed))
            elif ext == ".flac":
                audio = FLAC(path)
                for key in ("date", "creation_time", "originaldate"):
                    if key in audio:
                        raw_s = str(audio[key][0])
                        dt_parsed = _try_parse_tag_dt(raw_s)
                        if ic is None and dt_parsed is not None:
                            ic = dt_parsed
                        findings.append(TraceFinding("FLAC Vorbis 标签", key, raw_s, dt_parsed))
            elif ext == ".ogg":
                audio = OggVorbis(path)
                for key in ("date", "creation_time", "originaldate"):
                    if key in audio:
                        raw_s = str(audio[key][0])
                        dt_parsed = _try_parse_tag_dt(raw_s)
                        if ic is None and dt_parsed is not None:
                            ic = dt_parsed
                        findings.append(TraceFinding("OGG Vorbis 标签", key, raw_s, dt_parsed))
        except Exception:
            pass

        if ic is not None and im is None:
            im = ic
        return (ic, im, findings, 0)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        updated_layers: list[str] = []
        with open(path, "rb") as fh:
            magic = fh.read(16)
        ext = path.suffix.lower()

        if _is_bmff(magic, ext):
            # 1) Update ©day tag via mutagen FIRST (if tag exists) so box patcher runs AFTER save()
            try:
                mp4 = MP4(path)
                if mp4.tags is not None and "\xa9day" in mp4.tags:
                    mp4.tags["\xa9day"] = [target.created.strftime("%Y-%m-%dT%H:%M:%SZ")]
                    mp4.save()
                    updated_layers.append("MP4 ©day 标签")
            except Exception:
                pass

            # 2) Patch mvhd / tkhd / mdhd creation_time & modification_time directly in-place
            c_mac = datetime_to_mac_ts(target.created)
            m_mac = datetime_to_mac_ts(target.modified)
            with open(path, "r+b") as fh:
                fh.seek(0, 2)
                file_size = fh.tell()
                boxes = _walk_time_boxes(fh, 0, file_size)
                for _box_path, ver, c_off, m_off, width in boxes:
                    if width == 4:
                        c_val = min(0xFFFFFFFF, c_mac)
                        m_val = min(0xFFFFFFFF, m_mac)
                        fmt = ">I"
                    else:
                        c_val = c_mac
                        m_val = m_mac
                        fmt = ">Q"
                    fh.seek(c_off)
                    fh.write(struct.pack(fmt, c_val))
                    fh.seek(m_off)
                    fh.write(struct.pack(fmt, m_val))
                fh.flush()
            if boxes:
                updated_layers.append(f"MP4/MOV 原子头 ({len(boxes)} 个 Box 原地修改)")
            return updated_layers

        # Audio formats
        if ext == ".mp3":
            try:
                try:
                    tags = ID3(path)
                except Exception:
                    tags = ID3()
                iso_c = target.created.strftime("%Y-%m-%d %H:%M:%S")
                tags["TDRC"] = TDRC(encoding=3, text=iso_c)
                if "TDOR" in tags:
                    tags["TDOR"] = TDOR(encoding=3, text=target.created.strftime("%Y-%m-%d"))
                if "TDTG" in tags:
                    tags["TDTG"] = TDTG(encoding=3, text=target.modified.strftime("%Y-%m-%d %H:%M:%S"))
                if "TYER" in tags:
                    tags["TYER"] = TYER(encoding=3, text=str(target.created.year))
                tags.save(path)
                updated_layers.append("MP3 ID3v2 日期标签")
            except Exception as exc:
                raise RuntimeError(f"修改 MP3 标签失败: {exc}") from exc
        elif ext == ".flac":
            audio = FLAC(path)
            audio["date"] = target.created.strftime("%Y-%m-%d")
            if "creation_time" in audio:
                audio["creation_time"] = target.created.strftime("%Y-%m-%dT%H:%M:%S")
            if "originaldate" in audio:
                audio["originaldate"] = target.created.strftime("%Y-%m-%d")
            audio.save()
            updated_layers.append("FLAC Vorbis 日期标签")
        elif ext == ".ogg":
            audio = OggVorbis(path)
            audio["date"] = target.created.strftime("%Y-%m-%d")
            if "creation_time" in audio:
                audio["creation_time"] = target.created.strftime("%Y-%m-%dT%H:%M:%S")
            if "originaldate" in audio:
                audio["originaldate"] = target.created.strftime("%Y-%m-%d")
            audio.save()
            updated_layers.append("OGG Vorbis 日期标签")

        return updated_layers


def _try_parse_tag_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip()
    if not txt:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y"):
        try:
            return ensure_local_dt(datetime.strptime(txt[:19], fmt))
        except ValueError:
            continue
    return None
