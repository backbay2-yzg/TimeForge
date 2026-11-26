"""Phase 1 regression tests covering startup lazy-loading, core safety, handlers, and UI."""

from __future__ import annotations

import io
import os
import random
import struct
import subprocess
import sys
import time as time_mod
import zipfile
import zlib
from datetime import datetime, time, timezone
from pathlib import Path

import pikepdf
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QDateTimeEdit

from src.core.backup_manager import BackupManager
from src.core.copy_engine import build_copy_plan
from src.core.models import (
    CopyOptions,
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    RuleMode,
    TimeRule,
    TimestampSet,
    TrackMode,
    TrackRule,
    ensure_local_dt,
)
from src.core.processor import inspect_file, process_batch
from src.core.rule_engine import compute_batch_targets, compute_target_timestamps
from src.core.win_fs import (
    FILE_ATTRIBUTE_READONLY,
    compute_relative_mappings,
    get_file_attributes,
    get_file_times,
    set_file_attributes,
    set_file_times,
    validate_path_within_root,
)
from src.core.zip_ntfs import (
    NTFS_EXTRA_ID,
    UT_EXTRA_ID,
    ZIP64_EXTRA_ID,
    build_ntfs_extra,
    extract_preserving_zip,
    parse_zip_extra_times,
    strip_time_extras,
)


# ---------------------------------------------------------------------------
# 1. Startup Lazy-Import Invariants (fresh subprocesses)
# ---------------------------------------------------------------------------

HEAVY_MODULES = ("pikepdf", "PIL", "piexif", "lxml", "mutagen", "olefile")


@pytest.mark.parametrize(
    "module_name",
    [
        "main",
        "src.core.handlers",
        "src.core.processor",
        "src.ui.main_window",
    ],
)
def test_startup_lazy_imports_no_heavy_deps(module_name: str) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import importlib, json, sys\n"
        f"importlib.import_module({module_name!r})\n"
        f"heavy = {list(HEAVY_MODULES)!r}\n"
        "loaded = [m for m in heavy if m in sys.modules]\n"
        "print(json.dumps(loaded))\n"
    )
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert proc.stdout.strip() == "[]", (
        f"Importing {module_name} eagerly loaded heavy modules: {proc.stdout.strip()}"
    )


# ---------------------------------------------------------------------------
# 2. Core Engine Regressions
# ---------------------------------------------------------------------------

def test_core_multidrive_order_and_unc_containment(tmp_path: Path) -> None:
    interleaved = [
        Path("C:/work/a.txt"),
        Path("D:/archive/b.txt"),
        Path("C:/work/c.txt"),
    ]
    mappings = compute_relative_mappings(interleaved)
    assert [src for src, _rel in mappings] == interleaved
    assert mappings[0][1].parts[0].upper() == "C"
    assert mappings[1][1].parts[0].upper() == "D"
    assert mappings[2][1].parts[0].upper() == "C"

    # UNC path must be sanitized into a pure relative folder inside out_root
    unc_inputs = [
        Path("C:/local/a.txt"),
        Path(r"\\server\share\dir\b.txt"),
    ]
    unc_mappings = compute_relative_mappings(unc_inputs)
    out_root = tmp_path / "safe_out"
    for _src, rel in unc_mappings:
        assert not rel.is_absolute()
        dst = out_root / rel
        validated = validate_path_within_root(dst, out_root)
        assert validated.is_relative_to(out_root)


