"""Handler for ISO-BMFF video/audio (MP4/MOV/M4A/M4V/3GP) and MP3/FLAC/OGG audio."""

from __future__ import annotations

import logging
import shutil
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Optional

import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError, TDRC, TDOR, TDTG, TYER
from mutagen.mp4 import MP4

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
    get_local_tz,
)

logger = logging.getLogger(__name__)

MAC_EPOCH_OFFSET = 2082844800  # Seconds between 1904-01-01 and 1970-01-01
BMFF_EXTS = {".mp4", ".mov", ".m4a", ".m4v", ".3gp"}
AUDIO_EXTS = {".mp3", ".flac", ".ogg"}
CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"udta"}
TIME_BOXES = {b"mvhd", b"tkhd", b"mdhd"}

# Image / RAW BMFF brands that share the 'ftyp' box header but are NOT video/audio media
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
_MEDIA_BMFF_BRANDS = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"mp71",
        b"avc1",
        b"M4A ",
        b"M4V ",
        b"M4B ",
        b"M4P ",
        b"qt  ",
        b"3gp4",
        b"3gp5",
        b"3gp6",
        b"3gp7",
        b"3g2a",
        b"f4v ",
        b"dash",
        b"MSNV",
    }
)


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
    if len(magic) >= 12 and magic[4:8] == b"ftyp":
        major = magic[8:12]
        if major in _NON_MEDIA_BMFF_BRANDS:
            return False
        if major in _MEDIA_BMFF_BRANDS or ext in BMFF_EXTS:
            return True
        # Inspect compatible brands if present in header buffer
        pos = 16
        while pos + 4 <= len(magic):
            brand = magic[pos : pos + 4]
            if brand in _MEDIA_BMFF_BRANDS:
                return True
            pos += 4
        return False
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
    """Inspect and atomically modify MP4/MOV/M4A box timestamps and MP3/FLAC/OGG date tags."""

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
            magic = fh.read(32)
            fh.seek(0, 2)
            file_size = fh.tell()

            ext = path.suffix.lower()
            if _is_bmff(magic, ext):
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
                    else:
                        if ic is None and c_dt is not None:
                            ic = c_dt
                        if im is None and m_dt is not None:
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

        if _is_bmff(magic, ext):
            try:
                mp4 = MP4(path)
                if mp4.tags and "\xa9day" in mp4.tags:
                    for val in mp4.tags["\xa9day"]:
                        s_val = str(val)
                        parsed_day = _try_parse_tag_dt(s_val)
                        if ic is None and parsed_day is not None:
                            ic = parsed_day
                        findings.append(
                            TraceFinding("MP4 元数据标签", "©day", s_val, parsed_day)
                        )
            except Exception as exc:
                logger.debug("Could not read MP4 tags via mutagen on %s: %s", path, exc)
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
                audio = mutagen.File(path)
                if audio is not None and audio.tags is not None:
                    for key in ("date", "creation_time", "originaldate"):
                        if key in audio.tags:
                            vals = audio.tags[key]
                            raw_s = str(vals[0] if isinstance(vals, (list, tuple)) and vals else vals)
                            dt_parsed = _try_parse_tag_dt(raw_s)
                            if ic is None and dt_parsed is not None:
                                ic = dt_parsed
                            findings.append(TraceFinding("OGG Vorbis/Opus 标签", key, raw_s, dt_parsed))
        except Exception as exc:
            logger.debug("Could not inspect audio tags on %s: %s", path, exc)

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
            magic = fh.read(32)
        ext = path.suffix.lower()

        tmp_path = make_sibling_tmp_path(path)
        try:
            shutil.copyfile(path, tmp_path)

            if _is_bmff(magic, ext):
                # 1) Update ©day tag via mutagen FIRST (if tag exists) so box patcher runs AFTER save()
                mp4: Optional[MP4] = None
                try:
                    mp4 = MP4(tmp_path)
                except mutagen.MutagenError as exc:
                    logger.debug("Mutagen could not open BMFF %s for ©day tags: %s", path, exc)
                    mp4 = None

                if mp4 is not None and mp4.tags is not None and "\xa9day" in mp4.tags:
                    mp4.tags["\xa9day"] = [target.created_utc.strftime("%Y-%m-%dT%H:%M:%SZ")]
                    mp4.save()
                    updated_layers.append("MP4 ©day 标签")

                # 2) Patch mvhd / tkhd / mdhd creation_time & modification_time on temp copy
                raw_c_mac = int(ensure_local_dt(target.created).astimezone(timezone.utc).timestamp()) + MAC_EPOCH_OFFSET
                raw_m_mac = int(ensure_local_dt(target.modified).astimezone(timezone.utc).timestamp()) + MAC_EPOCH_OFFSET
                if raw_c_mac < 0 or raw_m_mac < 0:
                    logger.warning(
                        "MP4/MOV target timestamp on %s predates Mac epoch 1904-01-01; clamping to 0",
                        path,
                    )
                c_mac = max(0, raw_c_mac)
                m_mac = max(0, raw_m_mac)
                with open(tmp_path, "r+b") as fh:
                    fh.seek(0, 2)
                    file_size = fh.tell()
                    boxes = _walk_time_boxes(fh, 0, file_size)
                    warned_u32_overflow = False
                    for box_path, _ver, c_off, m_off, width in boxes:
                        if width == 4:
                            if (c_mac > 0xFFFFFFFF or m_mac > 0xFFFFFFFF) and not warned_u32_overflow:
                                logger.warning(
                                    "MP4/MOV 32-bit v0 box (%s) on %s cannot store dates after 2040-02-06; clamping to 0xFFFFFFFF",
                                    box_path,
                                    path,
                                )
                                warned_u32_overflow = True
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
                    updated_layers.append(f"MP4/MOV 原子头 ({len(boxes)} 个 Box 原子更新)")

                if updated_layers:
                    safe_atomic_replace(tmp_path, path)
                return updated_layers

            # Audio formats
            if ext == ".mp3":
                try:
                    try:
                        tags = ID3(tmp_path)
                    except ID3NoHeaderError:
                        tags = ID3()
                    iso_c = target.created.strftime("%Y-%m-%d %H:%M:%S")
                    tags["TDRC"] = TDRC(encoding=3, text=iso_c)
                    if "TDOR" in tags:
                        tags["TDOR"] = TDOR(encoding=3, text=target.created.strftime("%Y-%m-%d"))
                    if "TDTG" in tags:
                        tags["TDTG"] = TDTG(
                            encoding=3, text=target.modified.strftime("%Y-%m-%d %H:%M:%S")
                        )
                    if "TYER" in tags:
                        tags["TYER"] = TYER(encoding=3, text=str(target.created.year))
                    tags.save(tmp_path)
                    updated_layers.append("MP3 ID3v2 日期标签")
                except Exception as exc:
                    raise RuntimeError(f"修改 MP3 标签失败: {exc}") from exc
            elif ext == ".flac":
                audio = FLAC(tmp_path)
                audio["date"] = target.created.strftime("%Y-%m-%d")
                if "creation_time" in audio:
                    audio["creation_time"] = target.created.strftime("%Y-%m-%dT%H:%M:%S")
                if "originaldate" in audio:
                    audio["originaldate"] = target.created.strftime("%Y-%m-%d")
                audio.save()
                updated_layers.append("FLAC Vorbis 日期标签")
            elif ext == ".ogg":
                audio = mutagen.File(tmp_path)
                if audio is None:
                    raise RuntimeError(f"无法识别的 OGG 音频编码格式: {path.name}")
                if audio.tags is None:
                    audio.add_tags()
                assert audio.tags is not None
                audio.tags["date"] = [target.created.strftime("%Y-%m-%d")]
                if "creation_time" in audio.tags:
                    audio.tags["creation_time"] = [target.created.strftime("%Y-%m-%dT%H:%M:%S")]
                if "originaldate" in audio.tags:
                    audio.tags["originaldate"] = [target.created.strftime("%Y-%m-%d")]
                audio.save()
                updated_layers.append("OGG Vorbis/Opus 日期标签")

            if updated_layers:
                safe_atomic_replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp media file %s: %s", tmp_path, exc)

        return updated_layers


def _try_parse_tag_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
        return ensure_local_dt(dt)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y"):
        try:
            return ensure_local_dt(datetime.strptime(txt[:19], fmt))
        except ValueError:
            continue
    return None
