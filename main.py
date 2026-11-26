"""Application entry point for TimeForge (supports GUI, --version, and --smoke-test)."""

from __future__ import annotations

import argparse
import ctypes
import faulthandler
import logging
import os
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Optional

from src.__version__ import APP_DESCRIPTION, APP_NAME, APP_VERSION

_CLI_FLAGS = frozenset({"-h", "--help", "-V", "--version", "--smoke-test", "--smoke-test-log"})
_SINGLE_INSTANCE_MUTEX = "Local\\TimeForge_SingleInstance_v1"
_ERROR_ALREADY_EXISTS = 183


def _resource_path(relative_path: str) -> Path:
    """Resolve a bundled resource path in both frozen PyInstaller and source runs."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative_path


def _has_cli_flag(argv: list[str]) -> bool:
    for arg in argv:
        if arg in _CLI_FLAGS or arg.startswith("--smoke-test-log="):
            return True
    return False


def _attach_parent_console_on_windows() -> None:
    """Attach to parent console when a windowed exe runs from a terminal and force UTF-8 I/O."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        attached = False
        if sys.stdout is None or getattr(sys.stdout, "closed", False) or sys.stderr is None or getattr(sys.stderr, "closed", False):
            attached = bool(kernel32.AttachConsole(-1))
        if attached:
            try:
                kernel32.SetConsoleOutputCP(65001)
            except Exception:
                pass
            if sys.stdout is None or getattr(sys.stdout, "closed", False):
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            if sys.stderr is None or getattr(sys.stderr, "closed", False):
                sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not getattr(stream, "closed", False):
                reconfigure = getattr(stream, "reconfigure", None)
                if callable(reconfigure):
                    try:
                        reconfigure(encoding="utf-8", errors="replace")
                    except Exception:
                        pass
    except Exception:
        pass