def test_core_readonly_inplace_and_output_dir_rerun(tmp_path: Path) -> None:
    src = tmp_path / "ro_note.txt"
    src.write_text("readonly content", encoding="utf-8")
    old_dt = datetime(2023, 4, 10, 9, 0, 0)
    set_file_times(src, TimestampSet(old_dt, old_dt, old_dt))
    set_file_attributes(src, get_file_attributes(src) | FILE_ATTRIBUTE_READONLY)

    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    out_dir = tmp_path / "out_ro"
    opts_out = ProcessOptions(output_mode="output_dir", output_dir=out_dir)

    # Run twice into output_dir to confirm overwriting an existing READONLY output succeeds
    for _ in range(2):
        insp = inspect_file(src, old_year_watch="2023")
        item = FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))
        res = process_batch([item], rule, opts_out)
        assert len(res) == 1 and res[0].success
        assert get_file_times(res[0].dst_path).created.year == 2024
        assert get_file_attributes(res[0].dst_path) & FILE_ATTRIBUTE_READONLY

    # Now run in_place on READONLY source with backup enabled
    bak_mgr = BackupManager(tmp_path / "bak_ro")
    insp_ip = inspect_file(src, old_year_watch="2023")
    item_ip = FilePlanItem(
        inspection=insp_ip, computed_target=compute_target_timestamps(insp_ip, rule)
    )
    opts_ip = ProcessOptions(output_mode="in_place", create_backup=True)
    res_ip = process_batch([item_ip], rule, opts_ip, backup_mgr=bak_mgr)
    assert len(res_ip) == 1 and res_ip[0].success
    assert get_file_times(src).created.year == 2024
    assert get_file_attributes(src) & FILE_ATTRIBUTE_READONLY

    # Atomic restore restores original timestamps & contents even on READONLY target
    batches = bak_mgr.list_backups()
    assert len(batches) == 1
    restore_res = bak_mgr.restore_backup(batches[0].batch_id)
    assert restore_res and all(r["success"] for r in restore_res)
    assert get_file_times(src).created.year == 2023

    # Cleanup readonly attributes for pytest tmp_path teardown
    for p in (src, out_dir / "ro_note.txt"):
        if p.exists():
            set_file_attributes(p, get_file_attributes(p) & ~FILE_ATTRIBUTE_READONLY)


def test_core_backup_manager_traversal_rejection(tmp_path: Path) -> None:
    mgr = BackupManager(tmp_path / "backups")
    for bad_id in ("../escape", r"..\escape", "a/b", r"a\b", "", "."):
        with pytest.raises(ValueError):
            mgr.restore_backup(bad_id)
        with pytest.raises(ValueError):
            mgr.delete_backup(bad_id)


def test_core_copy_engine_self_copy_guard(tmp_path: Path) -> None:
    src_dir = tmp_path / "project"
    src_dir.mkdir()
    (src_dir / "a.txt").write_text("hi", encoding="utf-8")
    nested_dst = src_dir / "sub_out"
    with pytest.raises(ValueError):
        build_copy_plan([src_dir], nested_dst, CopyOptions())


def test_core_zip_ntfs_post2038_pre1970_strip_and_reserved_names(tmp_path: Path) -> None:
    # 1. Post-2038 and pre-1970 round-trip via 0x000a (0x5455 omitted when out of int32)
    for dt in (datetime(2050, 6, 15, 12, 30, 0), datetime(1965, 3, 20, 8, 15, 0)):
        ts = TimestampSet(created=dt, modified=dt, accessed=dt)
        extra = build_ntfs_extra(ts)
        assert struct.pack("<H", NTFS_EXTRA_ID) in extra
        parsed = parse_zip_extra_times(extra)
        assert parsed is not None
        assert parsed.created.year == dt.year
        assert parsed.modified.year == dt.year

    # 2. strip_time_extras removes 0x0001 (ZIP64) + time tags while preserving unknown extra
    zip64_block = struct.pack("<HHQQ", ZIP64_EXTRA_ID, 16, 100, 100)
    custom_block = struct.pack("<HH4s", 0xCAFE, 4, b"TEST")
    ntfs_block = build_ntfs_extra(
        TimestampSet(
            datetime(2024, 5, 1, 10, 0, 0),
            datetime(2024, 5, 1, 10, 0, 0),
            datetime(2024, 5, 1, 10, 0, 0),
        )
    )
    stripped = strip_time_extras(zip64_block + ntfs_block + custom_block)
    assert struct.pack("<H", ZIP64_EXTRA_ID) not in stripped
    assert struct.pack("<H", NTFS_EXTRA_ID) not in stripped
    assert struct.pack("<H", UT_EXTRA_ID) not in stripped
    assert stripped == custom_block

    # 3. Windows reserved device names blocked during extraction
    bad_zip = tmp_path / "reserved.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("sub/CON.txt", b"danger")
        zf.writestr("ok.txt", b"safe")
    ext_dir = tmp_path / "ext_reserved"
    res = extract_preserving_zip(bad_zip, ext_dir)
    assert (ext_dir / "ok.txt").is_file()
    assert not (ext_dir / "sub" / "CON.txt").exists()
    assert any(r["name"] == "ok.txt" for r in res)
    assert not any("CON" in r["name"].upper() and r.get("matched") for r in res)


