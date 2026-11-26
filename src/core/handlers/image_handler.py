"""Lossless metadata handler for JPEG, PNG, TIFF, and WebP images."""

from __future__ import annotations

import logging
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import piexif
from lxml import etree
from PIL import Image, TiffImagePlugin

from src.core.handlers.base import (
    MetadataHandler,
    make_sibling_tmp_path,
    safe_atomic_replace,
)
from src.core.handlers.xmp_utils import (
    NS_DC,
    NS_EXIF_XMP,
    NS_IPTC_CORE,
    NS_PHOTOSHOP,
    NS_RDF,
    NS_TIFF_XMP,
    NS_XMP,
    format_xmp_iso,
    make_safe_xml_parser,
    parse_xmp_iso,
    update_xmp_packet_bytes,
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

JPEG_MAGIC = b"\xff\xd8\xff"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TIFF_MAGICS = (b"II*\x00", b"MM\x00*")
XMP_APP1_PREFIX = b"http://ns.adobe.com/xap/1.0/\x00"
_MAX_JPEG_APP1_PAYLOAD = 0xFFFF - 2  # 65533 bytes

# TIFF tags whose values are absolute file offsets or strip/tile layout that Pillow recalculates
_TIFF_SKIP_TAGS = frozenset(
    {
        273,    # StripOffsets
        278,    # RowsPerStrip
        279,    # StripByteCounts
        322,    # TileWidth
        323,    # TileLength
        324,    # TileOffsets
        325,    # TileByteCounts
        330,    # SubIFDs (absolute offsets!)
        34665,  # ExifIFD (absolute offset)
        34853,  # GPSInfo (absolute offset!)
        40965,  # InteropIFD (absolute offset!)
    }
)


def _parse_exif_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip().strip("\x00")
    if not txt:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
        try:
            return ensure_local_dt(datetime.strptime(txt[:19], fmt))
        except ValueError:
            continue
    return parse_xmp_iso(txt)


def _format_exif_dt(dt: datetime) -> bytes:
    return ensure_local_dt(dt).strftime("%Y:%m:%d %H:%M:%S").encode("ascii")


def _format_offset_str(dt: datetime) -> bytes:
    local_dt = ensure_local_dt(dt)
    s = local_dt.strftime("%z")
    if len(s) == 5:
        return f"{s[:3]}:{s[3:]}".encode("ascii")
    return b"+00:00"


def _sanitize_exif_for_dump(exif_dict: dict) -> dict:
    """Fix common piexif dump incompatibilities on real-world camera EXIF dicts."""
    exif_ifd = exif_dict.get("Exif")
    if isinstance(exif_ifd, dict):
        # SceneType (41729) and FileSource (41728) are sometimes parsed as int instead of bytes
        for tag in (41728, 41729):
            if tag in exif_ifd and isinstance(exif_ifd[tag], int):
                exif_ifd[tag] = bytes((exif_ifd[tag],))
    return exif_dict


def _parse_gps_date_utc(date_raw: str, time_val: object = None) -> Optional[datetime]:
    """Parse EXIF GPSDateStamp (UTC) + optional GPSTimeStamp into local timezone-aware datetime."""
    txt = (date_raw or "").strip().strip("\x00")
    if not txt:
        return None
    base_dt: Optional[datetime] = None
    for fmt in ("%Y:%m:%d", "%Y-%m-%d"):
        try:
            base_dt = datetime.strptime(txt[:10], fmt)
            break
        except ValueError:
            continue
    if base_dt is None:
        return _parse_exif_dt(txt)

    h, mi, s = 0, 0, 0
    if isinstance(time_val, (tuple, list)) and len(time_val) == 3:
        try:
            vals = []
            for item in time_val:
                if isinstance(item, (tuple, list)) and len(item) == 2 and item[1]:
                    vals.append(int(round(item[0] / item[1])))
                else:
                    vals.append(int(item))
            if 0 <= vals[0] <= 23 and 0 <= vals[1] <= 59 and 0 <= vals[2] <= 59:
                h, mi, s = vals[0], vals[1], vals[2]
        except Exception:
            pass
    try:
        return datetime(
            base_dt.year, base_dt.month, base_dt.day, h, mi, s, tzinfo=timezone.utc
        ).astimezone(get_local_tz())
    except ValueError:
        return None


def _extract_exif_findings(
    exif_dict: dict, findings: list[TraceFinding]
) -> tuple[Optional[datetime], Optional[datetime]]:
    ic: Optional[datetime] = None
    im: Optional[datetime] = None

    zeroth = exif_dict.get("0th", {})
    exif_ifd = exif_dict.get("Exif", {})
    gps_ifd = exif_dict.get("GPS", {})
    first_ifd = exif_dict.get("1st", {})

    if piexif.ImageIFD.DateTime in zeroth:
        raw = zeroth[piexif.ImageIFD.DateTime]
        s = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
        dt = _parse_exif_dt(s)
        im = dt
        findings.append(TraceFinding("图片 EXIF", "0th:DateTime", s, dt))

    for tag_id, label in (
        (piexif.ExifIFD.DateTimeOriginal, "Exif:DateTimeOriginal"),
        (piexif.ExifIFD.DateTimeDigitized, "Exif:DateTimeDigitized"),
    ):
        if tag_id in exif_ifd:
            raw = exif_ifd[tag_id]
            s = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
            dt = _parse_exif_dt(s)
            if tag_id == piexif.ExifIFD.DateTimeOriginal and ic is None:
                ic = dt
            elif ic is None:
                ic = dt
            findings.append(TraceFinding("图片 EXIF", label, s, dt))

    if piexif.GPSIFD.GPSDateStamp in gps_ifd:
        raw = gps_ifd[piexif.GPSIFD.GPSDateStamp]
        s = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
        gps_dt = _parse_gps_date_utc(s, gps_ifd.get(piexif.GPSIFD.GPSTimeStamp))
        findings.append(TraceFinding("图片 EXIF GPS", "GPS:GPSDateStamp", s, gps_dt))

    if isinstance(first_ifd, dict) and piexif.ImageIFD.DateTime in first_ifd:
        raw = first_ifd[piexif.ImageIFD.DateTime]
        s = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
        findings.append(TraceFinding("图片 EXIF 缩略图", "1st:DateTime", s, _parse_exif_dt(s)))

    return (ic, im)


def _patch_exif_dict(
    exif_dict: dict, target: TimestampSet, max_bytes: Optional[int] = None
) -> bytes:
    zeroth = exif_dict.setdefault("0th", {})
    exif_ifd = exif_dict.setdefault("Exif", {})
    gps_ifd = exif_dict.setdefault("GPS", {})
    first_ifd = exif_dict.get("1st")

    zeroth[piexif.ImageIFD.DateTime] = _format_exif_dt(target.modified)
    exif_ifd[piexif.ExifIFD.DateTimeOriginal] = _format_exif_dt(target.created)
    exif_ifd[piexif.ExifIFD.DateTimeDigitized] = _format_exif_dt(target.created)
    if isinstance(first_ifd, dict) and piexif.ImageIFD.DateTime in first_ifd:
        first_ifd[piexif.ImageIFD.DateTime] = _format_exif_dt(target.modified)

    # Sync OffsetTime tags if already present
    if 36880 in exif_ifd:  # OffsetTime
        exif_ifd[36880] = _format_offset_str(target.modified)
    if 36881 in exif_ifd:  # OffsetTimeOriginal
        exif_ifd[36881] = _format_offset_str(target.created)
    if 36882 in exif_ifd:  # OffsetTimeDigitized
        exif_ifd[36882] = _format_offset_str(target.created)

    if piexif.GPSIFD.GPSDateStamp in gps_ifd:
        utc_c = target.created_utc
        gps_ifd[piexif.GPSIFD.GPSDateStamp] = utc_c.strftime("%Y:%m:%d").encode("ascii")
        if piexif.GPSIFD.GPSTimeStamp in gps_ifd:
            gps_ifd[piexif.GPSIFD.GPSTimeStamp] = (
                (utc_c.hour, 1),
                (utc_c.minute, 1),
                (utc_c.second, 1),
            )

    _sanitize_exif_for_dump(exif_dict)
    try:
        dumped = piexif.dump(exif_dict)
    except Exception as exc:
        logger.debug("piexif.dump failed with thumbnail/1st IFD; retrying without thumbnail: %s", exc)
        exif_dict.pop("thumbnail", None)
        exif_dict.pop("1st", None)
        dumped = piexif.dump(exif_dict)

    if max_bytes is not None and len(dumped) > max_bytes:
        logger.warning(
            "EXIF payload (%d bytes) exceeds JPEG APP1 limit (%d); stripping embedded thumbnail",
            len(dumped),
            max_bytes,
        )
        exif_dict.pop("thumbnail", None)
        exif_dict.pop("1st", None)
        dumped = piexif.dump(exif_dict)
        if len(dumped) > max_bytes:
            raise ValueError(
                f"JPEG EXIF 数据大小 ({len(dumped)} 字节) 超过 APP1 64KB 限制，无法安全写入"
            )
    return dumped


def _inspect_xmp_bytes(
    xmp_bytes: bytes, findings: list[TraceFinding]
) -> tuple[Optional[datetime], Optional[datetime]]:
    ic: Optional[datetime] = None
    im: Optional[datetime] = None
    if not xmp_bytes or not xmp_bytes.strip():
        return (None, None)
    parser = make_safe_xml_parser(recover=True)
    root = etree.fromstring(xmp_bytes, parser=parser)
    if root is None:
        return (None, None)

    checks = [
        (NS_XMP, "CreateDate", "xmp:CreateDate"),
        (NS_XMP, "ModifyDate", "xmp:ModifyDate"),
        (NS_XMP, "MetadataDate", "xmp:MetadataDate"),
        (NS_PHOTOSHOP, "DateCreated", "photoshop:DateCreated"),
        (NS_EXIF_XMP, "DateTimeOriginal", "exif:DateTimeOriginal"),
        (NS_EXIF_XMP, "DateTimeDigitized", "exif:DateTimeDigitized"),
        (NS_TIFF_XMP, "DateTime", "tiff:DateTime"),
        (NS_IPTC_CORE, "DateCreated", "Iptc4xmpCore:DateCreated"),
    ]
    dc_date_q = f"{{{NS_DC}}}date"
    rdf_li_q = f"{{{NS_RDF}}}li"

    for desc in root.findall(f".//{{{NS_RDF}}}Description"):
        for ns, tag, label in checks:
            qn = f"{{{ns}}}{tag}"
            vals: list[str] = []
            if qn in desc.attrib and desc.attrib[qn].strip():
                vals.append(desc.attrib[qn].strip())
            for el in desc.findall(qn):
                if (el.text or "").strip():
                    vals.append(el.text.strip())
            for v in vals:
                dt = _parse_exif_dt(v)
                if (
                    label
                    in (
                        "xmp:CreateDate",
                        "photoshop:DateCreated",
                        "exif:DateTimeOriginal",
                        "exif:DateTimeDigitized",
                        "Iptc4xmpCore:DateCreated",
                    )
                    and ic is None
                ):
                    ic = dt
                if label in ("xmp:ModifyDate", "tiff:DateTime") and im is None:
                    im = dt
                findings.append(TraceFinding("图片 XMP", label, v, dt))

        # Inspect dc:date (attribute, direct text, or rdf:Seq/rdf:Bag -> rdf:li)
        dc_vals: list[str] = []
        if dc_date_q in desc.attrib and desc.attrib[dc_date_q].strip():
            dc_vals.append(desc.attrib[dc_date_q].strip())
        for dc_el in desc.findall(dc_date_q):
            li_nodes = dc_el.findall(f".//{rdf_li_q}")
            if li_nodes:
                for li in li_nodes:
                    if (li.text or "").strip():
                        dc_vals.append(li.text.strip())
            elif (dc_el.text or "").strip():
                dc_vals.append(dc_el.text.strip())
        for v in dc_vals:
            dt = _parse_exif_dt(v)
            if ic is None:
                ic = dt
            findings.append(TraceFinding("图片 XMP", "dc:date", v, dt))
    return (ic, im)


def _update_image_xmp_bytes(
    raw_xmp: bytes, target: TimestampSet, clean_history: bool
) -> bytes:
    """Update image XMP packet (incl. exif/tiff/Iptc4xmpCore/dc:date) in a single pass."""
    return update_xmp_packet_bytes(
        raw_xmp,
        target=target,
        clean_history=clean_history,
    )


def _has_jpeg_exif_segment(jpeg_bytes: bytes) -> bool:
    """Return True if the JPEG already contains an APP1 Exif segment."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        return False
    pos = 2
    n = len(jpeg_bytes)
    while pos < n:
        if jpeg_bytes[pos] != 0xFF:
            break
        while pos < n and jpeg_bytes[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = jpeg_bytes[pos]
        pos += 1
        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            if marker == 0xD9:
                break
            continue
        if marker == 0xDA or pos + 2 > n:
            break
        seg_len = struct.unpack_from(">H", jpeg_bytes, pos)[0]
        seg_end = pos + seg_len
        if seg_len < 2 or seg_end > n:
            break
        payload = jpeg_bytes[pos + 2 : seg_end]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            return True
        pos = seg_end
    return False


def _patch_jpeg_segments(
    jpeg_bytes: bytes,
    exif_bytes: Optional[bytes],
    target: TimestampSet,
    clean_history: bool,
) -> tuple[bytes, bool]:
    """Losslessly replace EXIF segments (or preserve them if exif_bytes is None) and patch XMP."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes, False

    new_exif_seg: Optional[bytes] = None
    if exif_bytes is not None:
        if len(exif_bytes) > _MAX_JPEG_APP1_PAYLOAD:
            raise ValueError(
                f"JPEG EXIF 数据大小 ({len(exif_bytes)} 字节) 超过 APP1 64KB 限制"
            )
        new_exif_seg = (
            b"\xff\xe1" + struct.pack(">H", len(exif_bytes) + 2) + exif_bytes
        )

    pre_scan_parts: list[bytes] = []
    tail_parts = b""
    pos = 2
    n = len(jpeg_bytes)
    xmp_changed = False
    exif_inserted = new_exif_seg is None

    while pos < n:
        if jpeg_bytes[pos] != 0xFF:
            tail_parts = jpeg_bytes[pos:]
            break
        marker_start = pos
        while pos < n and jpeg_bytes[pos] == 0xFF:
            pos += 1
        if pos >= n:
            tail_parts = jpeg_bytes[marker_start:]
            break
        marker = jpeg_bytes[pos]
        pos += 1

        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            pre_scan_parts.append(jpeg_bytes[marker_start:pos])
            if marker == 0xD9:
                tail_parts = jpeg_bytes[pos:]
                break
            continue

        if marker == 0xDA:
            if not exif_inserted and new_exif_seg is not None:
                pre_scan_parts.append(new_exif_seg)
                exif_inserted = True
            tail_parts = jpeg_bytes[marker_start:]
            break

        if pos + 2 > n:
            tail_parts = jpeg_bytes[marker_start:]
            break
        seg_len = struct.unpack_from(">H", jpeg_bytes, pos)[0]
        seg_end = pos + seg_len
        if seg_len < 2 or seg_end > n:
            tail_parts = jpeg_bytes[marker_start:]
            break

        payload = jpeg_bytes[pos + 2 : seg_end]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            if new_exif_seg is None:
                # Preserve original EXIF segment untouched when piexif could not parse it
                pre_scan_parts.append(jpeg_bytes[marker_start:seg_end])
            else:
                # Replace first EXIF segment in place; drop any duplicate older EXIF segments
                if not exif_inserted:
                    pre_scan_parts.append(new_exif_seg)
                    exif_inserted = True
            pos = seg_end
            continue

        if marker == 0xE1 and payload.startswith(XMP_APP1_PREFIX):
            xmp_raw = payload[len(XMP_APP1_PREFIX) :]
            new_xmp = _update_image_xmp_bytes(xmp_raw, target, clean_history=clean_history)
            new_payload = XMP_APP1_PREFIX + new_xmp
            if len(new_payload) <= _MAX_JPEG_APP1_PAYLOAD:
                seg_bytes = (
                    b"\xff\xe1" + struct.pack(">H", len(new_payload) + 2) + new_payload
                )
                pre_scan_parts.append(seg_bytes)
                xmp_changed = True
                pos = seg_end
                continue
            logger.warning(
                "Updated JPEG XMP (%d bytes) exceeds APP1 64KB limit; keeping original XMP segment",
                len(new_payload),
            )

        pre_scan_parts.append(jpeg_bytes[marker_start:seg_end])
        # Insert new EXIF right after APP0 JFIF if present and not yet inserted
        if marker == 0xE0 and not exif_inserted and new_exif_seg is not None:
            pre_scan_parts.append(new_exif_seg)
            exif_inserted = True
        pos = seg_end

    if not exif_inserted and new_exif_seg is not None:
        pre_scan_parts.insert(0, new_exif_seg)

    return b"\xff\xd8" + b"".join(pre_scan_parts) + tail_parts, xmp_changed


def _extract_jpeg_xmp_segments(jpeg_bytes: bytes) -> list[bytes]:
    results: list[bytes] = []
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        return results
    pos = 2
    n = len(jpeg_bytes)
    while pos < n:
        if jpeg_bytes[pos] != 0xFF:
            break
        while pos < n and jpeg_bytes[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = jpeg_bytes[pos]
        pos += 1
        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            if marker == 0xD9:
                break
            continue
        if marker == 0xDA or pos + 2 > n:
            break
        seg_len = struct.unpack_from(">H", jpeg_bytes, pos)[0]
        seg_end = pos + seg_len
        if seg_len < 2 or seg_end > n:
            break
        payload = jpeg_bytes[pos + 2 : seg_end]
        if marker == 0xE1 and payload.startswith(XMP_APP1_PREFIX):
            results.append(payload[len(XMP_APP1_PREFIX) :])
        pos = seg_end
    return results


def _iter_png_chunks(data: bytes, strict: bool = False) -> list[tuple[bytes, bytes]]:
    if not data.startswith(PNG_MAGIC):
        raise ValueError("Invalid PNG header")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 8
    n = len(data)
    saw_iend = False
    while pos < n:
        if pos + 12 > n:
            if strict:
                raise ValueError("PNG 文件数据块不完整或已截断")
            break
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > n:
            if strict:
                raise ValueError("PNG 文件数据块长度越界或已截断")
            break
        cdata = data[cdata_start:cdata_end]
        if strict:
            stored_crc = struct.unpack_from(">I", data, cdata_end)[0]
            calc_crc = zlib.crc32(cdata, zlib.crc32(ctype)) & 0xFFFFFFFF
            if stored_crc != calc_crc:
                raise ValueError(
                    f"PNG 块 {ctype.decode('latin1', errors='replace')} CRC 校验失败，文件可能已损坏"
                )
        chunks.append((ctype, cdata))
        pos = cdata_end + 4
        if ctype == b"IEND":
            saw_iend = True
            break
    if strict and not saw_iend:
        raise ValueError("PNG 文件缺少 IEND 结束块，文件可能已截断")
    return chunks


def _pack_png(chunks: list[tuple[bytes, bytes]]) -> bytes:
    out = bytearray(PNG_MAGIC)
    for ctype, cdata in chunks:
        out.extend(struct.pack(">I", len(cdata)))
        out.extend(ctype)
        out.extend(cdata)
        crc = zlib.crc32(ctype)
        crc = zlib.crc32(cdata, crc) & 0xFFFFFFFF
        out.extend(struct.pack(">I", crc))
    return bytes(out)


def _parse_png_itxt(
    cdata: bytes,
) -> Optional[tuple[bytes, str, int, int, bytes, bytes, bytes]]:
    """Parse PNG iTXt chunk strictly per PNG spec (supports both uncompressed and zlib-compressed)."""
    nul1 = cdata.find(b"\x00")
    if nul1 < 0 or nul1 + 3 > len(cdata):
        return None
    keyword_b = cdata[:nul1]
    keyword = keyword_b.decode("latin1", errors="replace")
    comp_flag = cdata[nul1 + 1]
    comp_method = cdata[nul1 + 2]
    rest = cdata[nul1 + 3 :]

    nul2 = rest.find(b"\x00")
    if nul2 < 0:
        return None
    lang_tag = rest[:nul2]
    rest2 = rest[nul2 + 1 :]

    nul3 = rest2.find(b"\x00")
    if nul3 < 0:
        return None
    trans_kw = rest2[:nul3]
    raw_text = rest2[nul3 + 1 :]

    if comp_flag == 1:
        if comp_method != 0:
            return None
        try:
            text_bytes = zlib.decompress(raw_text)
        except zlib.error as exc:
            logger.warning("Failed to decompress PNG iTXt chunk %r: %s", keyword, exc)
            return None
    elif comp_flag == 0:
        text_bytes = raw_text
    else:
        return None

    return (keyword_b, keyword, comp_flag, comp_method, lang_tag, trans_kw, text_bytes)


def _build_png_itxt(
    keyword_b: bytes,
    comp_flag: int,
    comp_method: int,
    lang_tag: bytes,
    trans_kw: bytes,
    text_bytes: bytes,
) -> bytes:
    payload = zlib.compress(text_bytes) if comp_flag == 1 else text_bytes
    return (
        keyword_b
        + b"\x00"
        + bytes((comp_flag, comp_method))
        + lang_tag
        + b"\x00"
        + trans_kw
        + b"\x00"
        + payload
    )


def _parse_png_ztxt(cdata: bytes) -> Optional[tuple[bytes, str, int, bytes]]:
    """Parse PNG zTXt chunk (keyword + NUL + compression_method + zlib_text)."""
    nul = cdata.find(b"\x00")
    if nul < 0 or nul + 2 > len(cdata):
        return None
    keyword_b = cdata[:nul]
    keyword = keyword_b.decode("latin1", errors="replace")
    comp_method = cdata[nul + 1]
    if comp_method != 0:
        return None
    try:
        text_bytes = zlib.decompress(cdata[nul + 2 :])
    except zlib.error as exc:
        logger.warning("Failed to decompress PNG zTXt chunk %r: %s", keyword, exc)
        return None
    return (keyword_b, keyword, comp_method, text_bytes)


def _build_png_ztxt(keyword_b: bytes, comp_method: int, text_bytes: bytes) -> bytes:
    return keyword_b + b"\x00" + bytes((comp_method,)) + zlib.compress(text_bytes)


_PNG_KNOWN_CREATED_KEYS = frozenset(
    {
        "creation time",
        "date:create",
        "create-date",
        "create_date",
        "createdate",
        "exif:datetimeoriginal",
        "exif:datetimedigitized",
        "photoshop:datecreated",
        "xmp:createdate",
    }
)
_PNG_KNOWN_MODIFIED_KEYS = frozenset(
    {
        "date:modify",
        "modify-date",
        "modify_date",
        "modifydate",
        "modification time",
        "date:timestamp",
        "exif:datetime",
        "xmp:modifydate",
        "xmp:metadatadate",
    }
)


def _classify_png_time_key(key: str, val: Optional[str] = None) -> Optional[str]:
    """Classify a PNG tEXt/iTXt/zTXt key as 'created', 'modified', or None (unified across inspect & apply)."""
    low = key.strip().lower()
    if low in _PNG_KNOWN_CREATED_KEYS:
        return "created"
    if low in _PNG_KNOWN_MODIFIED_KEYS:
        return "modified"
    if not any(tok in low for tok in ("time", "date", "create", "modify")):
        return None
    # For generic/custom keys, require a parseable timestamp value so non-date fields (e.g. "Render Time: 2s") aren't clobbered
    if val is not None and _parse_exif_dt(val) is None:
        return None
    if any(tok in low for tok in ("create", "creation", "original", "digitized")):
        return "created"
    return "modified"


def _iter_webp_chunks(data: bytes, strict: bool = False) -> list[tuple[bytes, bytes]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("Invalid WebP RIFF header")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 12
    n = len(data)
    while pos < n:
        if pos + 8 > n:
            if strict:
                raise ValueError("WebP 文件数据块头不完整或已截断")
            break
        fourcc = data[pos : pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        payload_start = pos + 8
        payload_end = payload_start + size
        if payload_end > n:
            if strict:
                raise ValueError("WebP 文件数据块长度越界或已截断")
            break
        chunks.append((fourcc, data[payload_start:payload_end]))
        pos = payload_end + (size & 1)
    return chunks


def _pack_webp(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = bytearray()
    for fourcc, payload in chunks:
        body.extend(fourcc)
        body.extend(struct.pack("<I", len(payload)))
        body.extend(payload)
        if len(payload) & 1:
            body.append(0)
    riff_size = 4 + len(body)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + bytes(body)


def _webp_dimensions(chunks: list[tuple[bytes, bytes]]) -> Optional[tuple[int, int]]:
    for fourcc, payload in chunks:
        if fourcc == b"VP8X" and len(payload) >= 10:
            w = int.from_bytes(payload[4:7], "little") + 1
            h = int.from_bytes(payload[7:10], "little") + 1
            return (w, h)
        if fourcc == b"VP8 " and len(payload) >= 10 and payload[3:6] == b"\x9d\x01\x2a":
            w = struct.unpack_from("<H", payload, 6)[0] & 0x3FFF
            h = struct.unpack_from("<H", payload, 8)[0] & 0x3FFF
            return (w, h)
        if fourcc == b"VP8L" and len(payload) >= 5 and payload[0] == 0x2F:
            bits = struct.unpack_from("<I", payload, 1)[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h)
    return None


def _webp_vp8l_has_alpha(chunks: list[tuple[bytes, bytes]]) -> bool:
    for fourcc, payload in chunks:
        if fourcc == b"VP8L" and len(payload) >= 5 and payload[0] == 0x2F:
            bits = struct.unpack_from("<I", payload, 1)[0]
            return bool((bits >> 28) & 1)
    return False


def _compute_webp_vp8x_flags(
    chunks: list[tuple[bytes, bytes]],
    *,
    has_exif: bool,
    has_xmp: bool,
) -> int:
    """Compute spec-compliant WebP VP8X flags byte from present chunks and bitstream features."""
    flags = 0
    if any(fc == b"ICCP" for fc, _ in chunks):
        flags |= 0x20  # ICC profile
    if any(fc == b"ALPH" for fc, _ in chunks) or _webp_vp8l_has_alpha(chunks):
        flags |= 0x10  # Alpha
    if has_exif or any(fc == b"EXIF" for fc, _ in chunks):
        flags |= 0x08  # EXIF
    if has_xmp or any(fc == b"XMP " for fc, _ in chunks):
        flags |= 0x04  # XMP
    if any(fc == b"ANIM" for fc, _ in chunks):
        flags |= 0x02  # Animation
    return flags


class ImageHandler(MetadataHandler):
    """Inspect and losslessly update EXIF, PNG chunks, TIFF IFDs, and XMP on images."""

    format_name = "图片 (EXIF/XMP)"

    def _detect_kind(self, path: Path, magic: bytes) -> Optional[str]:
        if magic.startswith(JPEG_MAGIC):
            return "jpeg"
        if magic.startswith(PNG_MAGIC):
            return "png"
        if len(magic) >= 12 and magic[:4] == b"RIFF" and magic[8:12] == b"WEBP":
            return "webp"
        if any(magic.startswith(m) for m in TIFF_MAGICS):
            return "tiff"
        ext = path.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            return "jpeg"
        if ext == ".png":
            return "png"
        if ext == ".webp":
            return "webp"
        if ext in (".tif", ".tiff"):
            return "tiff"
        return None

    def can_handle(self, path: Path, magic: bytes) -> bool:
        return self._detect_kind(path, magic) is not None

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        raw = path.read_bytes()
        kind = self._detect_kind(path, raw[:16])
        findings: list[TraceFinding] = []
        ic: Optional[datetime] = None
        im: Optional[datetime] = None

        if kind == "jpeg":
            try:
                exif_dict = piexif.load(raw)
                ic, im = _extract_exif_findings(exif_dict, findings)
            except Exception as exc:
                logger.debug("Could not inspect JPEG EXIF on %s: %s", path, exc)
            for xmp in _extract_jpeg_xmp_segments(raw):
                xc, xm = _inspect_xmp_bytes(xmp, findings)
                if ic is None:
                    ic = xc
                if im is None:
                    im = xm

        elif kind == "png":
            chunks = _iter_png_chunks(raw, strict=False)
            for ctype, cdata in chunks:
                if ctype == b"tIME" and len(cdata) == 7:
                    y, mo, d, h, mi, s = struct.unpack(">HBBBBB", cdata)
                    try:
                        dt = datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).astimezone(get_local_tz())
                    except ValueError:
                        dt = None
                    if im is None and dt is not None:
                        im = dt
                    findings.append(
                        TraceFinding(
                            "PNG 块",
                            "tIME (UTC)",
                            f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}Z",
                            dt,
                        )
                    )
                elif ctype == b"tEXt" and b"\x00" in cdata:
                    key_b, val_b = cdata.split(b"\x00", 1)
                    key = key_b.decode("latin1", errors="replace")
                    val = val_b.decode("latin1", errors="replace")
                    role = _classify_png_time_key(key, val)
                    if role is not None:
                        dt = _parse_exif_dt(val)
                        if role == "created" and ic is None and dt is not None:
                            ic = dt
                        elif role == "modified" and im is None and dt is not None:
                            im = dt
                        findings.append(TraceFinding("PNG 文本块", f"tEXt:{key}", val, dt))
                elif ctype == b"zTXt":
                    parsed_ztxt = _parse_png_ztxt(cdata)
                    if parsed_ztxt is not None:
                        _kw_b, key, _cm, text_b = parsed_ztxt
                        if key == "XML:com.adobe.xmp":
                            xc, xm = _inspect_xmp_bytes(text_b, findings)
                            if ic is None:
                                ic = xc
                            if im is None:
                                im = xm
                        else:
                            val = text_b.decode("latin1", errors="replace")
                            role = _classify_png_time_key(key, val)
                            if role is not None:
                                dt = _parse_exif_dt(val)
                                if role == "created" and ic is None and dt is not None:
                                    ic = dt
                                elif role == "modified" and im is None and dt is not None:
                                    im = dt
                                findings.append(TraceFinding("PNG 压缩文本块", f"zTXt:{key}", val, dt))
                elif ctype == b"iTXt":
                    parsed_itxt = _parse_png_itxt(cdata)
                    if parsed_itxt is not None:
                        _kw_b, key, _cf, _cm, _lang, _tkw, text_b = parsed_itxt
                        if key == "XML:com.adobe.xmp":
                            xc, xm = _inspect_xmp_bytes(text_b, findings)
                            if ic is None:
                                ic = xc
                            if im is None:
                                im = xm
                        else:
                            val = text_b.decode("utf-8", errors="replace")
                            role = _classify_png_time_key(key, val)
                            if role is not None:
                                dt = _parse_exif_dt(val)
                                if role == "created" and ic is None and dt is not None:
                                    ic = dt
                                elif role == "modified" and im is None and dt is not None:
                                    im = dt
                                findings.append(TraceFinding("PNG 文本块", f"iTXt:{key}", val, dt))
                elif ctype == b"eXIf":
                    try:
                        exif_dict = piexif.load(b"Exif\x00\x00" + cdata)
                        ec, em = _extract_exif_findings(exif_dict, findings)
                        if ic is None:
                            ic = ec
                        if im is None:
                            im = em
                    except Exception as exc:
                        logger.debug("Could not inspect PNG eXIf chunk on %s: %s", path, exc)

        elif kind == "webp":
            chunks = _iter_webp_chunks(raw, strict=False)
            for fourcc, payload in chunks:
                if fourcc == b"EXIF":
                    try:
                        exif_in = (
                            payload
                            if payload.startswith(b"Exif\x00\x00")
                            else b"Exif\x00\x00" + payload
                        )
                        exif_dict = piexif.load(exif_in)
                        ec, em = _extract_exif_findings(exif_dict, findings)
                        if ic is None:
                            ic = ec
                        if im is None:
                            im = em
                    except Exception as exc:
                        logger.debug("Could not inspect WebP EXIF chunk on %s: %s", path, exc)
                elif fourcc == b"XMP ":
                    xc, xm = _inspect_xmp_bytes(payload, findings)
                    if ic is None:
                        ic = xc
                    if im is None:
                        im = xm

        elif kind == "tiff":
            with Image.open(path) as img:
                tags = img.tag_v2
                if 306 in tags:
                    raw_s = str(tags[306])
                    im = _parse_exif_dt(raw_s)
                    findings.append(TraceFinding("TIFF 标签", "DateTime (306)", raw_s, im))
                if 36867 in tags:
                    raw_s = str(tags[36867])
                    ic = _parse_exif_dt(raw_s)
                    findings.append(TraceFinding("TIFF 标签", "DateTimeOriginal (36867)", raw_s, ic))
                if 700 in tags and isinstance(tags[700], (bytes, str)):
                    xmp_b = tags[700].encode("utf-8") if isinstance(tags[700], str) else bytes(tags[700])
                    xc, xm = _inspect_xmp_bytes(xmp_b, findings)
                    if ic is None:
                        ic = xc
                    if im is None:
                        im = xm
            try:
                exif_dict = piexif.load(raw)
                ec, em = _extract_exif_findings(exif_dict, findings)
                if ic is None:
                    ic = ec
                if im is None:
                    im = em
            except Exception as exc:
                logger.debug("Could not inspect TIFF EXIF via piexif on %s: %s", path, exc)

        return (ic, im, findings, 0)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        raw = path.read_bytes()
        kind = self._detect_kind(path, raw[:16])
        updated_layers: list[str] = []
        tmp_path = make_sibling_tmp_path(path)

        try:
            if kind == "jpeg":
                exif_bytes: Optional[bytes] = None
                try:
                    exif_dict = piexif.load(raw)
                    exif_bytes = _patch_exif_dict(
                        exif_dict, target, max_bytes=_MAX_JPEG_APP1_PAYLOAD
                    )
                except Exception as exc:
                    if _has_jpeg_exif_segment(raw):
                        # Preserve existing EXIF bytes untouched so Orientation/GPS/MakerNotes are never wiped
                        logger.warning(
                            "Failed to parse existing JPEG EXIF on %s; preserving original EXIF segment: %s",
                            path,
                            exc,
                        )
                        exif_bytes = None
                    else:
                        exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
                        exif_bytes = _patch_exif_dict(
                            exif_dict, target, max_bytes=_MAX_JPEG_APP1_PAYLOAD
                        )

                out_bytes, xmp_changed = _patch_jpeg_segments(
                    raw, exif_bytes, target, clean_history=options.clean_pdf_history
                )
                if exif_bytes is not None:
                    updated_layers.append("JPEG EXIF (无损)")
                if xmp_changed:
                    updated_layers.append("JPEG XMP")
                if updated_layers:
                    tmp_path.write_bytes(out_bytes)
                    safe_atomic_replace(tmp_path, path)

            elif kind == "png":
                chunks = _iter_png_chunks(raw, strict=True)
                new_chunks: list[tuple[bytes, bytes]] = []
                utc_m = target.modified_utc
                time_payload = struct.pack(
                    ">HBBBBB",
                    utc_m.year,
                    utc_m.month,
                    utc_m.day,
                    utc_m.hour,
                    utc_m.minute,
                    utc_m.second,
                )
                time_written = False
                for ctype, cdata in chunks:
                    if ctype == b"tIME":
                        new_chunks.append((b"tIME", time_payload))
                        time_written = True
                        continue
                    if ctype == b"IDAT" and not time_written:
                        new_chunks.append((b"tIME", time_payload))
                        time_written = True
                    if ctype == b"tEXt" and b"\x00" in cdata:
                        key_b, val_b = cdata.split(b"\x00", 1)
                        key = key_b.decode("latin1", errors="replace")
                        existing_val = val_b.decode("latin1", errors="replace")
                        role = _classify_png_time_key(key, existing_val)
                        if role == "created":
                            val = target.created.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                            new_chunks.append((b"tEXt", key_b + b"\x00" + val))
                            continue
                        if role == "modified":
                            val = target.modified.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                            new_chunks.append((b"tEXt", key_b + b"\x00" + val))
                            continue
                    if ctype == b"zTXt":
                        parsed_ztxt = _parse_png_ztxt(cdata)
                        if parsed_ztxt is not None:
                            kw_b, key, cm, text_b = parsed_ztxt
                            if key == "XML:com.adobe.xmp":
                                updated_xmp = _update_image_xmp_bytes(
                                    text_b, target, clean_history=options.clean_pdf_history
                                )
                                new_chunks.append((b"zTXt", _build_png_ztxt(kw_b, cm, updated_xmp)))
                                updated_layers.append("PNG XMP (zTXt)")
                                continue
                            existing_val = text_b.decode("latin1", errors="replace")
                            role = _classify_png_time_key(key, existing_val)
                            if role == "created":
                                val = target.created.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                                new_chunks.append((b"zTXt", _build_png_ztxt(kw_b, cm, val)))
                                continue
                            if role == "modified":
                                val = target.modified.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                                new_chunks.append((b"zTXt", _build_png_ztxt(kw_b, cm, val)))
                                continue
                    if ctype == b"iTXt":
                        parsed_itxt = _parse_png_itxt(cdata)
                        if parsed_itxt is not None:
                            kw_b, key, cf, cm, lang_tag, trans_kw, text_b = parsed_itxt
                            if key == "XML:com.adobe.xmp":
                                updated_xmp = _update_image_xmp_bytes(
                                    text_b, target, clean_history=options.clean_pdf_history
                                )
                                new_chunks.append(
                                    (
                                        b"iTXt",
                                        _build_png_itxt(
                                            kw_b, cf, cm, lang_tag, trans_kw, updated_xmp
                                        ),
                                    )
                                )
                                updated_layers.append("PNG XMP")
                                continue
                            existing_val = text_b.decode("utf-8", errors="replace")
                            role = _classify_png_time_key(key, existing_val)
                            if role == "created":
                                val = format_xmp_iso(target.created).encode("utf-8")
                                new_chunks.append(
                                    (
                                        b"iTXt",
                                        _build_png_itxt(kw_b, cf, cm, lang_tag, trans_kw, val),
                                    )
                                )
                                continue
                            if role == "modified":
                                val = format_xmp_iso(target.modified).encode("utf-8")
                                new_chunks.append(
                                    (
                                        b"iTXt",
                                        _build_png_itxt(kw_b, cf, cm, lang_tag, trans_kw, val),
                                    )
                                )
                                continue
                    if ctype == b"eXIf":
                        try:
                            ed = piexif.load(b"Exif\x00\x00" + cdata)
                            eb = _patch_exif_dict(ed, target)
                            raw_tiff = eb[6:] if eb.startswith(b"Exif\x00\x00") else eb
                            new_chunks.append((b"eXIf", raw_tiff))
                            updated_layers.append("PNG eXIf")
                            continue
                        except Exception as exc:
                            logger.warning(
                                "Failed to patch PNG eXIf chunk on %s; keeping original chunk: %s",
                                path,
                                exc,
                            )
                    new_chunks.append((ctype, cdata))

                if not time_written:
                    if new_chunks and new_chunks[-1][0] == b"IEND":
                        new_chunks.insert(-1, (b"tIME", time_payload))
                    else:
                        new_chunks.append((b"tIME", time_payload))
                updated_layers.append("PNG 元数据块 (无损)")
                tmp_path.write_bytes(_pack_png(new_chunks))
                safe_atomic_replace(tmp_path, path)

            elif kind == "webp":
                chunks = _iter_webp_chunks(raw, strict=True)
                new_chunks: list[tuple[bytes, bytes]] = []
                exif_updated = False
                xmp_present = False
                for fourcc, payload in chunks:
                    if fourcc == b"EXIF":
                        try:
                            exif_in = (
                                payload
                                if payload.startswith(b"Exif\x00\x00")
                                else b"Exif\x00\x00" + payload
                            )
                            ed = piexif.load(exif_in)
                            eb = _patch_exif_dict(ed, target)
                            new_payload = (
                                eb[6:]
                                if not payload.startswith(b"Exif\x00\x00")
                                and eb.startswith(b"Exif\x00\x00")
                                else eb
                            )
                            new_chunks.append((b"EXIF", new_payload))
                            exif_updated = True
                            updated_layers.append("WebP EXIF (无损)")
                        except Exception as exc:
                            logger.warning(
                                "Failed to parse existing WebP EXIF on %s; preserving original chunk: %s",
                                path,
                                exc,
                            )
                            new_chunks.append((fourcc, payload))
                            exif_updated = True
                    elif fourcc == b"XMP ":
                        xmp_present = True
                        new_xmp = _update_image_xmp_bytes(
                            payload, target, clean_history=options.clean_pdf_history
                        )
                        new_chunks.append((b"XMP ", new_xmp))
                        updated_layers.append("WebP XMP")
                    else:
                        new_chunks.append((fourcc, payload))

                if not exif_updated:
                    ed = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
                    eb = _patch_exif_dict(ed, target)
                    has_vp8x = any(c[0] == b"VP8X" for c in new_chunks)
                    if has_vp8x:
                        computed_flags = _compute_webp_vp8x_flags(
                            new_chunks, has_exif=True, has_xmp=xmp_present
                        )
                        for i, (fc, pl) in enumerate(new_chunks):
                            if fc == b"VP8X" and len(pl) >= 10:
                                flags = pl[0] | computed_flags
                                new_chunks[i] = (b"VP8X", bytes((flags,)) + pl[1:])
                                break
                        new_chunks.append(
                            (b"EXIF", eb[6:] if eb.startswith(b"Exif\x00\x00") else eb)
                        )
                        updated_layers.append("WebP EXIF (无损)")
                    else:
                        dims = _webp_dimensions(new_chunks)
                        if dims is None:
                            raise ValueError(
                                "无法解析 WebP 图像尺寸，为避免生成无效 VP8X 头已跳过写入 EXIF"
                            )
                        w, h = dims
                        flags = _compute_webp_vp8x_flags(
                            new_chunks, has_exif=True, has_xmp=xmp_present
                        )
                        vp8x_pl = (
                            bytes((flags, 0, 0, 0))
                            + (w - 1).to_bytes(3, "little")
                            + (h - 1).to_bytes(3, "little")
                        )
                        new_chunks.insert(0, (b"VP8X", vp8x_pl))
                        new_chunks.append(
                            (b"EXIF", eb[6:] if eb.startswith(b"Exif\x00\x00") else eb)
                        )
                        updated_layers.append("WebP EXIF (无损)")

                tmp_path.write_bytes(_pack_webp(new_chunks))
                safe_atomic_replace(tmp_path, path)

            elif kind == "tiff":
                with Image.open(path) as img:
                    n_frames = getattr(img, "n_frames", 1)
                    ifd = TiffImagePlugin.ImageFileDirectory_v2()
                    for k, v in img.tag_v2.items():
                        # Skip strip/tile layout & absolute file offset SubIFD/GPS/Interop pointers
                        if k in _TIFF_SKIP_TAGS:
                            continue
                        if k == 700 and isinstance(v, (bytes, str)):
                            xmp_b = v.encode("utf-8") if isinstance(v, str) else bytes(v)
                            ifd[700] = _update_image_xmp_bytes(
                                xmp_b, target, clean_history=options.clean_pdf_history
                            )
                            continue
                        ifd[k] = v
                    ifd[306] = target.modified.strftime("%Y:%m:%d %H:%M:%S")
                    ifd[36867] = target.created.strftime("%Y:%m:%d %H:%M:%S")
                    ifd[36868] = target.created.strftime("%Y:%m:%d %H:%M:%S")
                    comp = img.info.get("compression", "raw")

                    exif_bytes_tif: Optional[bytes] = None
                    try:
                        ed = piexif.load(raw)
                        exif_bytes_tif = _patch_exif_dict(ed, target)
                    except Exception as exc:
                        logger.warning(
                            "Could not parse TIFF EXIF via piexif on %s; keeping base TIFF IFD tags only: %s",
                            path,
                            exc,
                        )
                        exif_bytes_tif = None

                    save_kwargs: dict = {"format": "TIFF", "tiffinfo": ifd, "compression": comp}
                    if exif_bytes_tif is not None:
                        save_kwargs["exif"] = exif_bytes_tif
                    if "icc_profile" in img.info and 34675 not in ifd:
                        save_kwargs["icc_profile"] = img.info["icc_profile"]

                    if n_frames > 1:
                        frames: list[Image.Image] = []
                        for idx in range(n_frames):
                            img.seek(idx)
                            frames.append(img.copy())
                        frames[0].save(
                            tmp_path,
                            save_all=True,
                            append_images=frames[1:],
                            **save_kwargs,
                        )
                    else:
                        img.save(tmp_path, **save_kwargs)

                safe_atomic_replace(tmp_path, path)
                updated_layers.append("TIFF IFD/EXIF")
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp image %s: %s", tmp_path, exc)

        return updated_layers
