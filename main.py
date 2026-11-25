"""Application entry point for TimeForge (supports GUI and --smoke-test verification)."""

from __future__ import annotations

import argparse
import ctypes
import io
import os
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

import piexif
import pikepdf
from PIL import Image
from PySide6.QtWidgets import QApplication

from src.core.backup_manager import BackupManager
from src.core.models import FilePlanItem, ProcessOptions, RuleMode, TimeRule, TimestampSet
from src.core.processor import inspect_file, process_batch
from src.core.rule_engine import compute_target_timestamps
from src.core.win_fs import copy_preserving_timestamps, get_file_times, set_file_times
from src.core.zip_ntfs import create_preserving_zip, extract_preserving_zip
from src.ui.main_window import MainWindow
from src.ui.theme import APP_QSS


def _attach_parent_console_on_windows() -> None:
    """Attach to parent console when a --windowed PyInstaller exe runs from a terminal."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        if kernel32.AttachConsole(-1):
            if sys.stdout is None or getattr(sys.stdout, "closed", False):
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            if sys.stderr is None or getattr(sys.stderr, "closed", False):
                sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    except Exception:
        pass


def _run_smoke_test(log_path: str | None = None) -> int:
    """Run an end-to-end internal smoke test covering core formats, Win32 NTFS, ZIP 0x000a, and GUI."""
    lines: list[str] = []

    def _log(msg: str) -> None:
        lines.append(msg)
        if sys.stdout is not None:
            print(msg, flush=True)

    with tempfile.TemporaryDirectory(prefix="timeforge_smoke_") as tmpdir_str:
        tmp = Path(tmpdir_str)
        src_dir = tmp / "src"
        out_dir = tmp / "out"
        bak_dir = tmp / "bak"
        src_dir.mkdir(parents=True, exist_ok=True)

        old_dt = datetime(2023, 6, 15, 11, 22, 30)
        old_ts = TimestampSet(created=old_dt, modified=old_dt, accessed=old_dt)

        # 1. Sample DOCX
        docx_p = src_dir / "sample.docx"
        with zipfile.ZipFile(docx_p, "w") as zf:
            zf.writestr(
                "[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/docProps/core.xml" '
                'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                "</Types>",
            )
            zf.writestr(
                "docProps/core.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:dcterms="http://purl.org/dc/terms/" '
                'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                '<dcterms:created xsi:type="dcterms:W3CDTF">2023-06-15T03:22:30Z</dcterms:created>'
                '<dcterms:modified xsi:type="dcterms:W3CDTF">2023-06-15T03:22:30Z</dcterms:modified>'
                "</cp:coreProperties>",
            )
        set_file_times(docx_p, old_ts)

        # 2. Sample PDF
        pdf_p = src_dir / "sample.pdf"
        pdf = pikepdf.Pdf.new()
        pdf.add_blank_page()
        pdf.docinfo["/Producer"] = "Microsoft Word"
        pdf.docinfo["/CreationDate"] = "D:20230615112230+08'00'"
        pdf.docinfo["/ModDate"] = "D:20230615112230+08'00'"
        pdf.save(pdf_p)
        set_file_times(pdf_p, old_ts)

        # 3. Sample JPEG
        jpg_p = src_dir / "sample.jpg"
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (120, 180, 220)).save(buf, format="JPEG")
        ed = {
            "0th": {piexif.ImageIFD.DateTime: b"2023:06:15 11:22:30"},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2023:06:15 11:22:30"},
            "GPS": {},
            "1st": {},
            "thumbnail": None,
        }
        piexif.insert(piexif.dump(ed), buf.getvalue(), str(jpg_p))
        set_file_times(jpg_p, old_ts)

        # Process batch (2023 -> 2024)
        rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
        opts = ProcessOptions(output_mode="output_dir", output_dir=out_dir)
        plan = []
        for fp in (docx_p, pdf_p, jpg_p):
            insp = inspect_file(fp, old_year_watch="2023")
            plan.append(
                FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))
            )

        results = process_batch(plan, rule, opts, backup_mgr=BackupManager(bak_dir))
        assert all(r.success for r in results), f"Process failed: {results}"
        for r in results:
            assert r.post_inspection is not None and not r.post_inspection.has_warnings
            assert r.post_inspection.fs_times.created.year == 2024
            assert r.post_inspection.fs_times.modified.year == 2024

        # Verify preserving copy
        copy_dir = tmp / "copied"
        copy_res = copy_preserving_timestamps([out_dir], copy_dir)
        assert all(c["matched"] for c in copy_res)

        # Verify preserving ZIP (NTFS 0x000a) pack & extract
        zip_p = tmp / "bundle.zip"
        create_preserving_zip([out_dir], zip_p)
        ext_dir = tmp / "extracted"
        ext_res = extract_preserving_zip(zip_p, ext_dir)
        assert ext_res and all(e["matched"] and e["restored_times"].created.year == 2024 for e in ext_res)
        assert get_file_times(zip_p).created.year == 2024

        # Verify headless Qt MainWindow creation
        app = QApplication.instance() or QApplication([])
        app.setStyleSheet(APP_QSS)
        win = MainWindow(backup_mgr=BackupManager(bak_dir))
        win.scan_paths_sync([docx_p, pdf_p, jpg_p])
        assert len(win.drop_table.plan_items) == 3
        win.close()
        _log("SMOKE_TEST_OK")

    if log_path:
        Path(log_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TimeForge - 文件时间全链路修改工具")
    parser.add_argument("--smoke-test", action="store_true", help="Run headless verification smoke test")
    parser.add_argument("--smoke-test-log", default=None, help="Optional file path to write smoke test output")
    args, qt_args = parser.parse_known_args()

    if args.smoke_test:
        _attach_parent_console_on_windows()
        return _run_smoke_test(args.smoke_test_log)

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("TimeForge")
    app.setStyleSheet(APP_QSS)

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