def test_core_rule_engine_10y_500_files_random_speed() -> None:
    base_ts = TimestampSet(
        datetime(2023, 5, 1, 10, 0, 0),
        datetime(2023, 5, 1, 11, 0, 0),
        datetime(2023, 5, 1, 11, 0, 0),
    )
    inspections = [
        FileInspection(
            path=Path(f"C:/bench/file_{i:04d}.txt"),
            is_dir=False,
            size=100,
            ext=".txt",
            detected_format="普通文件 / 通用容器",
            fs_times=base_ts,
        )
        for i in range(500)
    ]
    rule = TimeRule(
        created_rule=TrackRule(
            mode=TrackMode.RANDOM_RANGE,
            rand_start=datetime(2015, 1, 1, 9, 0, 0),
            rand_end=datetime(2025, 12, 31, 18, 0, 0),
            rand_weekdays_only=True,
            rand_work_hours_only=True,
            rand_work_start=time(9, 0, 0),
            rand_work_end=time(18, 0, 0),
        ),
        modified_rule=TrackRule(mode=TrackMode.FOLLOW_CREATED),
    )
    t0 = time_mod.perf_counter()
    targets = compute_batch_targets(inspections, rule, rng=random.Random(42))
    elapsed = time_mod.perf_counter() - t0
    assert len(targets) == 500
    assert elapsed < 0.5, f"10y x 500 random sampling too slow: {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# 3. Handler Regressions
# ---------------------------------------------------------------------------

def test_handler_pdf_iso_date_and_signature_refusal(tmp_path: Path) -> None:
    from src.core.handlers.pdf_handler import PDFHandler, parse_pdf_date

    parsed = parse_pdf_date("2024-05-20T10:30:00Z")
    assert parsed is not None
    utc_dt = parsed.astimezone(timezone.utc)
    assert (utc_dt.year, utc_dt.month, utc_dt.day, utc_dt.hour, utc_dt.minute) == (
        2024,
        5,
        20,
        10,
        30,
    )

    # Signed PDF (/Perms /DocMDP) must warn on inspect and refuse apply
    signed_pdf = tmp_path / "signed.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.docinfo["/CreationDate"] = "D:20230510100000+08'00'"
    pdf.Root["/Perms"] = pikepdf.Dictionary({"/DocMDP": pikepdf.Dictionary({"/Type": pikepdf.Name("/Sig")})})
    pdf.save(signed_pdf)

    handler = PDFHandler()
    _ic, _im, findings, _rev = handler.inspect(signed_pdf)
    assert any(f.severity == "warning" and "签名" in (f.field + f.raw_value) for f in findings)

    target = TimestampSet(
        datetime(2024, 5, 20, 10, 0, 0),
        datetime(2024, 5, 20, 10, 0, 0),
        datetime(2024, 5, 20, 10, 0, 0),
    )
    with pytest.raises(ValueError, match="签名"):
        handler.apply(signed_pdf, target, ProcessOptions(), TimeRule())


