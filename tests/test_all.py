"""Comprehensive end-to-end test suite for TimeForge."""

from __future__ import annotations

import io
import os
import random
import struct
import uuid
import zipfile
import zlib
from datetime import datetime, time, timezone
from pathlib import Path

import mutagen
import olefile
import piexif
import pikepdf
import pytest
from mutagen.id3 import ID3, TDRC
from PIL import Image
from PySide6.QtWidgets import QApplication

from src.core.backup_manager import BackupManager
from src.core.copy_engine import build_copy_plan, execute_copy_plan
from src.core.models import (
    CopyOptions,
    CopyTimeMode,
    FilePlanItem,
    ProcessOptions,
    ReplacePrecision,
    RuleMode,
    SpreadConfig,
    SpreadMode,
    TimeRule,
    TimestampSet,
    ensure_local_dt,
)
from src.core.processor import inspect_file, process_batch
from src.core.rule_engine import (
    compute_batch_targets,
    compute_target_timestamps,
    derive_realistic_folder_times,
    get_replace_precision_bounds,
    safe_replace_partial,
    shift_single_datetime,
)
from src.core.win_fs import (
    FILE_ATTRIBUTE_READONLY,
    copy_preserving_timestamps,
    datetime_to_filetime,
    get_file_attributes,
    get_file_times,
    set_file_attributes,
    set_file_times,
)
from src.core.zip_ntfs import (
    NTFS_EXTRA_ID,
    UT_EXTRA_ID,
    create_preserving_zip,
    extract_preserving_zip,
    parse_zip_extra_times,
)
from src.ui.main_window import MainWindow


# ---------------------------------------------------------------------------
# Fixture Builders
# ---------------------------------------------------------------------------

def _make_ooxml_docx(path: Path, created_iso: str, modified_iso: str, comment_iso: str | None = None) -> None:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        "</Relationships>"
    )
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        '<dc:creator>Alice</dc:creator>'
        '<cp:lastModifiedBy>Alice</cp:lastModifiedBy>'
        f'<cp:lastPrinted>{modified_iso}</cp:lastPrinted>'
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{created_iso}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{modified_iso}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in [
            ("[Content_Types].xml", content_types),
            ("_rels/.rels", rels),
            ("docProps/core.xml", core),
            ("word/document.xml", doc),
        ]:
            zi = zipfile.ZipInfo(name, date_time=(2023, 5, 10, 9, 30, 0))
            zf.writestr(zi, data.encode("utf-8"))
        if comment_iso:
            comments_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'<w:comment w:id="0" w:author="Alice" w:date="{comment_iso}">'
                "<w:p><w:r><w:t>Note</w:t></w:r></w:p></w:comment></w:comments>"
            )
            zi = zipfile.ZipInfo("word/comments.xml", date_time=(2023, 5, 10, 9, 30, 0))
            zf.writestr(zi, comments_xml.encode("utf-8"))


def _make_minimal_ole2_doc(path: Path, created_dt: datetime, modified_dt: datetime) -> None:
    """Create a valid OLE2 Compound Binary File with a mini-stream \\x05SummaryInformation."""
    fmtid = uuid.UUID("F29F85E0-4FF9-1068-AB91-08002B27B3D9").bytes_le
    # Build SummaryInformation property set stream (< 512 bytes -> stored in MiniFAT!)
    # Section header (8) + 3 property slots (24) + 3 * (type+8B FILETIME = 12B = 36B) = 68 bytes
    sec_size = 8 + 3 * 8 + 3 * 12
    sec = bytearray()
    sec.extend(struct.pack("<II", sec_size, 3))
    # Property offsets relative to section start: 32, 44, 56
    sec.extend(struct.pack("<II", 0x0B, 32))  # PIDSI_LASTPRINTED
    sec.extend(struct.pack("<II", 0x0C, 44))  # PIDSI_CREATE_DTM
    sec.extend(struct.pack("<II", 0x0D, 56))  # PIDSI_LASTSAVE_DTM
    sec.extend(struct.pack("<IQ", 0x0040, datetime_to_filetime(modified_dt)))
    sec.extend(struct.pack("<IQ", 0x0040, datetime_to_filetime(created_dt)))
    sec.extend(struct.pack("<IQ", 0x0040, datetime_to_filetime(modified_dt)))

    prop_header = (
        struct.pack("<HHI", 0xFFFE, 0x0000, 0x00020005)
        + (b"\x00" * 16)
        + struct.pack("<I", 1)
        + fmtid
        + struct.pack("<I", 48)
    )
    prop_stream = prop_header + bytes(sec)
    assert len(prop_stream) < 512

    mini_sect_count = (len(prop_stream) + 63) // 64
    mini_stream = prop_stream.ljust(512, b"\x00")

    # Header (512 bytes)
    hdr = bytearray(b"\xFF" * 512)
    hdr[0:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    hdr[8:24] = b"\x00" * 16
    struct.pack_into("<HHHH", hdr, 24, 0x003E, 0x0003, 0xFFFE, 0x0009)
    struct.pack_into("<H", hdr, 32, 0x0006)
    hdr[34:40] = b"\x00" * 6
    struct.pack_into("<III", hdr, 40, 0, 1, 1)  # csectDir=0(v3), csectFat=1, sectDirStart=1
    struct.pack_into("<III", hdr, 52, 0, 4096, 2)  # tx=0, cutoff=4096, sectMiniFatStart=2
    struct.pack_into("<III", hdr, 64, 1, 0xFFFFFFFE, 0)  # csectMiniFat=1, sectDifStart=ENDOFCHAIN, csectDif=0
    struct.pack_into("<I", hdr, 76, 0)  # DIFAT[0] = sector 0

    # Sector 0: FAT
    fat = bytearray(b"\xFF" * 512)
    struct.pack_into("<IIII", fat, 0, 0xFFFFFFFD, 0xFFFFFFFE, 0xFFFFFFFE, 0xFFFFFFFE)

    # Sector 1: Directory (4 entries x 128B)
    dir_sec = bytearray(512)

    def _dir_entry(name: str, obj_type: int, child: int, start: int, size: int) -> bytes:
        e = bytearray(128)
        name_u16 = (name + "\x00").encode("utf-16le")
        e[0 : len(name_u16)] = name_u16
        struct.pack_into("<HBB", e, 64, len(name_u16), obj_type, 1)
        struct.pack_into("<iii", e, 68, -1, -1, child)
        struct.pack_into("<IQ", e, 116, start, size)
        return bytes(e)

    dir_sec[0:128] = _dir_entry("Root Entry", 5, 1, 3, len(mini_stream))
    dir_sec[128:256] = _dir_entry("\x05SummaryInformation", 2, -1, 0, len(prop_stream))

    # Sector 2: MiniFAT
    minifat = bytearray(b"\xFF" * 512)
    for idx in range(mini_sect_count):
        nxt = idx + 1 if idx + 1 < mini_sect_count else 0xFFFFFFFE
        struct.pack_into("<I", minifat, idx * 4, nxt)

    path.write_bytes(bytes(hdr) + bytes(fat) + bytes(dir_sec) + bytes(minifat) + mini_stream)


def _make_pdf_with_xmp_and_incremental(path: Path) -> None:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.docinfo["/Producer"] = "Microsoft Word"
    pdf.docinfo["/Creator"] = "Word 2021"
    pdf.docinfo["/CreationDate"] = "D:20230510102030+08'00'"
    pdf.docinfo["/ModDate"] = "D:20230511142030+08'00'"
    xmp = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        'xmlns:pdf="http://ns.adobe.com/pdf/1.3/" '
        'xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/" '
        'xmlns:stEvt="http://ns.adobe.com/xap/1.0/sType/ResourceEvent#">'
        '<rdf:Description rdf:about="">'
        '<xmp:CreateDate>2023-05-10T10:20:30+08:00</xmp:CreateDate>'
        '<xmp:ModifyDate>2023-05-11T14:20:30+08:00</xmp:ModifyDate>'
        '<pdf:Producer>Microsoft Word</pdf:Producer>'
        '<xmpMM:History><rdf:Seq><rdf:li rdf:parseType="Resource">'
        '<stEvt:action>saved</stEvt:action>'
        '<stEvt:when>2023-05-10T09:00:00+08:00</stEvt:when>'
        '</rdf:li></rdf:Seq></xmpMM:History>'
        '</rdf:Description></rdf:RDF></x:xmpmeta>\n'
        '<?xpacket end="w"?>'
    ).encode("utf-8")
    ms = pikepdf.Stream(pdf, xmp)
    ms["/Type"] = pikepdf.Name("/Metadata")
    ms["/Subtype"] = pikepdf.Name("/XML")
    pdf.Root.Metadata = ms
    pdf.save(path)

    # Append a real valid PDF incremental revision modifying /Info (object 2) so 2 %%EOF markers exist
    base_bytes = path.read_bytes()
    sx_idx = base_bytes.rfind(b"startxref")
    prev_xref = int(base_bytes[sx_idx:].splitlines()[1].strip())
    info_obj_num = int(str(pdf.trailer["/Info"].objgen[0]))
    root_obj_num = int(str(pdf.trailer["/Root"].objgen[0]))
    size_val = int(pdf.trailer["/Size"])

    obj_offset = len(base_bytes)
    inc_obj = (
        f"\n{info_obj_num} 0 obj\n"
        "<< /CreationDate (D:20230510102030+08'00') "
        "/Creator (Word 2021) "
        "/ModDate (D:20230820160000+08'00') "
        "/Producer (Microsoft Word) >>\n"
        "endobj\n"
    ).encode("latin1")
    xref_offset = len(base_bytes) + len(inc_obj)
    inc_xref = (
        f"xref\n"
        f"{info_obj_num} 1\n"
        f"{obj_offset + 1:010d} 00000 n \n"
        f"trailer\n"
        f"<< /Size {size_val} /Root {root_obj_num} 0 R /Info {info_obj_num} 0 R /Prev {prev_xref} >>\n"
        f"startxref\n"
        f"{xref_offset}\n"
        f"%%EOF\n"
    ).encode("latin1")
    path.write_bytes(base_bytes + inc_obj + inc_xref)


