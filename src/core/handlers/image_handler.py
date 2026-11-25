"""Lossless metadata handler for JPEG, PNG, TIFF, and WebP images."""

from __future__ import annotations

import io
import os
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import piexif
from dateutil import parser as dt_parser
from lxml import etree
from PIL import Image, TiffImagePlugin

from src.core.handlers.base import MetadataHandler
from src.core.handlers.pdf_handler import (
    NS_RDF,
    NS_XMP,
    format_xmp_iso,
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

JPEG_MAGIC = b"\xff\xd8\xff"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TIFF_MAGICS = (b"II*\x00", b"MM\x00*")
XMP_APP1_PREFIX = b"http://ns.adobe.com/xap/1.0/\x00"
NS_EXIF_XMP = "http://ns.adobe.com/exif/1.0/"
NS_PHOTOSHOP = "http://ns.adobe.com/photoshop/1.0/"


def _parse_exif_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip().strip("\x00")
    if not txt:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
        try:
            return ensure_local_dt(datetime.strptime(txt[:19], fmt))
        except ValueError:
            continue
    try:
        dt = dt_parser.isoparse(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=get_local_tz())
        return ensure_local_dt(dt)
    except Exception:
        return None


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


def _extract_exif_findings(
    exif_dict: dict, findings: list[TraceFinding]
) -> tuple[Optional[datetime], Optional[datetime]]:
    ic: Optional[datetime] = None
    im: Optional[datetime] = None

    zeroth = exif_dict.get("0th", {})
    exif_ifd = exif_dict.get("Exif", {})
    gps_ifd = exif_dict.get("GPS", {})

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
        findings.append(TraceFinding("图片 EXIF GPS", "GPS:GPSDateStamp", s, _parse_exif_dt(s)))

    return (ic, im)


def _patch_exif_dict(exif_dict: dict, target: TimestampSet) -> bytes:
    zeroth = exif_dict.setdefault("0th", {})
    exif_ifd = exif_dict.setdefault("Exif", {})
    gps_ifd = exif_dict.setdefault("GPS", {})

    zeroth[piexif.ImageIFD.DateTime] = _format_exif_dt(target.modified)
    exif_ifd[piexif.ExifIFD.DateTimeOriginal] = _format_exif_dt(target.created)
    exif_ifd[piexif.ExifIFD.DateTimeDigitized] = _format_exif_dt(target.created)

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
        return piexif.dump(exif_dict)
    except Exception:
        # Retry without thumbnail if source JPEG had a corrupt thumbnail
        exif_dict.pop("thumbnail", None)
        exif_dict.pop("1st", None)
        return piexif.dump(exif_dict)


def _inspect_xmp_bytes(xmp_bytes: bytes, findings: list[TraceFinding]) -> tuple[Optional[datetime], Optional[datetime]]:
    ic: Optional[datetime] = None
    im: Optional[datetime] = None
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    root = etree.fromstring(xmp_bytes, parser=parser)
    if root is None:
        return (None, None)

    checks = [
        (NS_XMP, "CreateDate", "xmp:CreateDate"),
        (NS_XMP, "ModifyDate", "xmp:ModifyDate"),
        (NS_XMP, "MetadataDate", "xmp:MetadataDate"),
        (NS_PHOTOSHOP, "DateCreated", "photoshop:DateCreated"),
        (NS_EXIF_XMP, "DateTimeOriginal", "exif:DateTimeOriginal"),
    ]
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
                if label in ("xmp:CreateDate", "photoshop:DateCreated", "exif:DateTimeOriginal") and ic is None:
                    ic = dt
                if label == "xmp:ModifyDate" and im is None:
                    im = dt
                findings.append(TraceFinding("图片 XMP", label, v, dt))
    return (ic, im)


def _update_image_xmp_bytes(
    raw_xmp: bytes, target: TimestampSet, clean_history: bool
) -> bytes:
    """Update XMP packet including exif:DateTimeOriginal for images."""
    updated = update_xmp_packet_bytes(
        raw_xmp, target=target, clean_history=clean_history
    )
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    root = etree.fromstring(updated, parser=parser)
    if root is None:
        return updated
    q_orig = f"{{{NS_EXIF_XMP}}}DateTimeOriginal"
    iso_c = format_xmp_iso(target.created)
    changed = False
    for desc in root.findall(f".//{{{NS_RDF}}}Description"):
        if q_orig in desc.attrib:
            desc.attrib[q_orig] = iso_c
            changed = True
        for el in desc.findall(q_orig):
            el.text = iso_c
            changed = True
    if not changed:
        return updated
    xml_body = etree.tostring(root, encoding="UTF-8").decode("utf-8")
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        + xml_body
        + '\n<?xpacket end="w"?>'
    ).encode("utf-8")