def test_handler_ooxml_nupkg_rejection_dcterms_and_empty_core(tmp_path: Path) -> None:
    from src.core.handlers.ooxml_handler import OOXMLHandler

    handler = OOXMLHandler()

    # .nupkg is OPC ZIP with [Content_Types].xml but NOT an Office document
    nupkg = tmp_path / "pkg.nupkg"
    with zipfile.ZipFile(nupkg, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="nuspec" ContentType="application/octet"/>'
            "</Types>",
        )
    assert handler.can_handle(nupkg, nupkg.read_bytes()[:32]) is False

    # .docx with empty docProps/core.xml must succeed and declare xmlns:dcterms + xmlns:xsi
    docx_p = tmp_path / "empty_core.docx"
    with zipfile.ZipFile(docx_p, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/docProps/core.xml" '
            'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            "</Types>",
        )
        zf.writestr("docProps/core.xml", b"   ")
        zf.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'/>")

    assert handler.can_handle(docx_p, docx_p.read_bytes()[:32]) is True
    target = TimestampSet(
        datetime(2024, 6, 1, 10, 0, 0),
        datetime(2024, 6, 1, 11, 0, 0),
        datetime(2024, 6, 1, 11, 0, 0),
    )
    handler.apply(docx_p, target, ProcessOptions(), TimeRule())
    with zipfile.ZipFile(docx_p, "r") as zf:
        core_xml = zf.read("docProps/core.xml").decode("utf-8")
    assert "http://purl.org/dc/terms/" in core_xml
    assert "http://www.w3.org/2001/XMLSchema-instance" in core_xml
    assert "2024-06-01" in core_xml


def test_handler_ole2_msi_rejection(tmp_path: Path) -> None:
    from src.core.handlers.ole2_handler import OLE2_MAGIC, OLE2Handler

    msi = tmp_path / "installer.msi"
    msi.write_bytes(OLE2_MAGIC + b"\x00" * 64)
    assert OLE2Handler().can_handle(msi, msi.read_bytes()[:32]) is False


def test_handler_png_compressed_itxt_roundtrip(tmp_path: Path) -> None:
    from src.core.handlers.image_handler import ImageHandler

    png_p = tmp_path / "compressed_itxt.png"
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
    raw = buf.getvalue()

    # Build a zlib-compressed iTXt chunk: Keyword\0 comp_flag(1) comp_method(0) lang\0 trans\0 zlib(text)
    compressed_val = zlib.compress(b"2023-05-10T10:00:00+08:00")
    itxt_payload = b"Creation Time\x00\x01\x00\x00\x00" + compressed_val
    itxt_chunk = (
        struct.pack(">I", len(itxt_payload))
        + b"iTXt"
        + itxt_payload
        + struct.pack(">I", zlib.crc32(b"iTXt" + itxt_payload) & 0xFFFFFFFF)
    )
    png_p.write_bytes(raw[:-12] + itxt_chunk + raw[-12:])

    handler = ImageHandler()
    _ic_before, _im, findings_before, _rev = handler.inspect(png_p)
    itxt_before = [f for f in findings_before if f.field == "iTXt:Creation Time"]
    assert len(itxt_before) == 1
    assert itxt_before[0].parsed_dt is not None and itxt_before[0].parsed_dt.year == 2023

    target = TimestampSet(
        datetime(2024, 8, 15, 14, 20, 0),
        datetime(2024, 8, 15, 15, 20, 0),
        datetime(2024, 8, 15, 15, 20, 0),
    )
    handler.apply(png_p, target, ProcessOptions(), TimeRule())
    with Image.open(png_p) as im:
        assert im.size == (8, 8)
    _ic_after, _im_after, findings_after, _ = handler.inspect(png_p)
    itxt_after = [f for f in findings_after if f.field == "iTXt:Creation Time"]
    assert len(itxt_after) == 1
    assert itxt_after[0].parsed_dt is not None
    assert (itxt_after[0].parsed_dt.year, itxt_after[0].parsed_dt.month) == (2024, 8)