def _make_minimal_mp4(path: Path, c_mac: int, m_mac: int) -> None:
    """Build a valid minimal MP4 with ftyp + moov(mvhd v0 + trak(tkhd v0 + mdia(mdhd v1)))."""
    def box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    # mvhd version 0: 1(ver)+3(flags)+4(c)+4(m)+4(scale)+4(dur)+80(rest) = 100 bytes
    mvhd_pl = struct.pack(">I", 0) + struct.pack(">IIII", c_mac, m_mac, 1000, 1000) + b"\x00" * 80
    mvhd = box(b"mvhd", mvhd_pl)

    # tkhd version 0: 4 + 4(c) + 4(m) + 4(id) + 4(res) + 4(dur) + 60 = 84 bytes
    tkhd_pl = struct.pack(">I", 0) + struct.pack(">IIIII", c_mac, m_mac, 1, 0, 1000) + b"\x00" * 60
    tkhd = box(b"tkhd", tkhd_pl)

    # mdhd version 1: 4(ver=1) + 8(c) + 8(m) + 4(scale) + 8(dur) + 4 = 36 bytes
    mdhd_pl = struct.pack(">B3xQQIQI", 1, c_mac, m_mac, 1000, 1000, 0)
    mdhd = box(b"mdhd", mdhd_pl)

    mdia = box(b"mdia", mdhd)
    trak = box(b"trak", tkhd + mdia)
    moov = box(b"moov", mvhd + trak)
    path.write_bytes(ftyp + moov)


def _make_minimal_mp3(path: Path, year_str: str) -> None:
    # Minimal valid MPEG-1 Layer III frame (128kbps, 44.1kHz, 417 bytes)
    frame_hdr = b"\xff\xfb\x90\x00"
    frame = frame_hdr + b"\x00" * 413
    path.write_bytes(frame * 3)
    tags = ID3()
    tags["TDRC"] = TDRC(encoding=3, text=f"{year_str}-05-10 10:00:00")
    tags.save(path)


# ---------------------------------------------------------------------------
# Actual Tests
# ---------------------------------------------------------------------------

def test_win32_fs_files_dirs_readonly_and_copy(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_tree"
    sub_dir = src_dir / "nested"
    sub_dir.mkdir(parents=True)
    f1 = src_dir / "readonly.txt"
    f2 = sub_dir / "child.txt"
    f1.write_text("hello", encoding="utf-8")
    f2.write_text("world", encoding="utf-8")

    # Make f1 readonly to verify set_file_times handles readonly attributes
    orig_attrs = get_file_attributes(f1)
    set_file_attributes(f1, orig_attrs | FILE_ATTRIBUTE_READONLY)

    ts_2024 = TimestampSet(
        created=datetime(2024, 3, 15, 9, 10, 11),
        modified=datetime(2024, 3, 16, 14, 20, 30),
        accessed=datetime(2024, 3, 16, 14, 20, 30),
    )
    set_file_times(f1, ts_2024)
    set_file_times(f2, ts_2024)
    set_file_times(sub_dir, ts_2024)
    set_file_times(src_dir, ts_2024)

    assert get_file_attributes(f1) & FILE_ATTRIBUTE_READONLY
    got_f1 = get_file_times(f1)
    assert got_f1.created.year == 2024 and got_f1.created.month == 3 and got_f1.created.day == 15
    assert got_f1.modified.day == 16

    # Timestamp-preserving copy
    dst_root = tmp_path / "copied_tree"
    copy_res = copy_preserving_timestamps([src_dir], dst_root)
    assert len(copy_res) == 4  # 2 files + 2 dirs
    assert all(r["matched"] for r in copy_res)

    copied_sub = dst_root / "src_tree" / "nested"
    copied_root = dst_root / "src_tree"
    assert get_file_times(copied_sub).created.year == 2024
    assert get_file_times(copied_root).modified.year == 2024


def test_ooxml_docx_deep_clean_and_revisions(tmp_path: Path) -> None:
    docx_p = tmp_path / "report.docx"
    _make_ooxml_docx(
        docx_p,
        created_iso="2023-04-01T08:00:00Z",
        modified_iso="2023-04-02T10:00:00Z",
        comment_iso="2023-04-03T12:00:00Z",
    )
    insp_before = inspect_file(docx_p, old_year_watch="2023")
    assert insp_before.has_warnings
    assert insp_before.revision_dates_count == 1
    assert insp_before.internal_created.year == 2023

    out_dir = tmp_path / "out_docx"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(
        output_mode="output_dir",
        output_dir=out_dir,
        rewrite_ooxml_zip_times=True,
        shift_office_revisions=True,
    )
    plan = [FilePlanItem(inspection=insp_before, computed_target=compute_target_timestamps(insp_before, rule))]
    results = process_batch(plan, rule, opts)
    assert len(results) == 1 and results[0].success
    out_docx = results[0].dst_path

    insp_after = results[0].post_inspection
    assert insp_after is not None
    assert not insp_after.has_warnings
    assert insp_after.internal_created.year == 2024
    assert insp_after.internal_modified.year == 2024

    # Verify every internal ZIP entry in the docx has 2024 DOS & 0x000a timestamps + comments shifted
    with zipfile.ZipFile(out_docx, "r") as zf:
        for zi in zf.infolist():
            assert zi.date_time[0] == 2024
            extra_ts = parse_zip_extra_times(zi.extra)
            assert extra_ts is not None and extra_ts.created.year == 2024
            raw_xml = zf.read(zi.filename)
            assert b"2023" not in raw_xml


def test_ole2_doc_ministream_patch(tmp_path: Path) -> None:
    doc_p = tmp_path / "legacy.doc"
    old_c = datetime(2023, 2, 10, 9, 0, 0)
    old_m = datetime(2023, 2, 12, 16, 30, 0)
    _make_minimal_ole2_doc(doc_p, old_c, old_m)

    # Confirm olefile reads 2023 before
    with olefile.OleFileIO(doc_p) as ole:
        meta = ole.get_metadata()
        assert ensure_local_dt(meta.create_time).year == 2023
        assert ensure_local_dt(meta.last_saved_time).year == 2023

    insp = inspect_file(doc_p, old_year_watch="2023")
    assert insp.detected_format == "Office OLE2 (旧版)"
    assert insp.has_warnings

    out_dir = tmp_path / "out_ole2"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir)
    plan = [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))]
    results = process_batch(plan, rule, opts)
    assert results[0].success
    out_doc = results[0].dst_path

    # Verify olefile still opens cleanly and reads 2024!
    with olefile.OleFileIO(out_doc) as ole:
        meta = ole.get_metadata()
        assert ensure_local_dt(meta.create_time).year == 2024
        assert ensure_local_dt(meta.last_saved_time).year == 2024
        assert ensure_local_dt(meta.last_printed).year == 2024
    assert not results[0].post_inspection.has_warnings


def test_pdf_info_xmp_history_and_producer_preservation(tmp_path: Path) -> None:
    pdf_p = tmp_path / "doc.pdf"
    _make_pdf_with_xmp_and_incremental(pdf_p)
    assert pdf_p.read_bytes().count(b"%%EOF") >= 2

    insp = inspect_file(pdf_p, old_year_watch="2023")
    assert insp.detected_format == "PDF 文档"
    assert insp.revision_dates_count >= 1
    assert insp.has_warnings

    out_dir = tmp_path / "out_pdf"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir, clean_pdf_history=True)
    plan = [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))]
    results = process_batch(plan, rule, opts)
    assert results[0].success

    out_pdf = results[0].dst_path
    raw_out = out_pdf.read_bytes()
    assert raw_out.count(b"%%EOF") == 1
    assert b"2023" not in raw_out

    with pikepdf.open(out_pdf) as p:
        assert str(p.docinfo["/Producer"]) == "Microsoft Word"
        assert str(p.docinfo["/CreationDate"]).startswith("D:2024")
        assert str(p.docinfo["/ModDate"]).startswith("D:2024")
        xmp_raw = bytes(p.Root.Metadata.read_bytes())
        assert b"xmpMM:History" not in xmp_raw
        assert b"2024-" in xmp_raw
    assert not results[0].post_inspection.has_warnings