def _get_log_dir() -> Path:
    """Return the persistent user log directory, falling back to temp if needed."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    candidates = []
    if local_app_data:
        candidates.append(Path(local_app_data) / APP_NAME / "logs")
    candidates.append(Path.home() / f".{APP_NAME.lower()}" / "logs")

    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            continue

    import tempfile

    fallback = Path(tempfile.gettempdir()) / APP_NAME / "logs"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _setup_logging() -> tuple[Path, Optional[IO[str]]]:
    """Configure rotating UTF-8 file logging and native faulthandler crash dumps."""
    log_dir = _get_log_dir()
    log_file = log_dir / "timeforge.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == log_file for h in root_logger.handlers):
        try:
            handler = RotatingFileHandler(
                log_file,
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            root_logger.addHandler(handler)
        except OSError:
            pass

    fault_fh: Optional[IO[str]] = None
    try:
        fault_fh = open(log_dir / "faulthandler.log", "a", encoding="utf-8", errors="replace")
        faulthandler.enable(file=fault_fh, all_threads=True)
    except Exception:
        if fault_fh is not None:
            try:
                fault_fh.close()
            except Exception:
                pass
            fault_fh = None

    return log_dir, fault_fh


def _install_exception_hooks(log_dir: Path, interactive: bool) -> None:
    """Log uncaught main-thread and worker-thread exceptions and notify GUI users cleanly."""
    logger = logging.getLogger("timeforge.crash")

    def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))
        formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        if interactive and threading.current_thread() is threading.main_thread():
            try:
                from PySide6.QtWidgets import QApplication, QMessageBox

                if QApplication.instance() is not None:
                    summary = f"{exc_type.__name__}: {exc_value}"
                    box = QMessageBox()
                    box.setIcon(QMessageBox.Icon.Critical)
                    box.setWindowTitle(f"{APP_NAME} 发生异常")
                    box.setText(f"程序遇到未处理的错误：\n{summary}")
                    box.setInformativeText(f"详细日志已保存至：\n{log_dir}")
                    box.setDetailedText(formatted)
                    box.exec()
                    return
            except Exception:
                pass
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        thread_name = args.thread.name if args.thread else "unknown"
        logger.critical(
            "Unhandled exception in thread %s",
            thread_name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook


class _SingleInstanceGuard:
    """Zero-dependency Windows single-instance mutex guard with window activation."""

    def __init__(self, mutex_name: str = _SINGLE_INSTANCE_MUTEX) -> None:
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            handle = kernel32.CreateMutexW(None, False, self._mutex_name)
            last_err = ctypes.get_last_error()
            if not handle:
                return True
            if last_err == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                self._activate_existing_window()
                return False
            self._handle = handle
            return True
        except Exception:
            return True

    @staticmethod
    def _activate_existing_window() -> None:
        if sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            sw_restore = 9
            sw_show = 5
            enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            matched_hwnd: list[int] = []

            def _callback(hwnd: int, _lparam: int) -> bool:
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                if title.startswith(APP_NAME):
                    matched_hwnd.append(hwnd)
                    return False
                return True

            user32.EnumWindows(enum_proc_type(_callback), 0)
            if matched_hwnd:
                hwnd = matched_hwnd[0]
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, sw_restore)
                else:
                    user32.ShowWindow(hwnd, sw_show)
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def release(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


def _run_smoke_test(log_path: str | None = None) -> int:
    """Run an end-to-end internal smoke test covering core formats, Win32 NTFS, ZIP 0x000a, and GUI."""
    # Lazy-import all heavy format/core/GUI libraries only when --smoke-test is invoked.
    import io
    import tempfile
    import zipfile
    from datetime import datetime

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
        win.shutdown_all_workers()
        app.processEvents()
        _log("SMOKE_TEST_OK")

    if log_path:
        Path(log_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def main() -> int:
    if _has_cli_flag(sys.argv[1:]):
        _attach_parent_console_on_windows()

    parser = argparse.ArgumentParser(description=APP_DESCRIPTION)
    parser.add_argument("-V", "--version", action="store_true", help="Show version information and exit")
    parser.add_argument("--smoke-test", action="store_true", help="Run headless verification smoke test")
    parser.add_argument("--smoke-test-log", default=None, help="Optional file path to write smoke test output")
    args, qt_args = parser.parse_known_args()

    if args.version:
        print(f"{APP_NAME} {APP_VERSION}", flush=True)
        return 0

    log_dir, fault_fh = _setup_logging()
    is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
    interactive = not args.smoke_test and not is_offscreen
    _install_exception_hooks(log_dir, interactive=interactive)

    logger = logging.getLogger("timeforge.main")
    guard: Optional[_SingleInstanceGuard] = None

    try:
        if args.smoke_test:
            logger.info("Running smoke test (%s %s)", APP_NAME, APP_VERSION)
            return _run_smoke_test(args.smoke_test_log)

        if not is_offscreen and os.environ.get("TIMEFORGE_ALLOW_MULTI") != "1":
            guard = _SingleInstanceGuard()
            if not guard.acquire():
                logger.info("Secondary instance detected; activated existing window and exiting.")
                return 0

        from PySide6.QtGui import QFont, QIcon
        from PySide6.QtWidgets import QApplication

        try:
            from src.ui.theme import APP_QSS, create_app_font
        except ImportError:
            from src.ui.theme import APP_QSS

            create_app_font = None

        from src.ui.main_window import MainWindow

        app = QApplication([sys.argv[0], *qt_args])
        app.setApplicationName(APP_NAME)
        app.setApplicationVersion(APP_VERSION)
        app.setOrganizationName(APP_NAME)
        app.setQuitOnLastWindowClosed(True)

        icon_path = _resource_path("assets/timeforge.ico")
        if icon_path.is_file():
            app.setWindowIcon(QIcon(str(icon_path)))

        if callable(create_app_font):
            app.setFont(create_app_font())
        else:
            app.setFont(QFont("Microsoft YaHei UI", 10))

        app.setStyleSheet(APP_QSS)

        logger.info("Starting %s %s (frozen=%s)", APP_NAME, APP_VERSION, getattr(sys, "frozen", False))
        window = MainWindow()
        app.aboutToQuit.connect(window.shutdown_all_workers)
        window.show()
        rc = app.exec()

        window.shutdown_all_workers()
        app.processEvents()
        del window
        return rc
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not getattr(stream, "closed", False):
                try:
                    stream.flush()
                except Exception:
                    pass
        logging.shutdown()
        if fault_fh is not None:
            try:
                faulthandler.disable()
                fault_fh.close()
            except Exception:
                pass
        if guard is not None:
            guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
