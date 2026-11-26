"""Phase 2 regression tests covering core lifecycle/presets, handler completeness, and release UX."""

from __future__ import annotations

import csv
import io
import os
import struct
import zipfile
import zlib
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import piexif
import pytest
from PIL import Image
from PySide6.QtCore import QDateTime, Qt
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QApplication, QDateTimeEdit, QFileDialog, QMessageBox

from src.core.backup_manager import BackupManager
from src.core.models import (
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    ProcessResult,
    ReplacePrecision,
    RuleMode,
    SpreadConfig,
    TimeRule,
    TimestampSet,
    TrackMode,
    TrackRule,
    ensure_local_dt,
)
from src.core.presets import (
    delete_user_preset,
    load_all_presets,
    save_user_preset,
)
from src.core.processor import inspect_file, process_batch
from src.core.rule_engine import compute_target_timestamps
from src.core.win_fs import get_file_times, set_file_times


# ---------------------------------------------------------------------------
# 1. Core Engine Phase 2 Regressions
# ---------------------------------------------------------------------------

def test_core_track_rule_serialization_and_validation() -> None:
    tr = TrackRule(
        mode=TrackMode.RANDOM_RANGE,
        rand_start=ensure_local_dt(datetime(2024, 3, 1, 9, 0, 0)),
        rand_end=ensure_local_dt(datetime(2024, 6, 1, 18, 0, 0)),
        rand_work_hours_only=True,
        rand_work_start=time(9, 30, 0),
        rand_work_end=time(17, 30, 0),
        rand_weekdays_only=True,
        jitter_enabled=True,
        jitter_seconds=120,
    )
    data = tr.to_dict()
    rebuilt = TrackRule.from_dict(data)
    assert rebuilt.mode == TrackMode.RANDOM_RANGE
    assert rebuilt.rand_work_start == time(9, 30, 0)
    assert rebuilt.rand_work_end == time(17, 30, 0)
    assert rebuilt.jitter_enabled is True
    assert rebuilt.jitter_seconds == 120
    assert rebuilt.validate() == []

    # Invalid bounds must surface clear validation issues
    bad_tr = TrackRule(
        mode=TrackMode.RANDOM_RANGE,
        rand_start=ensure_local_dt(datetime(2024, 12, 1, 9, 0, 0)),
        rand_end=ensure_local_dt(datetime(2024, 1, 1, 9, 0, 0)),
        rand_work_hours_only=True,
        rand_work_start=time(18, 0, 0),
        rand_work_end=time(9, 0, 0),
    )
    assert len(bad_tr.validate()) >= 2

    bad_spread = SpreadConfig(step_min_seconds=600, step_max_seconds=60)
    assert len(bad_spread.validate()) >= 1

    bad_rule = TimeRule(created_rule=bad_tr, spread=bad_spread)
    assert len(bad_rule.validate()) >= 2


def test_core_presets_builtin_crud_and_corrupt_json(tmp_path: Path) -> None:
    pfile = tmp_path / "presets.json"
    builtins = load_all_presets(pfile)
    assert len(builtins) == 4
    assert all(p.builtin for p in builtins)

    c_rule = TrackRule(mode=TrackMode.FIXED, fixed_dt=ensure_local_dt(datetime(2025, 1, 15, 10, 0, 0)))
    m_rule = TrackRule(mode=TrackMode.RELATIVE_LAG, lag_min_seconds=60, lag_max_seconds=300)
    saved = save_user_preset(
        "测试自定义预设",
        c_rule,
        m_rule,
        description="demo",
        auto_edit_gap=True,
        presets_path=pfile,
    )
    assert saved.name == "测试自定义预设"
    assert saved.builtin is False

    all_p = load_all_presets(pfile)
    assert any(p.name == "测试自定义预设" and not p.builtin and p.auto_edit_gap for p in all_p)

    assert delete_user_preset("测试自定义预设", presets_path=pfile) is True
    assert not any(p.name == "测试自定义预设" for p in load_all_presets(pfile))

    # Corrupt JSON file must still return built-in presets gracefully
    pfile.write_text("{broken json!!!", encoding="utf-8")
    recovered = load_all_presets(pfile)
    assert len(recovered) == 4
    assert all(p.builtin for p in recovered)