def test_images_jpeg_png_webp_tiff_lossless(tmp_path: Path) -> None:
    # 1. JPEG with EXIF + GPSDateStamp + APP1 XMP
    jpg_p = tmp_path / "photo.jpg"
    img_rgb = Image.new("RGB", (16, 16), (40, 120, 200))
    buf = io.BytesIO()
    img_rgb.save(buf, format="JPEG", quality=95)
    ed = {
        "0th": {piexif.ImageIFD.DateTime: b"2023:07:01 10:00:00"},
        "Exif": {
            piexif.ExifIFD.DateTimeOriginal: b"2023:07:01 09:50:00",
            piexif.ExifIFD.DateTimeDigitized: b"2023:07:01 09:50:00",
        },
        "GPS": {piexif.GPSIFD.GPSDateStamp: b"2023:07:01"},
        "1st": {},
        "thumbnail": None,
    }
    exif_bytes = piexif.dump(ed)
    j_buf = io.BytesIO()
    piexif.insert(exif_bytes, buf.getvalue(), j_buf)
    raw_j = j_buf.getvalue()
    xmp_body = (
        b"http://ns.adobe.com/xap/1.0/\x00"
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        b'xmlns:xmp="http://ns.adobe.com/xap/1.0/">'
        b'<rdf:Description rdf:about="" xmp:CreateDate="2023-07-01T09:50:00+08:00"/>'
        b"</rdf:RDF></x:xmpmeta>"
    )
    app1_xmp = b"\xff\xe1" + struct.pack(">H", len(xmp_body) + 2) + xmp_body
    jpg_p.write_bytes(raw_j[:2] + app1_xmp + raw_j[2:])

    # 2. PNG with tIME + tEXt Creation Time
    png_p = tmp_path / "pic.png"
    p_buf = io.BytesIO()
    img_rgb.save(p_buf, format="PNG")
    png_bytes = p_buf.getvalue()
    # Insert tIME (2023-07-01) and tEXt before IEND (last 12 bytes)
    t_payload = struct.pack(">HBBBBB", 2023, 7, 1, 10, 0, 0)
    t_chunk = struct.pack(">I", len(t_payload)) + b"tIME" + t_payload + struct.pack(">I", zlib.crc32(b"tIME" + t_payload) & 0xFFFFFFFF)
    txt_payload = b"Creation Time\x002023-07-01T09:50:00+08:00"
    txt_chunk = struct.pack(">I", len(txt_payload)) + b"tEXt" + txt_payload + struct.pack(">I", zlib.crc32(b"tEXt" + txt_payload) & 0xFFFFFFFF)
    png_p.write_bytes(png_bytes[:-12] + t_chunk + txt_chunk + png_bytes[-12:])

    # 3. WebP with EXIF
    webp_p = tmp_path / "shot.webp"
    w_buf = io.BytesIO()
    img_rgb.save(w_buf, format="WEBP", lossless=True)
    piexif.insert(exif_bytes, w_buf.getvalue(), str(webp_p))

    # 4. TIFF
    tif_p = tmp_path / "scan.tif"
    from PIL import TiffImagePlugin
    ifd = TiffImagePlugin.ImageFileDirectory_v2()
    ifd[306] = "2023:07:01 10:00:00"
    img_rgb.save(tif_p, format="TIFF", tiffinfo=ifd)

    out_dir = tmp_path / "out_imgs"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir)

    plan = []
    for p in (jpg_p, png_p, webp_p, tif_p):
        set_file_times(
            p,
            TimestampSet(
                datetime(2023, 7, 1, 9, 50, 0),
                datetime(2023, 7, 1, 10, 0, 0),
                datetime(2023, 7, 1, 10, 0, 0),
            ),
        )
        insp = inspect_file(p, old_year_watch="2023")
        assert insp.has_warnings
        plan.append(FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule)))

    results = process_batch(plan, rule, opts)
    assert all(r.success for r in results)
    for r in results:
        assert not r.post_inspection.has_warnings
        assert r.post_inspection.fs_times.created.year == 2024
        # Confirm Pillow opens every modified image cleanly
        with Image.open(r.dst_path) as check_img:
            assert check_img.size == (16, 16)
        if r.dst_path.suffix == ".png":
            assert b"2023" not in r.dst_path.read_bytes()
        if r.dst_path.suffix == ".jpg":
            assert b"2023" not in r.dst_path.read_bytes()


def test_media_mp4_v0_v1_and_mp3(tmp_path: Path) -> None:
    mp4_p = tmp_path / "clip.mp4"
    # 2023-05-10 12:00:00 UTC in Mac epoch (1904-01-01)
    mac_2023 = int(datetime(2023, 5, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()) + 2082844800
    _make_minimal_mp4(mp4_p, mac_2023, mac_2023)

    mp3_p = tmp_path / "audio.mp3"
    _make_minimal_mp3(mp3_p, "2023")

    for p in (mp4_p, mp3_p):
        set_file_times(
            p,
            TimestampSet(
                datetime(2023, 5, 10, 12, 0, 0),
                datetime(2023, 5, 10, 12, 0, 0),
                datetime(2023, 5, 10, 12, 0, 0),
            ),
        )

    out_dir = tmp_path / "out_media"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir)

    plan = []
    for p in (mp4_p, mp3_p):
        insp = inspect_file(p, old_year_watch="2023")
        assert insp.has_warnings
        plan.append(FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule)))

    results = process_batch(plan, rule, opts)
    assert all(r.success for r in results)
    for r in results:
        assert not r.post_inspection.has_warnings
        assert r.post_inspection.internal_created.year == 2024


def test_zip_ntfs_pack_extract_and_rewrite_existing_zip(tmp_path: Path) -> None:
    src_folder = tmp_path / "archive_src"
    nested = src_folder / "sub"
    nested.mkdir(parents=True)
    f_a = src_folder / "文件A.txt"
    f_b = nested / "文件B.txt"
    f_a.write_text("alpha", encoding="utf-8")
    f_b.write_text("beta", encoding="utf-8")

    t_2024_a = TimestampSet(
        created=datetime(2024, 1, 10, 8, 15, 20),
        modified=datetime(2024, 2, 11, 17, 30, 40),
        accessed=datetime(2024, 2, 11, 17, 30, 40),
    )
    t_2024_b = TimestampSet(
        created=datetime(2024, 4, 5, 9, 0, 0),
        modified=datetime(2024, 4, 6, 10, 0, 0),
        accessed=datetime(2024, 4, 6, 10, 0, 0),
    )
    set_file_times(f_a, t_2024_a)
    set_file_times(f_b, t_2024_b)
    set_file_times(nested, t_2024_b)
    set_file_times(src_folder, t_2024_a)

    zip_p = tmp_path / "out.zip"
    create_preserving_zip([src_folder], zip_p)

    # Verify archive's own timestamp synced to latest item (2024-04-06)
    zip_self_ts = get_file_times(zip_p)
    assert zip_self_ts.modified.year == 2024 and zip_self_ts.modified.month == 4

    # Verify 0x000a + 0x5455 headers present
    with zipfile.ZipFile(zip_p, "r") as zf:
        for zi in zf.infolist():
            assert struct.pack("<H", NTFS_EXTRA_ID) in zi.extra
            assert struct.pack("<H", UT_EXTRA_ID) in zi.extra
            assert parse_zip_extra_times(zi.extra) is not None

    # Extract to brand new directory and verify BOTH Creation & Modification times restored!
    ext_dir = tmp_path / "extracted"
    ext_res = extract_preserving_zip(zip_p, ext_dir)
    assert len(ext_res) == 4
    assert all(r["matched"] for r in ext_res)

    restored_a = get_file_times(ext_dir / "archive_src" / "文件A.txt")
    assert restored_a.created.year == 2024 and restored_a.created.month == 1 and restored_a.created.day == 10
    assert restored_a.modified.month == 2 and restored_a.modified.day == 11
    restored_sub = get_file_times(ext_dir / "archive_src" / "sub")
    assert restored_sub.created.year == 2024 and restored_sub.created.month == 4

    # Also test rewriting an existing 2023 ZIP file via processor
    old_zip = tmp_path / "legacy.zip"
    with zipfile.ZipFile(old_zip, "w") as zf:
        zi = zipfile.ZipInfo("old.txt", date_time=(2023, 8, 8, 12, 0, 0))
        zf.writestr(zi, b"old data")
    set_file_times(
        old_zip,
        TimestampSet(datetime(2023, 8, 8, 12, 0, 0), datetime(2023, 8, 8, 12, 0, 0), datetime(2023, 8, 8, 12, 0, 0)),
    )
    insp_zip = inspect_file(old_zip, old_year_watch="2023")
    assert insp_zip.has_warnings
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=tmp_path / "out_zips")
    res_zip = process_batch(
        [FilePlanItem(inspection=insp_zip, computed_target=compute_target_timestamps(insp_zip, rule))],
        rule,
        opts,
    )
    assert res_zip[0].success and not res_zip[0].post_inspection.has_warnings