def _patch_jpeg_segments(
    jpeg_bytes: bytes,
    exif_bytes: bytes,
    target: TimestampSet,
    clean_history: bool,
) -> tuple[bytes, bool]:
    """Losslessly replace all EXIF segments (avoiding duplicate APP1 EXIF) and patch XMP segments."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes, False

    new_exif_seg = (
        b"\xff\xe1" + struct.pack(">H", len(exif_bytes) + 2) + exif_bytes
    )

    pre_scan_parts: list[bytes] = []
    tail_parts = b""
    pos = 2
    n = len(jpeg_bytes)
    xmp_changed = False
    exif_inserted = False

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
            if not exif_inserted:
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
            if len(new_payload) + 2 <= 0xFFFF:
                seg_bytes = (
                    b"\xff\xe1" + struct.pack(">H", len(new_payload) + 2) + new_payload
                )
                pre_scan_parts.append(seg_bytes)
                xmp_changed = True
                pos = seg_end
                continue

        pre_scan_parts.append(jpeg_bytes[marker_start:seg_end])
        # Insert new EXIF right after APP0 JFIF if present and not yet inserted
        if marker == 0xE0 and not exif_inserted:
            pre_scan_parts.append(new_exif_seg)
            exif_inserted = True
        pos = seg_end

    if not exif_inserted:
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


def _iter_png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if not data.startswith(PNG_MAGIC):
        raise ValueError("Invalid PNG header")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 8
    n = len(data)
    while pos + 12 <= n:
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > n:
            break
        cdata = data[cdata_start:cdata_end]
        chunks.append((ctype, cdata))
        pos = cdata_end + 4
        if ctype == b"IEND":
            break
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


def _iter_webp_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("Invalid WebP RIFF header")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 12
    n = len(data)
    while pos + 8 <= n:
        fourcc = data[pos : pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        payload_start = pos + 8
        payload_end = payload_start + size
        if payload_end > n:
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
            except Exception:
                pass
            for xmp in _extract_jpeg_xmp_segments(raw):
                xc, xm = _inspect_xmp_bytes(xmp, findings)
                if ic is None:
                    ic = xc
                if im is None:
                    im = xm

        elif kind == "png":
            chunks = _iter_png_chunks(raw)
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
                        TraceFinding("PNG 块", "tIME (UTC)", f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}Z", dt)
                    )
                elif ctype == b"tEXt" and b"\x00" in cdata:
                    key_b, val_b = cdata.split(b"\x00", 1)
                    key = key_b.decode("latin1", errors="replace")
                    val = val_b.decode("latin1", errors="replace")
                    if any(k in key.lower() for k in ("time", "date", "create", "modify")):
                        dt = _parse_exif_dt(val)
                        if "create" in key.lower() and ic is None:
                            ic = dt
                        elif "modify" in key.lower() and im is None:
                            im = dt
                        findings.append(TraceFinding("PNG 文本块", f"tEXt:{key}", val, dt))
                elif ctype == b"iTXt" and b"\x00" in cdata:
                    parts = cdata.split(b"\x00", 5)
                    if len(parts) == 6:
                        key = parts[0].decode("utf-8", errors="replace")
                        text_b = parts[5]
                        if key == "XML:com.adobe.xmp":
                            xc, xm = _inspect_xmp_bytes(text_b, findings)
                            if ic is None:
                                ic = xc
                            if im is None:
                                im = xm
                        elif any(k in key.lower() for k in ("time", "date", "create", "modify")):
                            val = text_b.decode("utf-8", errors="replace")
                            dt = _parse_exif_dt(val)
                            findings.append(TraceFinding("PNG 文本块", f"iTXt:{key}", val, dt))
                elif ctype == b"eXIf":
                    try:
                        exif_dict = piexif.load(b"Exif\x00\x00" + cdata)
                        ec, em = _extract_exif_findings(exif_dict, findings)
                        if ic is None:
                            ic = ec
                        if im is None:
                            im = em
                    except Exception:
                        pass

        elif kind == "webp":
            chunks = _iter_webp_chunks(raw)
            for fourcc, payload in chunks:
                if fourcc == b"EXIF":
                    try:
                        exif_in = payload if payload.startswith(b"Exif\x00\x00") else b"Exif\x00\x00" + payload
                        exif_dict = piexif.load(exif_in)
                        ec, em = _extract_exif_findings(exif_dict, findings)
                        if ic is None:
                            ic = ec
                        if im is None:
                            im = em
                    except Exception:
                        pass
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
            except Exception:
                pass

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
        tmp_path = path.with_name(f".{path.name}.tmp_{os.getpid()}")

        try:
            if kind == "jpeg":
                try:
                    exif_dict = piexif.load(raw)
                except Exception:
                    exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
                exif_bytes = _patch_exif_dict(exif_dict, target)
                out_bytes, xmp_changed = _patch_jpeg_segments(
                    raw, exif_bytes, target, clean_history=options.clean_pdf_history
                )
                updated_layers.append("JPEG EXIF (无损)")
                if xmp_changed:
                    updated_layers.append("JPEG XMP")
                tmp_path.write_bytes(out_bytes)
                os.replace(tmp_path, path)

            elif kind == "png":
                chunks = _iter_png_chunks(raw)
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
                        key_b, _val_b = cdata.split(b"\x00", 1)
                        key_low = key_b.decode("latin1", errors="replace").lower()
                        if key_low in ("creation time", "date:create", "create-date"):
                            val = target.created.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                            new_chunks.append((b"tEXt", key_b + b"\x00" + val))
                            continue
                        if key_low in ("date:modify", "modify-date", "modification time"):
                            val = target.modified.strftime("%Y-%m-%dT%H:%M:%S%z").encode("latin1")
                            new_chunks.append((b"tEXt", key_b + b"\x00" + val))
                            continue
                    if ctype == b"iTXt" and b"\x00" in cdata:
                        parts = cdata.split(b"\x00", 5)
                        if len(parts) == 6:
                            key = parts[0].decode("utf-8", errors="replace")
                            if key == "XML:com.adobe.xmp":
                                updated_xmp = _update_image_xmp_bytes(
                                    parts[5], target, clean_history=options.clean_pdf_history
                                )
                                new_chunks.append(
                                    (b"iTXt", b"\x00".join(parts[:5] + [updated_xmp]))
                                )
                                updated_layers.append("PNG XMP")
                                continue
                            if key.lower() in ("creation time", "date:create", "create-date"):
                                val = format_xmp_iso(target.created).encode("utf-8")
                                new_chunks.append((b"iTXt", b"\x00".join(parts[:5] + [val])))
                                continue
                            if key.lower() in ("date:modify", "modify-date"):
                                val = format_xmp_iso(target.modified).encode("utf-8")
                                new_chunks.append((b"iTXt", b"\x00".join(parts[:5] + [val])))
                                continue
                    if ctype == b"eXIf":
                        try:
                            ed = piexif.load(b"Exif\x00\x00" + cdata)
                            eb = _patch_exif_dict(ed, target)
                            raw_tiff = eb[6:] if eb.startswith(b"Exif\x00\x00") else eb
                            new_chunks.append((b"eXIf", raw_tiff))
                            updated_layers.append("PNG eXIf")
                            continue
                        except Exception:
                            pass
                    new_chunks.append((ctype, cdata))

                if not time_written:
                    # Insert before IEND
                    if new_chunks and new_chunks[-1][0] == b"IEND":
                        new_chunks.insert(-1, (b"tIME", time_payload))
                    else:
                        new_chunks.append((b"tIME", time_payload))
                updated_layers.append("PNG 元数据块 (无损)")
                tmp_path.write_bytes(_pack_png(new_chunks))
                os.replace(tmp_path, path)

            elif kind == "webp":
                chunks = _iter_webp_chunks(raw)
                new_chunks: list[tuple[bytes, bytes]] = []
                exif_updated = False
                xmp_present = False
                for fourcc, payload in chunks:
                    if fourcc == b"EXIF":
                        try:
                            exif_in = payload if payload.startswith(b"Exif\x00\x00") else b"Exif\x00\x00" + payload
                            ed = piexif.load(exif_in)
                        except Exception:
                            ed = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
                        eb = _patch_exif_dict(ed, target)
                        new_payload = eb[6:] if not payload.startswith(b"Exif\x00\x00") and eb.startswith(b"Exif\x00\x00") else eb
                        new_chunks.append((b"EXIF", new_payload))
                        exif_updated = True
                        updated_layers.append("WebP EXIF (无损)")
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
                    # Ensure VP8X header exists with EXIF flag bit (0x08)
                    has_vp8x = any(c[0] == b"VP8X" for c in new_chunks)
                    if has_vp8x:
                        for i, (fc, pl) in enumerate(new_chunks):
                            if fc == b"VP8X" and len(pl) >= 10:
                                flags = pl[0] | 0x08
                                new_chunks[i] = (b"VP8X", bytes((flags,)) + pl[1:])
                                break
                    else:
                        dims = _webp_dimensions(new_chunks)
                        if dims is not None:
                            w, h = dims
                            flags = 0x08 | (0x04 if xmp_present else 0x00)
                            vp8x_pl = (
                                bytes((flags, 0, 0, 0))
                                + (w - 1).to_bytes(3, "little")
                                + (h - 1).to_bytes(3, "little")
                            )
                            new_chunks.insert(0, (b"VP8X", vp8x_pl))
                    new_chunks.append((b"EXIF", eb[6:] if eb.startswith(b"Exif\x00\x00") else eb))
                    updated_layers.append("WebP EXIF (无损)")

                tmp_path.write_bytes(_pack_webp(new_chunks))
                os.replace(tmp_path, path)

            elif kind == "tiff":
                with Image.open(path) as img:
                    ifd = TiffImagePlugin.ImageFileDirectory_v2()
                    for k, v in img.tag_v2.items():
                        # Skip strip/tile offsets & byte counts so Pillow recalculates cleanly
                        if k in (273, 278, 279, 324, 325, 34665):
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
                    try:
                        ed = piexif.load(raw)
                        exif_bytes = _patch_exif_dict(ed, target)
                    except Exception:
                        exif_bytes = None
                    save_kwargs = {"format": "TIFF", "tiffinfo": ifd, "compression": comp}
                    if exif_bytes is not None:
                        save_kwargs["exif"] = exif_bytes
                    img.save(tmp_path, **save_kwargs)
                os.replace(tmp_path, path)
                updated_layers.append("TIFF IFD/EXIF")
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return updated_layers