def test_core_backup_lifecycle_sha256_tamper_prune_and_orphans(tmp_path: Path) -> None:
    bak_root = tmp_path / "backups"
    mgr = BackupManager(bak_root)

    f1 = tmp_path / "work" / "a.txt"
    f1.parent.mkdir()
    f1.write_text("original A", encoding="utf-8")
    old_ts = TimestampSet(
        datetime(2023, 2, 1, 9, 0, 0),
        datetime(2023, 2, 1, 10, 0, 0),
        datetime(2023, 2, 1, 10, 0, 0),
    )
    set_file_times(f1, old_ts)

    b1 = mgr.create_backup([f1], [], description="batch 1")
    assert b1.total_bytes == len(b"original A")
    assert len(b1.file_entries) == 1
    assert b1.file_entries[0]["size"] == len(b"original A")
    assert len(b1.file_entries[0]["sha256"]) == 64
    assert mgr.get_total_backup_bytes() >= b1.total_bytes

    # Tamper with backed-up file and confirm restore detects SHA-256 mismatch
    f1.write_text("modified A", encoding="utf-8")
    bak_files = list((b1.batch_dir / "files").glob("*.bak"))
    assert len(bak_files) == 1
    bak_files[0].write_text("CORRUPTED!", encoding="utf-8")

    res_tampered = mgr.restore_backup(b1.batch_id)
    assert any(not r["success"] for r in res_tampered)
    # Original modified file must NOT be overwritten by tampered backup payload
    assert f1.read_text(encoding="utf-8") == "modified A"

    # Create a 2nd valid batch in a strictly newer second + orphan dir, then prune & cleanup
    import time as _t
    _t.sleep(1.05)
    b2 = mgr.create_backup([f1], [], description="batch 2")
    orphan = bak_root / "orphan_incomplete_dir"
    orphan.mkdir()

    removed = mgr.prune_old_backups(keep_latest=1)
    assert removed == 1
    remaining = mgr.list_backups()
    assert len(remaining) == 1 and remaining[0].batch_id == b2.batch_id

    cleaned = mgr.cleanup_orphans(min_age_seconds=0.0)
    assert cleaned >= 1
    assert not orphan.exists()


def test_core_inplace_sync_folder_untouched_sibling_and_ancestor_guard(tmp_path: Path) -> None:
    ancestor = tmp_path / "workspace_root"
    sub = ancestor / "project"
    sub.mkdir(parents=True)

    target_f = sub / "target.txt"
    sibling_f = sub / "untouched_sibling.txt"
    target_f.write_text("target", encoding="utf-8")
    sibling_f.write_text("sibling", encoding="utf-8")

    ts_2023 = TimestampSet(
        datetime(2023, 3, 1, 9, 0, 0),
        datetime(2023, 3, 1, 10, 0, 0),
        datetime(2023, 3, 1, 10, 0, 0),
    )
    ts_sibling_2025 = TimestampSet(
        datetime(2025, 11, 20, 14, 0, 0),
        datetime(2025, 11, 20, 15, 0, 0),
        datetime(2025, 11, 20, 15, 0, 0),
    )
    ts_ancestor_2022 = TimestampSet(
        datetime(2022, 1, 5, 8, 0, 0),
        datetime(2022, 1, 5, 8, 0, 0),
        datetime(2022, 1, 5, 8, 0, 0),
    )
    set_file_times(target_f, ts_2023)
    set_file_times(sibling_f, ts_sibling_2025)
    set_file_times(sub, ts_2023)
    set_file_times(ancestor, ts_ancestor_2022)

    insp = inspect_file(target_f, old_year_watch="2023")
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="in_place", create_backup=False, sync_folder_times=True)
    plan = [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))]
    results = process_batch(plan, rule, opts)
    assert results[0].success

    # Direct parent folder mtime must NOT be earlier than untouched 2025 sibling
    sub_after = get_file_times(sub)
    assert sub_after.modified >= ts_sibling_2025.modified - timedelta(seconds=2)

    # Ancestor folder above direct parent must NOT be modified
    anc_after = get_file_times(ancestor)
    assert anc_after.created.year == 2022
    assert anc_after.modified.year == 2022