def test_rule_engine_all_modes_and_smart_baseline(tmp_path: Path) -> None:
    # Simulate Windows copy-reset: NTFS CreationTime is 2026 while LastWriteTime is 2023
    f = tmp_path / "copied_from_2023.txt"
    f.write_text("data", encoding="utf-8")
    set_file_times(
        f,
        TimestampSet(
            created=datetime(2026, 11, 24, 15, 0, 0),
            modified=datetime(2023, 9, 15, 10, 20, 30),
            accessed=datetime(2026, 11, 24, 15, 0, 0),
        ),
    )
    insp = inspect_file(f, old_year_watch="2023")

    # 1. YEAR_REPLACE with smart_baseline=True -> fixes 2026 creation time to 2024-09-15!
    rule_yr = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, smart_baseline=True)
    ts_yr = compute_target_timestamps(insp, rule_yr)
    assert ts_yr.created.year == 2024 and ts_yr.created.month == 9 and ts_yr.created.day == 15
    assert ts_yr.modified.year == 2024 and ts_yr.modified.month == 9 and ts_yr.modified.day == 15

    # 2. Leap year Feb 29 -> 2023-02-28
    f_leap = tmp_path / "leap.txt"
    f_leap.write_text("leap", encoding="utf-8")
    set_file_times(
        f_leap,
        TimestampSet(
            datetime(2024, 2, 29, 12, 0, 0),
            datetime(2024, 2, 29, 12, 0, 0),
            datetime(2024, 2, 29, 12, 0, 0),
        ),
    )
    insp_leap = inspect_file(f_leap, old_year_watch="2024")
    ts_leap = compute_target_timestamps(
        insp_leap, TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2023)
    )
    assert ts_leap.created.month == 2 and ts_leap.created.day == 28

    # 3. TIME_SHIFT
    rule_shift = TimeRule(mode=RuleMode.TIME_SHIFT, shift_years=1, shift_days=5, shift_hours=2)
    ts_shift = compute_target_timestamps(insp, rule_shift)
    assert ts_shift.modified.year == 2024 and ts_shift.modified.day == 20 and ts_shift.modified.hour == 12

    # 4. FIXED with created > modified -> clamped when enforce_order=True
    rule_fixed = TimeRule(
        mode=RuleMode.FIXED,
        fixed_created=datetime(2024, 6, 10, 12, 0, 0),
        fixed_modified=datetime(2024, 6, 10, 10, 0, 0),
        fixed_accessed=datetime(2024, 6, 10, 9, 0, 0),
        enforce_order=True,
    )
    ts_fixed = compute_target_timestamps(insp, rule_fixed)
    assert ts_fixed.created <= ts_fixed.modified <= ts_fixed.accessed

    # 5. RANDOM_RANGE with working hours & weekdays
    rule_rand = TimeRule(
        mode=RuleMode.RANDOM_RANGE,
        rand_start=datetime(2024, 5, 1, 0, 0, 0),
        rand_end=datetime(2024, 5, 31, 23, 59, 59),
        rand_work_hours_only=True,
        rand_work_start=time(9, 0, 0),
        rand_work_end=time(18, 0, 0),
        rand_weekdays_only=True,
        rand_max_gap_minutes=60,
    )
    rng = random.Random(42)
    for _ in range(10):
        ts_r = compute_target_timestamps(insp, rule_rand, rng=rng)
        assert ts_r.created.weekday() < 5
        assert 9 <= ts_r.created.hour <= 18
        assert ts_r.created <= ts_r.modified <= ts_r.accessed


def test_in_place_backup_and_one_click_rollback(tmp_path: Path) -> None:
    work_dir = tmp_path / "inplace"
    work_dir.mkdir()
    doc_p = work_dir / "contract.docx"
    _make_ooxml_docx(doc_p, "2023-03-01T10:00:00Z", "2023-03-02T15:00:00Z")
    orig_ts = TimestampSet(
        datetime(2023, 3, 1, 18, 0, 0),
        datetime(2023, 3, 2, 23, 0, 0),
        datetime(2023, 3, 2, 23, 0, 0),
    )
    set_file_times(doc_p, orig_ts)
    set_file_times(work_dir, orig_ts)
    orig_bytes = doc_p.read_bytes()

    bak_mgr = BackupManager(tmp_path / "backups")
    insp = inspect_file(doc_p, old_year_watch="2023")
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="in_place", create_backup=True, sync_folder_times=True)
    plan = [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))]

    results = process_batch(plan, rule, opts, backup_mgr=bak_mgr)
    assert results[0].success
    assert get_file_times(doc_p).created.year == 2024
    assert get_file_times(work_dir).created.year == 2024

    batches = bak_mgr.list_backups()
    assert len(batches) == 1
    bak_mgr.restore_backup(batches[0].batch_id)

    assert doc_p.read_bytes() == orig_bytes
    assert get_file_times(doc_p).created.year == 2023
    assert get_file_times(work_dir).created.year == 2023


def test_gui_headless_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    doc_p = tmp_path / "ui_test.docx"
    _make_ooxml_docx(doc_p, "2023-05-01T10:00:00Z", "2023-05-01T12:00:00Z")
    set_file_times(
        doc_p,
        TimestampSet(
            datetime(2023, 5, 1, 18, 0, 0),
            datetime(2023, 5, 1, 20, 0, 0),
            datetime(2023, 5, 1, 20, 0, 0),
        ),
    )

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    win.scan_paths_sync([doc_p])
    assert win.drop_table.rowCount() == 1
    assert win.drop_table.plan_items[0].effective_target.created.year == 2024

    # Switch to Time Shift mode in RulePanel and confirm preview updates
    win.rule_panel.mode_group.button(1).click()
    win.rule_panel.spin_shift_years.setValue(2)
    assert win.drop_table.plan_items[0].effective_target.created.year == 2025
    win.close()


def test_copy_plan_offset_jitter_and_metadata_sync(tmp_path: Path) -> None:
    src_root = tmp_path / "proj_2023"
    sub_dir = src_root / "sub"
    empty_dir = src_root / "empty_sub"
    sub_dir.mkdir(parents=True)
    empty_dir.mkdir(parents=True)

    # All files start with identical 2023 timestamps (created == modified)
    same_dt = datetime(2023, 6, 15, 10, 0, 0)
    same_ts = TimestampSet(created=same_dt, modified=same_dt, accessed=same_dt)

    docx_p = src_root / "report.docx"
    _make_ooxml_docx(docx_p, "2023-06-15T02:00:00Z", "2023-06-15T02:00:00Z")
    pdf_p = sub_dir / "spec.pdf"
    _make_pdf_with_xmp_and_incremental(pdf_p)
    txt_p = sub_dir / "notes.txt"
    txt_p.write_text("hello", encoding="utf-8")

    for p in (docx_p, pdf_p, txt_p, empty_dir, sub_dir, src_root):
        set_file_times(p, same_ts)

    dst_root = tmp_path / "copied_2024"
    opts = CopyOptions(
        mode=CopyTimeMode.OFFSET_JITTER,
        preserve_structure=True,
        sync_internal_metadata=True,
        shift_years=1,
        spread=SpreadConfig(
            jitter_seconds=600,
            avoid_duplicate_seconds=True,
            auto_edit_gap=True,
            edit_gap_min_seconds=60,
            edit_gap_max_seconds=900,
            realistic_folder_times=True,
            folder_lead_min_seconds=5,
            folder_lead_max_seconds=60,
            folder_lag_min_seconds=0,
            folder_lag_max_seconds=30,
        ),
    )

    plan = build_copy_plan([src_root], dst_root, opts, rng=random.Random(123))
    res = execute_copy_plan(plan, opts)
    assert all(r["matched"] for r in res)

    file_results = [r for r in res if not r["is_dir"]]
    assert len(file_results) == 3

    created_secs = {int(r["dst_times"].created.timestamp()) for r in file_results}
    modified_secs = {int(r["dst_times"].modified.timestamp()) for r in file_results}
    assert len(created_secs) == 3
    assert len(modified_secs) == 3

    for r in file_results:
        ts = r["dst_times"]
        assert ts.created.year == 2024
        assert ts.created < ts.modified

    # Verify internal metadata of copied .docx and .pdf matches jittered NTFS timestamps
    dst_docx = dst_root / "proj_2023" / "report.docx"
    insp_docx = inspect_file(dst_docx, old_year_watch="2023")
    assert insp_docx.internal_created.year == 2024
    assert abs((insp_docx.internal_created - insp_docx.fs_times.created).total_seconds()) < 2.0
    assert not insp_docx.has_warnings

    dst_pdf = dst_root / "proj_2023" / "sub" / "spec.pdf"
    insp_pdf = inspect_file(dst_pdf, old_year_watch="2023")
    assert insp_pdf.internal_created.year == 2024
    assert abs((insp_pdf.internal_created - insp_pdf.fs_times.created).total_seconds()) < 2.0
    assert not insp_pdf.has_warnings

    # Verify realistic bottom-up folder causal hierarchy
    root_ts = get_file_times(dst_root / "proj_2023")
    sub_ts = get_file_times(dst_root / "proj_2023" / "sub")
    sub_files = [
        get_file_times(dst_root / "proj_2023" / "sub" / "spec.pdf"),
        get_file_times(dst_root / "proj_2023" / "sub" / "notes.txt"),
    ]
    earliest_sub_file = min(t.created for t in sub_files)
    latest_sub_file = max(t.modified for t in sub_files)
    assert sub_ts.created < earliest_sub_file
    assert sub_ts.modified >= latest_sub_file
    assert root_ts.created < sub_ts.created
    assert root_ts.modified >= sub_ts.modified