def test_handler_webp_vp8l_alpha_vp8x_flags(tmp_path: Path) -> None:
    from src.core.handlers.image_handler import ImageHandler

    webp_p = tmp_path / "alpha_lossless.webp"
    img = Image.new("RGBA", (12, 12), (255, 0, 0, 128))
    img.save(webp_p, format="WEBP", lossless=True)

    target = TimestampSet(
        datetime(2024, 7, 1, 9, 0, 0),
        datetime(2024, 7, 1, 10, 0, 0),
        datetime(2024, 7, 1, 10, 0, 0),
    )
    ImageHandler().apply(webp_p, target, ProcessOptions(), TimeRule())

    data = webp_p.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    assert data[12:16] == b"VP8X"
    vp8x_flags = data[20]
    # Alpha (0x10) + EXIF (0x08) must both be set
    assert (vp8x_flags & 0x18) == 0x18
    with Image.open(webp_p) as check:
        assert check.mode == "RGBA"
        assert check.getpixel((0, 0))[3] == 128


def test_handler_multipage_tiff_preserved(tmp_path: Path) -> None:
    from src.core.handlers.image_handler import ImageHandler

    tif_p = tmp_path / "multipage.tif"
    f1 = Image.new("RGB", (10, 10), (255, 0, 0))
    f2 = Image.new("RGB", (10, 10), (0, 255, 0))
    f1.save(tif_p, format="TIFF", save_all=True, append_images=[f2])

    with Image.open(tif_p) as before:
        assert getattr(before, "n_frames", 1) == 2

    target = TimestampSet(
        datetime(2024, 9, 1, 10, 0, 0),
        datetime(2024, 9, 1, 11, 0, 0),
        datetime(2024, 9, 1, 11, 0, 0),
    )
    ImageHandler().apply(tif_p, target, ProcessOptions(), TimeRule())

    with Image.open(tif_p) as after:
        assert getattr(after, "n_frames", 1) == 2


def test_handler_media_rejects_heic_brand(tmp_path: Path) -> None:
    from src.core.handlers.media_handler import MediaHandler

    heic = tmp_path / "photo.heic"
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"heic", 0, b"mif1")
    heic.write_bytes(ftyp)
    assert MediaHandler().can_handle(heic, ftyp) is False


# ---------------------------------------------------------------------------
# 4. UI Lazy Tabs, Cancel Buttons, Re-entry Guard & Startup Speed
# ---------------------------------------------------------------------------

def test_ui_lazy_tabs_cancel_buttons_reentry_and_speed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    from src.ui.main_window import MainWindow
    from src.ui.theme import APP_QSS, create_app_font

    app.setFont(create_app_font())
    app.setStyleSheet(APP_QSS)

    # Warm instantiation speed & lazy tab invariants
    t0 = time_mod.perf_counter()
    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    build_ms = (time_mod.perf_counter() - t0) * 1000.0
    assert build_ms < 250.0, f"MainWindow() too slow: {build_ms:.1f}ms"
    assert win._page_copy is None
    assert win._page_archive is None
    assert win._page_backup is None
    assert len(win.findChildren(QDateTimeEdit)) == 0
    assert win.btn_cancel_batch is not None
    assert win.btn_open_output is not None

    # Accessing lazy properties materializes tabs inside stack cleanly
    ct = win.page_copy
    at = win.page_archive
    bt = win.page_backup
    assert win.stack.widget(1) is ct
    assert win.stack.widget(2) is at
    assert win.stack.widget(3) is bt
    assert ct.btn_cancel is not None
    assert at.btn_pack_cancel is not None and at.btn_ext_cancel is not None
    assert bt.btn_cancel is not None

    # Worker re-entry guard: scan_paths and _start_process refuse launch when busy
    win._process_busy = True
    win.scan_paths([tmp_path])
    assert win._scan_worker is None
    win._start_process()
    assert win._process_worker is None
    win._process_busy = False

    ct._is_busy = True
    ct._start_copy()
    assert ct._worker is None
    ct._is_busy = False

    win.close()