def test_core_rule_engine_cross_year_wrap_preserves_edit_gap(tmp_path: Path) -> None:
    f = tmp_path / "newyear_eve.txt"
    f.write_text("nye", encoding="utf-8")
    # Created 2022-12-31 23:50:00, Modified 2023-01-01 00:20:00 (+30 min positive delta!)
    set_file_times(
        f,
        TimestampSet(
            created=datetime(2022, 12, 31, 23, 50, 0),
            modified=datetime(2023, 1, 1, 0, 20, 0),
            accessed=datetime(2023, 1, 1, 0, 20, 0),
        ),
    )
    insp = inspect_file(f, old_year_watch="2022")

    # Replacing only year to 2024 wraps modified (2024-01-01) before created (2024-12-31);
    # with enforce_order=True, original +30 min edit gap should be preserved!
    rule = TimeRule(
        created_rule=TrackRule(
            mode=TrackMode.PARTIAL_REPLACE,
            replace_precision=ReplacePrecision.YEAR,
            target_year=2024,
        ),
        modified_rule=TrackRule(mode=TrackMode.FOLLOW_CREATED),
        enforce_order=True,
    )
    tgt = compute_target_timestamps(insp, rule)
    assert tgt.created == ensure_local_dt(datetime(2024, 12, 31, 23, 50, 0))
    assert (tgt.modified - tgt.created) == timedelta(minutes=30)


# ---------------------------------------------------------------------------
# 2. Handler Phase 2 Regressions
# ---------------------------------------------------------------------------

def test_handler_png_ztxt_and_internal_times(tmp_path: Path) -> None:
    from src.core.handlers.image_handler import ImageHandler

    png_p = tmp_path / "ztxt_sample.png"
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (50, 100, 150)).save(buf, format="PNG")
    raw = buf.getvalue()

    # Build zTXt chunk: Keyword\0 comp_method(0) zlib(text)
    z_payload = b"Creation Time\x00\x00" + zlib.compress(b"2023-04-12T08:30:00+08:00")
    z_chunk = (
        struct.pack(">I", len(z_payload))
        + b"zTXt"
        + z_payload
        + struct.pack(">I", zlib.crc32(b"zTXt" + z_payload) & 0xFFFFFFFF)
    )
    png_p.write_bytes(raw[:-12] + z_chunk + raw[-12:])

    handler = ImageHandler()
    ic_before, _im_before, findings_before, _ = handler.inspect(png_p)
    assert ic_before is not None and ic_before.year == 2023
    assert any("zTXt:Creation Time" == f.field for f in findings_before)

    target = TimestampSet(
        datetime(2024, 10, 5, 11, 20, 0),
        datetime(2024, 10, 5, 12, 20, 0),
        datetime(2024, 10, 5, 12, 20, 0),
    )
    handler.apply(png_p, target, ProcessOptions(), TimeRule())
    ic_after, im_after, _findings_after, _ = handler.inspect(png_p)
    assert ic_after is not None and (ic_after.year, ic_after.month) == (2024, 10)
    assert im_after is not None and (im_after.year, im_after.month) == (2024, 10)