def test_copy_plan_sequential_step_random_and_exact(tmp_path: Path) -> None:
    src_dir = tmp_path / "seq_src"
    src_dir.mkdir()
    names = ["file10.txt", "file2.txt", "file1.txt"]
    orig_dt = datetime(2023, 5, 10, 9, 0, 0)
    orig_ts = TimestampSet(orig_dt, orig_dt, orig_dt)
    for nm in names:
        p = src_dir / nm
        p.write_text(nm, encoding="utf-8")
        set_file_times(p, orig_ts)
    set_file_times(src_dir, orig_ts)

    # 1. SEQUENTIAL_STEP natural sort (file1 < file2 < file10)
    dst_seq = tmp_path / "dst_seq"
    opts_seq = CopyOptions(
        mode=CopyTimeMode.SEQUENTIAL_STEP,
        use_custom_start=True,
        custom_start=datetime(2024, 5, 20, 9, 0, 0),
        spread=SpreadConfig(
            step_min_seconds=120,
            step_max_seconds=300,
            sort_by="name",
            avoid_duplicate_seconds=True,
            realistic_folder_times=True,
        ),
    )
    plan_seq = build_copy_plan([src_dir], dst_seq, opts_seq, rng=random.Random(7))
    execute_copy_plan(plan_seq, opts_seq)
    t1 = get_file_times(dst_seq / "seq_src" / "file1.txt").created
    t2 = get_file_times(dst_seq / "seq_src" / "file2.txt").created
    t10 = get_file_times(dst_seq / "seq_src" / "file10.txt").created
    assert t1 < t2 < t10
    assert 120 <= (t2 - t1).total_seconds() <= 300
    assert 120 <= (t10 - t2).total_seconds() <= 300

    # 2. RANDOM_RANGE ascending inside working hours
    dst_rnd = tmp_path / "dst_rnd"
    opts_rnd = CopyOptions(
        mode=CopyTimeMode.RANDOM_RANGE,
        rand_start=datetime(2024, 6, 3, 9, 0, 0),
        rand_end=datetime(2024, 6, 7, 18, 0, 0),
        rand_work_hours_only=True,
        rand_work_start=time(9, 0, 0),
        rand_work_end=time(18, 0, 0),
        rand_weekdays_only=True,
        rand_sort_ascending=True,
    )
    plan_rnd = build_copy_plan([src_dir], dst_rnd, opts_rnd, rng=random.Random(11))
    execute_copy_plan(plan_rnd, opts_rnd)
    r1 = get_file_times(dst_rnd / "seq_src" / "file1.txt").created
    r2 = get_file_times(dst_rnd / "seq_src" / "file2.txt").created
    r10 = get_file_times(dst_rnd / "seq_src" / "file10.txt").created
    assert r1 < r2 < r10
    for ts in (r1, r2, r10):
        assert ts.weekday() < 5
        assert 9 <= ts.hour <= 18

    # 3. EXACT 1:1 mode preserves exact bytes & timestamps
    dst_ex = tmp_path / "dst_ex"
    opts_ex = CopyOptions(mode=CopyTimeMode.EXACT)
    plan_ex = build_copy_plan([src_dir], dst_ex, opts_ex)
    execute_copy_plan(plan_ex, opts_ex)
    assert get_file_times(dst_ex / "seq_src" / "file1.txt").created == orig_ts.created
    assert get_file_times(dst_ex / "seq_src").created == orig_ts.created


def test_batch_dispersion_and_year_boundary_guard(tmp_path: Path) -> None:
    files = []
    for nm in ("a.txt", "b.txt", "c.txt"):
        p = tmp_path / nm
        p.write_text(nm, encoding="utf-8")
        # Place right near Jan 1 2023 midnight to test year-boundary clamping
        dt = datetime(2023, 1, 1, 0, 0, 10)
        set_file_times(p, TimestampSet(dt, dt, dt))
        files.append(inspect_file(p, old_year_watch="2023"))

    # YEAR_REPLACE + JITTER + auto_edit_gap must stay inside 2024 and never leak to 2023
    rule = TimeRule(
        mode=RuleMode.YEAR_REPLACE,
        target_year=2024,
        spread=SpreadConfig(
            spread_mode=SpreadMode.JITTER,
            jitter_seconds=3600,
            avoid_duplicate_seconds=True,
            auto_edit_gap=True,
            edit_gap_min_seconds=60,
            edit_gap_max_seconds=300,
            realistic_folder_times=True,
        ),
    )
    targets = compute_batch_targets(files, rule, rng=random.Random(99))
    assert len({int(t.created.timestamp()) for t in targets}) == 3
    assert len({int(t.modified.timestamp()) for t in targets}) == 3
    for t in targets:
        assert t.created.year == 2024
        assert t.modified.year == 2024
        assert t.created < t.modified

    # Folder lead near 2024-01-01 00:00:02 must clamp to 2024-01-01 00:00:00, never 2023
    edge_file = tmp_path / "edge.txt"
    edge_ts = TimestampSet(
        datetime(2024, 1, 1, 0, 0, 2),
        datetime(2024, 12, 31, 23, 59, 55),
        datetime(2024, 12, 31, 23, 59, 55),
    )
    derived = derive_realistic_folder_times(
        {tmp_path: [edge_file]},
        {edge_file: edge_ts},
        {},
        SpreadConfig(
            avoid_duplicate_seconds=True,
            realistic_folder_times=True,
            folder_lead_min_seconds=30,
            folder_lead_max_seconds=60,
            folder_lag_min_seconds=20,
            folder_lag_max_seconds=30,
        ),
        rng=random.Random(5),
    )
    assert derived[tmp_path].created.year == 2024
    assert derived[tmp_path].modified.year == 2024

    # YEAR_REPLACE + SEQUENTIAL_STEP
    rule_seq = TimeRule(
        mode=RuleMode.YEAR_REPLACE,
        target_year=2024,
        spread=SpreadConfig(
            spread_mode=SpreadMode.SEQUENTIAL_STEP,
            step_min_seconds=60,
            step_max_seconds=120,
            avoid_duplicate_seconds=True,
        ),
    )
    seq_targets = compute_batch_targets(files, rule_seq, rng=random.Random(3))
    assert seq_targets[0].created < seq_targets[1].created < seq_targets[2].created


def test_gui_copy_tab_preview_and_rule_spread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    QApplication.instance() or QApplication([])

    src_dir = tmp_path / "gui_copy_src"
    src_dir.mkdir()
    for nm in ("doc1.txt", "doc2.txt"):
        p = src_dir / nm
        p.write_text(nm, encoding="utf-8")
        dt = datetime(2023, 4, 10, 10, 0, 0)
        set_file_times(p, TimestampSet(dt, dt, dt))

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))

    # CopyTab: add folder, switch to Offset+Jitter, verify preview & re-roll
    ct = win.page_copy
    ct.src_list.add_paths([src_dir])
    ct._on_paths_added([src_dir])
    ct.mode_group.button(1).click()  # OFFSET_JITTER
    ct.spin_off_y.setValue(1)
    ct.spin_jit_val.setValue(120)
    ct.combo_jit_unit.setCurrentIndex(0)  # seconds
    assert ct.res_table.rowCount() == 3  # 1 dir + 2 files
    first_planned = [e.planned_times.created for e in ct._current_plan]
    assert all(dt.year == 2024 for dt in first_planned)
    ct.btn_reroll.click()
    second_planned = [e.planned_times.created for e in ct._current_plan]
    assert first_planned != second_planned

    # MainWindow RulePanel spread integration
    win.scan_paths_sync([src_dir])
    win.rule_panel.combo_spread.setCurrentIndex(2)  # SEQUENTIAL_STEP
    t_a = win.drop_table.plan_items[0].effective_target.created
    t_b = win.drop_table.plan_items[1].effective_target.created
    assert t_a != t_b and t_a.year == 2024 and t_b.year == 2024
    win.close()


def test_partial_replace_precisions_and_edge_cases(tmp_path: Path) -> None:
    f = tmp_path / "sample.txt"
    f.write_text("hello", encoding="utf-8")
    set_file_times(
        f,
        TimestampSet(
            created=datetime(2022, 3, 10, 8, 15, 12),
            modified=datetime(2022, 8, 20, 16, 40, 49),
            accessed=datetime(2022, 8, 20, 16, 40, 49),
        ),
    )
    insp = inspect_file(f, old_year_watch="2022")

    # All 5 cumulative prefix precisions preserving remaining lower fields
    cases = [
        (
            ReplacePrecision.YEAR,
            datetime(2024, 3, 10, 8, 15, 12),
            datetime(2024, 8, 20, 16, 40, 49),
        ),
        (
            ReplacePrecision.YEAR_MONTH,
            datetime(2024, 11, 10, 8, 15, 12),
            datetime(2024, 11, 20, 16, 40, 49),
        ),
        (
            ReplacePrecision.DATE,
            datetime(2024, 11, 15, 8, 15, 12),
            datetime(2024, 11, 15, 16, 40, 49),
        ),
        (
            ReplacePrecision.DATE_HOUR,
            datetime(2024, 11, 15, 14, 15, 12),
            datetime(2024, 11, 15, 14, 40, 49),
        ),
        (
            ReplacePrecision.DATE_HOUR_MINUTE,
            datetime(2024, 11, 15, 14, 30, 12),
            datetime(2024, 11, 15, 14, 30, 49),
        ),
    ]
    for prec, exp_c, exp_m in cases:
        rule = TimeRule(
            mode=RuleMode.YEAR_REPLACE,
            replace_precision=prec,
            target_year=2024,
            target_month=11,
            target_day=15,
            target_hour=14,
            target_minute=30,
        )
        ts = compute_target_timestamps(insp, rule)
        assert ts.created == ensure_local_dt(exp_c)
        assert ts.modified == ensure_local_dt(exp_m)
        assert ts.accessed == ensure_local_dt(exp_m)

    # Month-end day overflow clamping for YEAR_MONTH
    jan31 = ensure_local_dt(datetime(2023, 1, 31, 11, 22, 33))
    assert safe_replace_partial(
        jan31,
        TimeRule(replace_precision=ReplacePrecision.YEAR_MONTH, target_year=2024, target_month=2),
    ) == ensure_local_dt(datetime(2024, 2, 29, 11, 22, 33))
    assert safe_replace_partial(
        jan31,
        TimeRule(replace_precision=ReplacePrecision.YEAR_MONTH, target_year=2023, target_month=2),
    ) == ensure_local_dt(datetime(2023, 2, 28, 11, 22, 33))
    assert safe_replace_partial(
        jan31,
        TimeRule(replace_precision=ReplacePrecision.YEAR_MONTH, target_year=2024, target_month=4),
    ) == ensure_local_dt(datetime(2024, 4, 30, 11, 22, 33))

    # Order inversion: 2022-03-25 created vs 2022-08-05 modified -> 2024-05-25 > 2024-05-05
    f_inv = tmp_path / "inverted.txt"
    f_inv.write_text("inv", encoding="utf-8")
    set_file_times(
        f_inv,
        TimestampSet(
            created=datetime(2022, 3, 25, 8, 15, 42),
            modified=datetime(2022, 8, 5, 16, 40, 19),
            accessed=datetime(2022, 8, 5, 16, 40, 19),
        ),
    )
    insp_inv = inspect_file(f_inv, old_year_watch="2022")
    ts_clamped = compute_target_timestamps(
        insp_inv,
        TimeRule(
            mode=RuleMode.YEAR_REPLACE,
            replace_precision=ReplacePrecision.YEAR_MONTH,
            target_year=2024,
            target_month=5,
            enforce_order=True,
        ),
    )
    assert ts_clamped.created == ensure_local_dt(datetime(2024, 5, 25, 8, 15, 42))
    assert ts_clamped.modified == ts_clamped.created
    assert ts_clamped.accessed == ts_clamped.created

    ts_unclamped = compute_target_timestamps(
        insp_inv,
        TimeRule(
            mode=RuleMode.YEAR_REPLACE,
            replace_precision=ReplacePrecision.YEAR_MONTH,
            target_year=2024,
            target_month=5,
            enforce_order=False,
        ),
    )
    assert ts_unclamped.created > ts_unclamped.modified
    assert ts_unclamped.modified == ensure_local_dt(datetime(2024, 5, 5, 16, 40, 19))

    # shift_single_datetime across precisions + clamping against target_modified
    ceiling = ensure_local_dt(datetime(2024, 12, 31, 23, 59, 59))
    assert shift_single_datetime(
        jan31,
        ceiling,
        TimeRule(replace_precision=ReplacePrecision.YEAR_MONTH, target_year=2024, target_month=2),
    ) == ensure_local_dt(datetime(2024, 2, 29, 11, 22, 33))
    assert shift_single_datetime(
        jan31,
        ceiling,
        TimeRule(
            replace_precision=ReplacePrecision.DATE_HOUR_MINUTE,
            target_year=2024,
            target_month=5,
            target_day=20,
            target_hour=14,
            target_minute=30,
        ),
    ) == ensure_local_dt(datetime(2024, 5, 20, 14, 30, 33))
    tight_mod = ensure_local_dt(datetime(2024, 5, 20, 14, 30, 20))
    assert (
        shift_single_datetime(
            jan31,
            tight_mod,
            TimeRule(
                replace_precision=ReplacePrecision.DATE_HOUR_MINUTE,
                target_year=2024,
                target_month=5,
                target_day=20,
                target_hour=14,
                target_minute=30,
                enforce_order=True,
            ),
        )
        == tight_mod
    )

    # End-to-end OOXML process_batch with shift_office_revisions=True under DATE_HOUR_MINUTE
    doc_p = tmp_path / "comment_partial.docx"
    _make_ooxml_docx(
        doc_p,
        "2023-04-10T02:10:05Z",
        "2023-06-15T08:20:45Z",
        comment_iso="2023-05-01T04:12:18Z",
    )
    insp_doc = inspect_file(doc_p, old_year_watch="2023")
    rule_doc = TimeRule(
        mode=RuleMode.YEAR_REPLACE,
        replace_precision=ReplacePrecision.DATE_HOUR_MINUTE,
        target_year=2024,
        target_month=7,
        target_day=8,
        target_hour=15,
        target_minute=25,
        old_year_watch="2023",
    )
    out_dir = tmp_path / "out_doc"
    opts_doc = ProcessOptions(
        output_mode="output_dir",
        output_dir=out_dir,
        shift_office_revisions=True,
    )
    res = process_batch(
        [FilePlanItem(inspection=insp_doc)],
        rule_doc,
        opts_doc,
    )
    assert res[0].success
    post_insp = res[0].post_inspection
    assert post_insp is not None
    assert not post_insp.has_warnings
    rev_findings = [fn for fn in post_insp.findings if fn.layer == "Office 批注/修订日期"]
    assert len(rev_findings) == 1
    rev_dt = rev_findings[0].parsed_dt
    assert rev_dt is not None
    assert (rev_dt.year, rev_dt.month, rev_dt.day, rev_dt.hour, rev_dt.minute) == (
        2024,
        7,
        8,
        15,
        25,
    )
    assert rev_dt.second == 18