def test_handler_extended_xmp_tags_and_jpeg_gps_utc_and_1st_ifd(tmp_path: Path) -> None:
    from src.core.handlers.image_handler import ImageHandler
    from src.core.handlers.xmp_utils import update_xmp_packet_bytes

    # 1. Extended XMP tags: tiff:DateTime, exif:DateTimeDigitized, Iptc4xmpCore:DateCreated, dc:date
    xmp_raw = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        'xmlns:tiff="http://ns.adobe.com/tiff/1.0/" '
        'xmlns:exif="http://ns.adobe.com/exif/1.0/" '
        'xmlns:Iptc4xmpCore="http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<rdf:Description rdf:about="" '
        'tiff:DateTime="2023-03-01T10:00:00+08:00" '
        'exif:DateTimeDigitized="2023-03-01T09:00:00+08:00" '
        'Iptc4xmpCore:DateCreated="2023-03-01T09:00:00+08:00">'
        "<dc:date><rdf:Seq><rdf:li>2023-03-01T09:00:00+08:00</rdf:li></rdf:Seq></dc:date>"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
        '<?xpacket end="w"?>'
    ).encode("utf-8")

    target = TimestampSet(
        datetime(2024, 11, 10, 9, 15, 0),
        datetime(2024, 11, 10, 10, 30, 0),
        datetime(2024, 11, 10, 10, 30, 0),
    )
    updated_xmp = update_xmp_packet_bytes(xmp_raw, target, clean_history=True)
    assert b"2023" not in updated_xmp
    assert b"2024-11-10" in updated_xmp

    # 2. JPEG with GPSDateStamp/GPSTimeStamp + 1st IFD DateTime
    jpg_p = tmp_path / "gps_thumb.jpg"
    img = Image.new("RGB", (16, 16), (20, 40, 60))
    jbuf = io.BytesIO()
    img.save(jbuf, format="JPEG")
    thumb_buf = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 10, 10)).save(thumb_buf, format="JPEG")
    ed = {
        "0th": {piexif.ImageIFD.DateTime: b"2023:05:10 10:00:00"},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2023:05:10 09:00:00"},
        "GPS": {
            piexif.GPSIFD.GPSDateStamp: b"2023:05:10",
            piexif.GPSIFD.GPSTimeStamp: ((1, 1), (0, 1), (0, 1)),
        },
        "1st": {piexif.ImageIFD.DateTime: b"2023:05:10 10:00:00"},
        "thumbnail": thumb_buf.getvalue(),
    }
    out_buf = io.BytesIO()
    piexif.insert(piexif.dump(ed), jbuf.getvalue(), out_buf)
    jpg_p.write_bytes(out_buf.getvalue())

    handler = ImageHandler()
    _ic, _im, findings_b, _ = handler.inspect(jpg_p)
    assert any("1st:DateTime" in f.field for f in findings_b)
    gps_f = [f for f in findings_b if "GPSDateStamp" in f.field]
    assert gps_f and gps_f[0].parsed_dt is not None
    assert gps_f[0].parsed_dt.astimezone(timezone.utc).hour == 1

    handler.apply(jpg_p, target, ProcessOptions(), TimeRule())
    ed_after = piexif.load(str(jpg_p))
    assert ed_after["1st"][piexif.ImageIFD.DateTime].startswith(b"2024:11:10")


def test_handler_pdf_single_hour_tz_offset() -> None:
    from src.core.handlers.pdf_handler import parse_pdf_date

    dt = parse_pdf_date("D:20240520103000-05'")
    assert dt is not None
    utc = dt.astimezone(timezone.utc)
    assert (utc.year, utc.month, utc.day, utc.hour, utc.minute) == (2024, 5, 20, 15, 30)