def test_partial_replace_dispersion_and_folder_bounds(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    sub_dir = work_dir / "sub"
    sub_dir.mkdir(parents=True)
    boundary_dts = [
        datetime(2023, 5, 1, 0, 0, 5),
        datetime(2023, 5, 15, 14, 30, 55),
        datetime(2023, 5, 31, 23, 59, 55),
        datetime(2023, 5, 20, 14, 30, 12),
    ]
    inspections = []
    for idx, dt in enumerate(boundary_dts):
        p = (work_dir if idx == 0 else sub_dir) / f"item_{idx}.txt"
        p.write_text(f"item {idx}", encoding="utf-8")
        set_file_times(p, TimestampSet(dt, dt, dt))
        inspections.append(inspect_file(p, old_year_watch="2023"))

    prec_configs = [
        (ReplacePrecision.YEAR_MONTH, 2024, 2, 1, 9, 0),
        (ReplacePrecision.DATE, 2024, 5, 20, 9, 0),
        (ReplacePrecision.DATE_HOUR, 2024, 5, 20, 14, 0),
        (ReplacePrecision.DATE_HOUR_MINUTE, 2024, 5, 20, 14, 30),
    ]
    for spread_mode in (SpreadMode.JITTER, SpreadMode.SEQUENTIAL_STEP):
        for prec, yr, mo, dy, hr, mi in prec_configs:
            rule = TimeRule(
                mode=RuleMode.YEAR_REPLACE,
                replace_precision=prec,
                target_year=yr,
                target_month=mo,
                target_day=dy,
                target_hour=hr,
                target_minute=mi,
                spread=SpreadConfig(
                    spread_mode=spread_mode,
                    jitter_seconds=7200,
                    step_min_seconds=5,
                    step_max_seconds=120,
                    avoid_duplicate_seconds=True,
                    auto_edit_gap=True,
                    edit_gap_min_seconds=10,
                    edit_gap_max_seconds=60,
                    realistic_folder_times=True,
                ),
            )
            min_b, max_b = get_replace_precision_bounds(rule)
            targets = compute_batch_targets(inspections, rule, rng=random.Random(17))
            assert len({int(t.created.timestamp()) for t in targets}) == len(inspections)
            assert len({int(t.modified.timestamp()) for t in targets}) == len(inspections)
            for t in targets:
                assert min_b <= t.created <= t.modified <= max_b

    # Verify process_batch realistic folder times stay inside DATE_HOUR_MINUTE bounds
    out_dir = tmp_path / "out_hm"
    rule_hm = TimeRule(
        mode=RuleMode.YEAR_REPLACE,
        replace_precision=ReplacePrecision.DATE_HOUR_MINUTE,
        target_year=2024,
        target_month=5,
        target_day=20,
        target_hour=14,
        target_minute=30,
        spread=SpreadConfig(
            spread_mode=SpreadMode.JITTER,
            jitter_seconds=120,
            avoid_duplicate_seconds=True,
            realistic_folder_times=True,
            folder_lead_min_seconds=10,
            folder_lead_max_seconds=30,
            folder_lag_min_seconds=10,
            folder_lag_max_seconds=30,
        ),
    )
    hm_min, hm_max = get_replace_precision_bounds(rule_hm)
    opts_hm = ProcessOptions(
        output_mode="output_dir",
        output_dir=out_dir,
        sync_folder_times=True,
        preserve_folder_structure=True,
    )
    items = [FilePlanItem(inspection=insp) for insp in inspections]
    results = process_batch(items, rule_hm, opts_hm, rng=random.Random(21))
    assert all(r.success for r in results)

    for folder in (out_dir, out_dir / "sub"):
        fts = get_file_times(folder)
        assert hm_min <= fts.created <= fts.modified <= hm_max


def test_gui_partial_replace_controls_and_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    QApplication.instance() or QApplication([])

    f = tmp_path / "gui_partial.txt"
    f.write_text("gui", encoding="utf-8")
    set_file_times(
        f,
        TimestampSet(
            created=datetime(2023, 3, 10, 8, 15, 12),
            modified=datetime(2023, 8, 20, 16, 40, 49),
            accessed=datetime(2023, 8, 20, 16, 40, 49),
        ),
    )

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    win.scan_paths_sync([f])
    rp = win.rule_panel

    # Default precision is YEAR: only year row visible
    assert rp.combo_replace_precision.currentData() == ReplacePrecision.YEAR.value
    assert not rp.spin_target_year.isHidden()
    assert rp.spin_target_month.isHidden()
    assert rp.spin_target_day.isHidden()
    assert rp.spin_target_hour.isHidden()
    assert rp.spin_target_minute.isHidden()

    # Check dynamic visibility across all 5 precision modes
    expected_vis = [
        (0, False, True, True, True, True),
        (1, False, False, True, True, True),
        (2, False, False, False, True, True),
        (3, False, False, False, False, True),
        (4, False, False, False, False, False),
    ]
    for idx, h_y, h_mo, h_d, h_h, h_mi in expected_vis:
        rp.combo_replace_precision.setCurrentIndex(idx)
        assert rp.spin_target_year.isHidden() is h_y
        assert rp.spin_target_month.isHidden() is h_mo
        assert rp.spin_target_day.isHidden() is h_d
        assert rp.spin_target_hour.isHidden() is h_h
        assert rp.spin_target_minute.isHidden() is h_mi

    # Dynamic month-end max-day clamping
    rp.combo_replace_precision.setCurrentIndex(2)  # DATE
    rp.spin_target_year.setValue(2024)
    rp.spin_target_month.setValue(1)
    rp.spin_target_day.setValue(31)
    assert rp.spin_target_day.maximum() == 31
    assert rp.spin_target_day.value() == 31

    rp.spin_target_month.setValue(2)
    assert rp.spin_target_day.maximum() == 29
    assert rp.spin_target_day.value() == 29

    rp.spin_target_year.setValue(2023)
    assert rp.spin_target_day.maximum() == 28
    assert rp.spin_target_day.value() == 28

    rp.spin_target_month.setValue(4)
    assert rp.spin_target_day.maximum() == 30
    rp.spin_target_day.setValue(30)
    assert rp.spin_target_day.value() == 30

    # Live preview updates across all 5 precisions
    rp.spin_target_year.setValue(2025)
    rp.spin_target_month.setValue(11)
    rp.spin_target_day.setValue(15)
    rp.spin_target_hour.setValue(14)
    rp.spin_target_minute.setValue(30)

    preview_expectations = [
        (0, datetime(2025, 3, 10, 8, 15, 12), datetime(2025, 8, 20, 16, 40, 49)),
        (1, datetime(2025, 11, 10, 8, 15, 12), datetime(2025, 11, 20, 16, 40, 49)),
        (2, datetime(2025, 11, 15, 8, 15, 12), datetime(2025, 11, 15, 16, 40, 49)),
        (3, datetime(2025, 11, 15, 14, 15, 12), datetime(2025, 11, 15, 14, 40, 49)),
        (4, datetime(2025, 11, 15, 14, 30, 12), datetime(2025, 11, 15, 14, 30, 49)),
    ]
    for idx, exp_c, exp_m in preview_expectations:
        rp.combo_replace_precision.setCurrentIndex(idx)
        tgt = win.drop_table.plan_items[0].effective_target
        assert tgt is not None
        assert tgt.created == ensure_local_dt(exp_c)
        assert tgt.modified == ensure_local_dt(exp_m)

    win.close()


def test_gui_refactored_layout_and_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import Qt

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    QApplication.instance() or QApplication([])

    f1 = tmp_path / "alpha.txt"
    f2 = tmp_path / "beta.txt"
    f1.write_text("a", encoding="utf-8")
    f2.write_text("b", encoding="utf-8")
    dt_old = datetime(2023, 5, 10, 9, 0, 0)
    set_file_times(f1, TimestampSet(dt_old, dt_old, dt_old))
    set_file_times(f2, TimestampSet(dt_old, dt_old, dt_old))

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))

    # Window sizing & top 4-tab navigation
    assert win.width() == 1120 and win.height() == 700
    assert win.minimumWidth() == 920 and win.minimumHeight() == 600
    for idx in range(4):
        win.nav_group.button(idx).click()
        assert win.stack.currentIndex() == idx
    win.nav_group.button(0).click()

    # DropTable 5-column layout, empty state overlay, and tri-state header checkbox
    dt = win.drop_table
    assert dt.columnCount() == 5
    assert not dt.empty_overlay.isHidden()
    assert dt.check_header.check_state() == Qt.CheckState.Unchecked

    win.scan_paths_sync([f1, f2])
    assert dt.rowCount() == 2
    assert dt.empty_overlay.isHidden()
    assert dt.check_header.check_state() == Qt.CheckState.Checked

    # Partial check -> PartiallyChecked; header click unchecks all then checks all
    dt.item(0, dt.COL_CHECK).setCheckState(Qt.CheckState.Unchecked)
    assert dt.check_header.check_state() == Qt.CheckState.PartiallyChecked
    dt.check_header.checkToggled.emit(False)
    assert all(not it.selected for it in dt.plan_items)
    assert dt.check_header.check_state() == Qt.CheckState.Unchecked
    dt.check_header.checkToggled.emit(True)
    assert all(it.selected for it in dt.plan_items)
    assert dt.check_header.check_state() == Qt.CheckState.Checked

    # RulePanel collapsible advanced section & AutoHeightStackedWidget sizing
    rp = win.rule_panel
    assert not rp.advanced_section.is_expanded()
    assert "2023" in rp.advanced_section.summary_label.text()
    rp.advanced_section.set_expanded(True)
    assert rp.advanced_section.is_expanded()
    rp.combo_spread.setCurrentIndex(1)
    assert "随机抖动" in rp.advanced_section.summary_label.text()
    rp.edit_watch_year.setText("2022")
    assert "2022" in rp.advanced_section.summary_label.text()
    rp.advanced_section.set_expanded(False)

    h_shift = rp.mode_stack.widget(1).sizeHint().height()
    h_rand = rp.mode_stack.widget(3).sizeHint().height()
    rp.mode_group.button(1).click()
    assert rp.mode_stack.sizeHint().height() == h_shift
    rp.mode_group.button(3).click()
    assert rp.mode_stack.sizeHint().height() == h_rand

    # CopyTab 5-column preview, source strip visibility, and AutoHeightStackedWidget collapse
    ct = win.page_copy
    assert ct.res_table.columnCount() == 5
    assert ct.source_strip.isHidden()
    assert not ct.res_table.empty_overlay.isHidden()
    assert not ct.advanced_section.is_expanded()
    exact_h = ct.mode_stack.sizeHint().height()
    rand_h = ct.mode_stack.widget(3).sizeHint().height()
    assert exact_h < rand_h

    ct.src_list.add_paths([f1])
    ct._on_paths_added([f1])
    assert not ct.source_strip.isHidden()
    assert ct.res_table.empty_overlay.isHidden()
    assert ct.res_table.rowCount() == 1

    # ArchiveTab segmented sub-navigation & load_files_for_zip switch-back
    at = win.page_archive
    at.sub_nav_group.button(1).click()
    assert at.sub_stack.currentIndex() == 1
    at.load_files_for_zip([f1])
    assert at.sub_stack.currentIndex() == 0
    assert at.sub_nav_group.button(0).isChecked()

    win.close()


def test_ole2_utc_local_hour_preservation(tmp_path: Path) -> None:
    doc_p = tmp_path / "tz_check.doc"
    local_c = ensure_local_dt(datetime(2023, 2, 10, 9, 15, 0))
    local_m = ensure_local_dt(datetime(2023, 2, 12, 16, 30, 0))
    _make_minimal_ole2_doc(doc_p, local_c, local_m)
    set_file_times(doc_p, TimestampSet(created=local_c, modified=local_m, accessed=local_m))

    insp = inspect_file(doc_p, old_year_watch="2023")
    assert insp.internal_created is not None
    assert insp.internal_modified is not None
    assert insp.internal_created.hour == local_c.hour
    assert insp.internal_modified.hour == local_m.hour

    out_dir = tmp_path / "out_ole2_tz"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir)
    plan = [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))]
    results = process_batch(plan, rule, opts)
    assert len(results) == 1 and results[0].success
    out_times = get_file_times(results[0].dst_path)
    assert out_times.created.year == 2024 and out_times.created.hour == local_c.hour
    assert out_times.modified.year == 2024 and out_times.modified.hour == local_m.hour


def test_flat_output_collision_dedup_batch_and_copy(tmp_path: Path) -> None:
    dir_a = tmp_path / "src" / "dir_a"
    dir_b = tmp_path / "src" / "dir_b"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    f_a = dir_a / "readme.txt"
    f_b = dir_b / "readme.txt"
    f_a.write_text("FROM_A", encoding="utf-8")
    f_b.write_text("FROM_B", encoding="utf-8")
    ts = TimestampSet(
        datetime(2023, 6, 1, 9, 0, 0),
        datetime(2023, 6, 1, 10, 0, 0),
        datetime(2023, 6, 1, 10, 0, 0),
    )
    set_file_times(f_a, ts)
    set_file_times(f_b, ts)

    # Batch flat output
    out_batch = tmp_path / "flat_batch"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(
        output_mode="output_dir",
        output_dir=out_batch,
        preserve_folder_structure=False,
    )
    plan = [
        FilePlanItem(inspection=inspect_file(p, "2023"))
        for p in (f_a, f_b)
    ]
    for it in plan:
        it.computed_target = compute_target_timestamps(it.inspection, rule)
    res_batch = process_batch(plan, rule, opts)
    assert len(res_batch) == 2 and all(r.success for r in res_batch)
    assert (out_batch / "readme.txt").read_text(encoding="utf-8") == "FROM_A"
    assert (out_batch / "readme (2).txt").read_text(encoding="utf-8") == "FROM_B"

    # Copy flat output
    out_copy = tmp_path / "flat_copy"
    copy_opts = CopyOptions(mode=CopyTimeMode.EXACT, preserve_structure=False)
    copy_plan = build_copy_plan([f_a, f_b], out_copy, copy_opts)
    assert len(copy_plan) == 2
    copy_res = execute_copy_plan(copy_plan, copy_opts)
    assert len(copy_res) == 2 and all(r["matched"] for r in copy_res)
    assert (out_copy / "readme.txt").read_text(encoding="utf-8") == "FROM_A"
    assert (out_copy / "readme (2).txt").read_text(encoding="utf-8") == "FROM_B"


def test_output_dir_readonly_and_failed_cleanup(tmp_path: Path) -> None:
    src_root = tmp_path / "src_mix"
    ok_sub = src_root / "ok_sub"
    bad_sub = src_root / "bad_sub"
    ok_sub.mkdir(parents=True)
    bad_sub.mkdir(parents=True)

    ro_f = ok_sub / "ro.txt"
    ro_f.write_text("readonly", encoding="utf-8")
    set_file_times(
        ro_f,
        TimestampSet(datetime(2023, 3, 1, 9, 0, 0), datetime(2023, 3, 1, 10, 0, 0), datetime(2023, 3, 1, 10, 0, 0)),
    )
    set_file_attributes(ro_f, get_file_attributes(ro_f) | FILE_ATTRIBUTE_READONLY)

    bad_pdf = bad_sub / "corrupt.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4\nBROKEN")
    set_file_times(
        bad_pdf,
        TimestampSet(datetime(2023, 3, 1, 9, 0, 0), datetime(2023, 3, 1, 10, 0, 0), datetime(2023, 3, 1, 10, 0, 0)),
    )

    out_dir = tmp_path / "out_mix"
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir, preserve_folder_structure=True)
    plan = []
    for p in (ro_f, bad_pdf):
        insp = inspect_file(p, "2023")
        plan.append(FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule)))
    results = process_batch(plan, rule, opts)

    assert results[0].success and results[0].dst_path.exists()
    assert get_file_attributes(results[0].dst_path) & FILE_ATTRIBUTE_READONLY
    assert not results[1].success
    assert not results[1].dst_path.exists()
    assert not (out_dir / "bad_sub").exists()
    set_file_attributes(ro_f, get_file_attributes(ro_f) & ~FILE_ATTRIBUTE_READONLY)
    set_file_attributes(results[0].dst_path, get_file_attributes(results[0].dst_path) & ~FILE_ATTRIBUTE_READONLY)


def test_gui_post_inspect_random_lock_watch_year_and_tab_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as time_mod
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox
    from src.ui.widgets.drop_table import DropTableWidget
    from src.ui.widgets.inspect_dialog import InspectDialog

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    src_root = tmp_path / "my_project"
    sub = src_root / "nested"
    sub.mkdir(parents=True)
    f1 = sub / "sample.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.docinfo["/CreationDate"] = "D:20230510100000+08'00'"
    pdf.docinfo["/ModDate"] = "D:20230510110000+08'00'"
    pdf.save(f1)
    set_file_times(
        f1,
        TimestampSet(datetime(2023, 5, 10, 10, 0, 0), datetime(2023, 5, 10, 11, 0, 0), datetime(2023, 5, 10, 11, 0, 0)),
    )

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    win.scan_paths_sync([src_root])

    # 1. Output dir suggested next to dropped root folder (not inside sub/)
    assert Path(win.rule_panel.edit_out_dir.text()) == tmp_path / "输出_已修改时间"

    # 2. Changing watch year re-evaluates findings without rescan & keeps random preview intact
    win.rule_panel.mode_group.button(3).click()
    preview_c = win.drop_table.plan_items[0].effective_target.created
    win.rule_panel.edit_watch_year.setText("2022")
    assert "正常" in win.drop_table.item(0, DropTableWidget.COL_STATUS).text()
    assert not win.drop_table.plan_items[0].inspection.has_warnings
    assert win.drop_table.plan_items[0].effective_target.created == preview_c

    win.rule_panel.edit_watch_year.setText("2023")
    assert win.drop_table.plan_items[0].inspection.has_warnings

    # 3. Start process preserves previewed random timestamp (no re-roll!)
    out_rand = tmp_path / "out_rand"
    win.rule_panel.edit_out_dir.setText(str(out_rand))
    win._start_process()
    while win._process_worker and win._process_worker.isRunning():
        app.processEvents()
        time_mod.sleep(0.02)
    for _ in range(15):
        app.processEvents()
    written_pdf = out_rand / "sample.pdf"
    assert written_pdf.exists()
    assert get_file_times(written_pdf).created == preview_c

    # 4. Post-edit InspectDialog opens post_inspection (not stale 2023)
    captured = {}
    def _fake_exec(self_dlg):
        from PySide6.QtWidgets import QTableWidget
        tbl = self_dlg.findChild(QTableWidget)
        captured["first_row"] = [tbl.item(0, c).text() for c in range(tbl.columnCount())]
        return 0
    monkeypatch.setattr(InspectDialog, "exec", _fake_exec)
    win._open_inspect_dialog(0)
    assert captured["first_row"][2].startswith("2024-")
    assert captured["first_row"][4] == "正常"

    # 5. ArchiveTab: re-pack resets stale edit_ext_dst & plain DOS ZIP shows "仅 DOS 精度"
    at = win.page_archive
    at._update_extract_src(tmp_path / "first.zip", force_dst_reset=True)
    assert Path(at.edit_ext_dst.text()) == tmp_path / "first_已还原时间"
    at._on_pack_finished(
        {
            "archive_path": tmp_path / "second.zip",
            "file_count": 1,
            "dir_count": 0,
            "archive_times": TimestampSet(datetime(2024, 1, 1), datetime(2024, 1, 1), datetime(2024, 1, 1)),
        }
    )
    assert Path(at.edit_ext_src.text()) == tmp_path / "second.zip"
    assert Path(at.edit_ext_dst.text()) == tmp_path / "second_已还原时间"

    dos_zip = tmp_path / "dos_plain.zip"
    with zipfile.ZipFile(dos_zip, "w") as zf:
        zf.writestr(zipfile.ZipInfo("a.txt", date_time=(2023, 6, 1, 10, 0, 0)), b"hi")
    ext_res = extract_preserving_zip(dos_zip, tmp_path / "ext_dos")
    assert ext_res[0]["has_extended_time"] is False
    at._on_ext_finished(ext_res)
    assert at.ext_table.item(0, 3).text() == "仅 DOS 精度"

    # 6. BackupTab table formatting
    bt = win.page_backup
    assert bt.table.wordWrap() is False
    assert bt.table.textElideMode() == Qt.TextElideMode.ElideMiddle

    win.close()