def test_handler_ooxml_custom_xml_and_embeddings_notice(tmp_path: Path) -> None:
    from src.core.handlers.ooxml_handler import OOXMLHandler

    docx_p = tmp_path / "custom_embed.docx"
    custom_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="ReviewedAt">'
        "<vt:filetime>2023-06-15T10:00:00Z</vt:filetime>"
        "</property></Properties>"
    )
    with zipfile.ZipFile(docx_p, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'/>")
        zf.writestr("docProps/custom.xml", custom_xml)
        zf.writestr("word/embeddings/object1.bin", b"embedded")

    _ic, _im, findings, _rev = OOXMLHandler().inspect(docx_p)
    assert any("ReviewedAt" in f.field and f.parsed_dt and f.parsed_dt.year == 2023 for f in findings)
    assert any("embeddings" in (f.field + f.raw_value).lower() or "嵌入" in (f.field + f.raw_value) for f in findings)


def test_handler_media_mp4_day_tag_parsed_dt(tmp_path: Path) -> None:
    from mutagen.mp4 import MP4
    from src.core.handlers.media_handler import MediaHandler

    def box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    mac_2023 = int(datetime(2023, 5, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()) + 2082844800
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    mvhd = box(b"mvhd", struct.pack(">I", 0) + struct.pack(">IIII", mac_2023, mac_2023, 1000, 1000) + b"\x00" * 80)
    mp4_p = tmp_path / "tagged.mp4"
    mp4_p.write_bytes(ftyp + box(b"moov", mvhd))

    m = MP4(str(mp4_p))
    m["\xa9day"] = ["2023-07-18T12:00:00Z"]
    m.save()

    _ic, _im, findings, _rev = MediaHandler().inspect(mp4_p)
    day_findings = [f for f in findings if "\xa9day" in f.field or "day" in f.field.lower()]
    assert len(day_findings) >= 1
    assert day_findings[0].parsed_dt is not None
    assert (day_findings[0].parsed_dt.year, day_findings[0].parsed_dt.month) == (2023, 7)


# ---------------------------------------------------------------------------
# 3. UI Phase 2 Regressions (offscreen)
# ---------------------------------------------------------------------------

def test_ui_phase2_table_filter_sort_delete_presets_csv_shortcuts_backup_and_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    from src.ui.main_window import MainWindow
    from src.ui.widgets.override_dialog import OverrideDialog

    f_a = tmp_path / "alpha_report.txt"
    f_b = tmp_path / "beta_notes.txt"
    f_c = tmp_path / "gamma_fail.txt"
    for p, yr in ((f_a, 2023), (f_b, 2024), (f_c, 2023)):
        p.write_text(p.name, encoding="utf-8")
        dt = datetime(yr, 5, 10, 9, 0, 0)
        set_file_times(p, TimestampSet(dt, dt, dt))

    bak_mgr = BackupManager(tmp_path / "bak")
    win = MainWindow(backup_mgr=bak_mgr)

    # 1. Startup lazy invariant STILL intact: 0 eager QDateTimeEdits even with Preset Bar!
    assert len(win.findChildren(QDateTimeEdit)) == 0
    assert win.rule_panel.combo_preset.count() >= 5  # placeholder + 4 built-in presets

    # 2. Shortcuts registered on MainWindow
    shortcuts = {sc.key().toString() for sc in win.findChildren(QShortcut)}
    for expected_key in ("Ctrl+O", "Ctrl+Shift+O", "Ctrl+1", "Ctrl+2", "Ctrl+3", "Ctrl+4", "Esc"):
        assert expected_key in shortcuts

    # 3. Table search, status filter (all / warn / failed), header sorting, and multi-row removal
    win.scan_paths_sync([f_c, f_a, f_b])
    dt = win.drop_table
    assert dt.rowCount() == 3

    # Mark f_c as failed in row_results
    dt.row_results[os.path.normcase(str(f_c))] = ProcessResult(
        src_path=f_c, dst_path=f_c, success=False, message="模拟权限失败"
    )
    dt.refresh_rows("2023")

    win.edit_table_search.setText("alpha")
    assert dt.visible_row_count() == 1
    win.edit_table_search.clear()
    assert dt.visible_row_count() == 3

    # Filter: warn (alpha + gamma have 2023)
    win.filter_group.button(1).click()
    assert dt.visible_row_count() == 2
    # Filter: failed (gamma only)
    win.filter_group.button(2).click()
    assert dt.visible_row_count() == 1
    # Filter: all
    win.filter_group.button(0).click()
    assert dt.visible_row_count() == 3

    # Sort by filename ascending -> alpha, beta, gamma
    dt._on_header_clicked(dt.COL_NAME)
    assert [it.inspection.path.name for it in dt.plan_items] == [
        "alpha_report.txt",
        "beta_notes.txt",
        "gamma_fail.txt",
    ]

    # Multi-row deletion removes 2 items cleanly
    removed_n = dt.remove_rows([0, 2])
    assert removed_n == 2
    assert len(dt.plan_items) == 1
    assert dt.plan_items[0].inspection.path.name == "beta_notes.txt"

    # 4. Applying a built-in preset updates RulePanel cleanly
    fixed_idx = next(
        i
        for i in range(1, win.rule_panel.combo_preset.count())
        if "固定时间" in win.rule_panel.combo_preset.itemText(i)
    )
    win.rule_panel.combo_preset.setCurrentIndex(fixed_idx)
    assert win.rule_panel.dual_editor.created_editor.current_mode() == TrackMode.FIXED

    # 5. CSV export (UTF-8-BOM)
    csv_out = tmp_path / "report.csv"
    post_insp_a = FileInspection(
        path=f_a,
        is_dir=False,
        size=10,
        ext=".txt",
        detected_format="普通文件 / 通用容器",
        fs_times=TimestampSet(
            datetime(2024, 5, 10, 9, 0, 0),
            datetime(2024, 5, 10, 10, 0, 0),
            datetime(2024, 5, 10, 10, 0, 0),
        ),
    )
    win._last_process_results = [
        ProcessResult(
            src_path=f_a,
            dst_path=f_a,
            success=True,
            message="ok",
            updated_layers=["Win32 NTFS"],
            post_inspection=post_insp_a,
        ),
        ProcessResult(src_path=f_c, dst_path=f_c, success=False, message="权限拒绝"),
    ]
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(csv_out), "CSV")),
    )
    win._export_results_csv()
    raw_csv = csv_out.read_bytes()
    assert raw_csv.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8-sig"))))
    assert len(rows) == 3
    assert rows[1][2] == "成功" and rows[1][3] == "2024-05-10 09:00:00"
    assert rows[2][2] == "失败" and "权限拒绝" in rows[2][7]

    # 6. OverrideDialog order-inversion warning & one-click auto-align
    inv_ts = TimestampSet(
        created=datetime(2024, 6, 10, 15, 0, 0),
        modified=datetime(2024, 6, 10, 10, 0, 0),
        accessed=datetime(2024, 6, 10, 9, 0, 0),
    )
    odlg = OverrideDialog("demo.txt", inv_ts, parent=win)
    assert not odlg.lbl_order_warn.isHidden()
    assert not odlg.btn_auto_align.isHidden()
    odlg._auto_align_order()
    assert odlg.lbl_order_warn.isHidden()
    assert odlg.dt_created.dateTime() <= odlg.dt_modified.dateTime() <= odlg.dt_accessed.dateTime()
    odlg.close()

    # 7. BackupTab total size badge & restored_paths signal
    b_batch = bak_mgr.create_backup([f_b], [], description="ui bak")
    bt = win.page_backup
    bt.refresh_batches()
    assert "占用" in bt.lbl_count.text()
    assert bt.table.rowCount() == 1

    emitted_paths: list[list[Path]] = []
    bt.restored_paths.connect(lambda ps: emitted_paths.append(ps))
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    )
    bt._on_restored([{"path": str(f_b), "success": True}])
    assert len(emitted_paths) == 1 and emitted_paths[0] == [f_b]

    win.close()
