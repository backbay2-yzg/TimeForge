"""End-to-end real QThread worker tests, adversarial edge cases, and scale sanity checks."""

from __future__ import annotations

import time as time_mod
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytest
from PySide6.QtCore import QEventLoop, Qt, QThread, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from src.core.backup_manager import BackupManager
from src.core.models import (
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    RuleMode,
    TimeRule,
    TimestampSet,
)
from src.core.processor import inspect_file, process_batch
from src.core.rule_engine import compute_target_timestamps
from src.core.win_fs import get_file_times, set_file_times


def _ensure_offscreen_app(monkeypatch: pytest.MonkeyPatch) -> QApplication:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _wait_worker_finished(
    app: QApplication, worker: Optional[QThread], timeout_ms: int = 10000
) -> None:
    """Deterministically wait for a real QThread worker to finish using QEventLoop."""
    if worker is None:
        return
    loop = QEventLoop()
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        loop.quit()

    worker.finished.connect(loop.quit)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(_on_timeout)
    timer.start(timeout_ms)

    if worker.isRunning():
        loop.exec()
    timer.stop()
    app.processEvents()
    assert not timed_out, f"Worker {type(worker).__name__} timed out after {timeout_ms}ms"
    try:
        assert not worker.isRunning()
    except RuntimeError:
        # C++ QThread object was already deleted cleanly via deleteLater() on finished
        pass


# ---------------------------------------------------------------------------
# 1. Real ScanWorker E2E
# ---------------------------------------------------------------------------

def test_e2e_scan_worker_populates_table_and_unlocks_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _ensure_offscreen_app(monkeypatch)
    from src.ui.main_window import MainWindow

    root_dir = tmp_path / "scan_tree"
    sub_dir = root_dir / "nested"
    sub_dir.mkdir(parents=True)
    f1 = root_dir / "root_doc.txt"
    f2 = sub_dir / "nested_doc.txt"
    f1.write_text("root", encoding="utf-8")
    f2.write_text("nested", encoding="utf-8")
    ts = TimestampSet(
        datetime(2023, 5, 10, 9, 0, 0),
        datetime(2023, 5, 10, 10, 0, 0),
        datetime(2023, 5, 10, 10, 0, 0),
    )
    set_file_times(f1, ts)
    set_file_times(f2, ts)

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    win.scan_paths([root_dir])
    worker = win._scan_worker
    assert worker is not None
    _wait_worker_finished(app, worker)

    assert win.drop_table.rowCount() == 2
    assert not win._is_batch_busy()
    assert win.drop_table.isEnabled()
    assert win.rule_panel.isEnabled()
    assert win.btn_execute.isEnabled()
    assert win.btn_rescan.isEnabled()
    assert win.btn_clear.isEnabled()
    assert win.btn_cancel_batch.isHidden()
    win.close()


# ---------------------------------------------------------------------------
# 2. Real CopyPlanWorker E2E
# ---------------------------------------------------------------------------

def test_e2e_copy_tab_real_worker_preserves_times_and_unlocks_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _ensure_offscreen_app(monkeypatch)
    from src.ui.main_window import MainWindow

    src_dir = tmp_path / "copy_src"
    src_dir.mkdir()
    f1 = src_dir / "memo.txt"
    f1.write_text("preserve me", encoding="utf-8")
    orig_ts = TimestampSet(
        datetime(2023, 4, 15, 8, 30, 0),
        datetime(2023, 4, 16, 17, 45, 0),
        datetime(2023, 4, 16, 17, 45, 0),
    )
    set_file_times(f1, orig_ts)
    set_file_times(src_dir, orig_ts)

    dst_dir = tmp_path / "copy_dst"
    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    ct = win.page_copy
    ct.src_list.add_paths([src_dir])
    ct._on_paths_added([src_dir])
    ct.edit_dst.setText(str(dst_dir))
    ct.rebuild_preview()

    ct._start_copy()
    worker = ct._worker
    assert worker is not None
    _wait_worker_finished(app, worker)

    copied_file = dst_dir / "copy_src" / "memo.txt"
    assert copied_file.is_file()
    got_ts = get_file_times(copied_file)
    assert got_ts.created == orig_ts.created
    assert got_ts.modified == orig_ts.modified
    assert not ct.is_busy()
    assert ct.btn_run.isEnabled()
    assert ct.dual_editor.isEnabled()
    assert ct.src_list.isEnabled()
    assert ct.btn_open_dst.isEnabled()
    assert ct.btn_cancel.isHidden()
    win.close()


# ---------------------------------------------------------------------------
# 3. Real ArchiveCreateWorker & ArchiveExtractWorker E2E
# ---------------------------------------------------------------------------

def test_e2e_archive_tab_real_pack_and_extract_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _ensure_offscreen_app(monkeypatch)
    from src.ui.main_window import MainWindow

    src_dir = tmp_path / "arc_src"
    src_dir.mkdir()
    f1 = src_dir / "payload.txt"
    f1.write_text("zip payload", encoding="utf-8")
    orig_ts = TimestampSet(
        datetime(2023, 3, 20, 9, 15, 10),
        datetime(2023, 3, 21, 14, 25, 30),
        datetime(2023, 3, 21, 14, 25, 30),
    )
    set_file_times(f1, orig_ts)
    set_file_times(src_dir, orig_ts)

    arc_path = tmp_path / "bundle.zip"
    ext_dir = tmp_path / "bundle_extracted"

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))
    at = win.page_archive
    at.pack_list.add_paths([src_dir])
    at._on_pack_paths_added([src_dir])
    at.edit_pack_out.setText(str(arc_path))

    # 1. Real ArchiveCreateWorker
    at._start_pack()
    pack_worker = at._pack_worker
    assert pack_worker is not None
    _wait_worker_finished(app, pack_worker)

    assert arc_path.is_file()
    assert not at.is_busy()
    assert at.btn_pack.isEnabled()
    assert at.pack_list.isEnabled()
    assert at.btn_pack_cancel.isHidden()

    # 2. Real ArchiveExtractWorker
    at.edit_ext_src.setText(str(arc_path))
    at.edit_ext_dst.setText(str(ext_dir))
    at._start_extract()
    ext_worker = at._extract_worker
    assert ext_worker is not None
    _wait_worker_finished(app, ext_worker)

    restored_f = ext_dir / "arc_src" / "payload.txt"
    assert restored_f.is_file()
    restored_ts = get_file_times(restored_f)
    assert restored_ts.created == orig_ts.created
    assert restored_ts.modified == orig_ts.modified
    assert at.ext_table.rowCount() >= 2
    assert not at.is_busy()
    assert at.btn_extract.isEnabled()
    assert at.edit_ext_src.isEnabled()
    assert at.btn_ext_cancel.isHidden()
    win.close()


# ---------------------------------------------------------------------------
# 4. Real BackupTab RestoreWorker E2E
# ---------------------------------------------------------------------------

def test_e2e_backup_tab_real_restore_worker_and_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _ensure_offscreen_app(monkeypatch)
    from src.ui.main_window import MainWindow

    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    )
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    )

    work_dir = tmp_path / "inplace_work"
    work_dir.mkdir()
    doc = work_dir / "contract.txt"
    doc.write_text("original text", encoding="utf-8")
    orig_ts = TimestampSet(
        datetime(2023, 2, 14, 10, 0, 0),
        datetime(2023, 2, 15, 16, 0, 0),
        datetime(2023, 2, 15, 16, 0, 0),
    )
    set_file_times(doc, orig_ts)
    set_file_times(work_dir, orig_ts)

    bak_mgr = BackupManager(tmp_path / "bak")
    insp = inspect_file(doc, old_year_watch="2023")
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="in_place", create_backup=True, sync_folder_times=True)
    res = process_batch(
        [FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))],
        rule,
        opts,
        backup_mgr=bak_mgr,
    )
    assert res[0].success
    assert get_file_times(doc).created.year == 2024
    doc.write_text("mutated after edit", encoding="utf-8")

    win = MainWindow(backup_mgr=bak_mgr)
    bt = win.page_backup
    bt.refresh_batches()
    assert bt.table.rowCount() == 1
    bt.table.selectRow(0)

    emitted: list[list[Path]] = []
    bt.restored_paths.connect(lambda ps: emitted.append(ps))

    bt._restore_selected()
    worker = bt._worker
    assert worker is not None
    _wait_worker_finished(app, worker)

    assert doc.read_text(encoding="utf-8") == "original text"
    assert get_file_times(doc).created == orig_ts.created
    assert get_file_times(doc).modified == orig_ts.modified
    assert len(emitted) == 1 and doc in emitted[0]
    assert not bt.is_busy()
    assert bt.btn_restore.isEnabled()
    assert bt.table.isEnabled()
    assert bt.btn_cancel.isHidden()
    win.close()


# ---------------------------------------------------------------------------
# 5. Worker Error Handlers Unlock UI Cleanly
# ---------------------------------------------------------------------------

def test_e2e_worker_error_handlers_reset_busy_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_offscreen_app(monkeypatch)
    from src.ui.main_window import MainWindow

    criticals: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        staticmethod(lambda _p, title, msg: criticals.append(f"{title}:{msg}") or QMessageBox.StandardButton.Ok),
    )

    win = MainWindow(backup_mgr=BackupManager(tmp_path / "bak"))

    # Batch scan/process error
    win._process_busy = True
    win._set_batch_busy(True, "running")
    win._on_worker_error("disk full")
    assert not win._is_batch_busy()
    assert win.btn_execute.isEnabled()
    assert win.drop_table.isEnabled()
    assert win.rule_panel.isEnabled()
    assert win.btn_cancel_batch.isHidden()

    # CopyTab error
    ct = win.page_copy
    ct._set_busy_ui(True)
    ct._on_error("copy permission denied")
    assert not ct.is_busy()
    assert ct.btn_run.isEnabled()
    assert ct.dual_editor.isEnabled()
    assert ct.btn_cancel.isHidden()

    # ArchiveTab pack & extract errors
    at = win.page_archive
    at._set_pack_busy_ui(True)
    at._on_pack_error("zip write failed")
    assert not at.is_busy()
    assert at.btn_pack.isEnabled()
    assert at.lbl_pack_result.objectName() == "BadgeWarn"
    assert at.btn_pack_cancel.isHidden()

    at._set_ext_busy_ui(True)
    at._on_ext_error("corrupt archive")
    assert not at.is_busy()
    assert at.btn_extract.isEnabled()
    assert at.edit_ext_src.isEnabled()
    assert at.btn_ext_cancel.isHidden()

    # BackupTab restore error
    bt = win.page_backup
    bt._is_busy = True
    bt._sync_selection_buttons()
    bt._on_error("restore failed")
    assert not bt.is_busy()
    assert bt.btn_refresh.isEnabled()
    assert bt.table.isEnabled()
    assert bt.btn_cancel.isHidden()

    assert len(criticals) == 5
    win.close()


# ---------------------------------------------------------------------------
# 6. Adversarial Inputs: Zero-Byte Files, Mismatched Extensions, Corrupt Manifest
# ---------------------------------------------------------------------------

def test_adversarial_zero_byte_mismatched_ext_and_corrupt_backup_manifest(
    tmp_path: Path,
) -> None:
    adv_dir = tmp_path / "adversarial"
    adv_dir.mkdir()

    # Zero-byte files across all major handler extensions
    zero_files: list[Path] = []
    for ext in (".jpg", ".pdf", ".docx", ".mp4", ".zip"):
        p = adv_dir / f"empty{ext}"
        p.write_bytes(b"")
        zero_files.append(p)

    # Mismatched extensions (plain text / random garbage disguised as binary formats)
    fake_jpg = adv_dir / "actually_text.jpg"
    fake_jpg.write_text("not a jpeg at all", encoding="utf-8")
    fake_docx = adv_dir / "garbage.docx"
    fake_docx.write_bytes(b"\x01\x02\x03\x04NOT_A_ZIP_HEADER_GARBAGE")

    all_adv = zero_files + [fake_jpg, fake_docx]
    old_ts = TimestampSet(
        datetime(2023, 6, 1, 9, 0, 0),
        datetime(2023, 6, 1, 10, 0, 0),
        datetime(2023, 6, 1, 10, 0, 0),
    )
    for p in all_adv:
        set_file_times(p, old_ts)

    # inspect_file must never raise unhandled exceptions on adversarial inputs
    inspections = [inspect_file(p, old_year_watch="2023") for p in all_adv]
    assert len(inspections) == len(all_adv)

    # process_batch must return structured ProcessResult objects without crashing
    rule = TimeRule(mode=RuleMode.YEAR_REPLACE, target_year=2024, old_year_watch="2023")
    opts = ProcessOptions(output_mode="output_dir", output_dir=tmp_path / "adv_out")
    plan = [
        FilePlanItem(inspection=insp, computed_target=compute_target_timestamps(insp, rule))
        for insp in inspections
    ]
    results = process_batch(plan, rule, opts)
    assert len(results) == len(all_adv)
    assert all(isinstance(r.success, bool) for r in results)

    # Corrupt backup manifest.json must be skipped gracefully while valid batches load cleanly
    bak_root = tmp_path / "corrupt_bak"
    mgr = BackupManager(bak_root)
    good_f = tmp_path / "valid.txt"
    good_f.write_text("ok", encoding="utf-8")
    good_batch = mgr.create_backup([good_f], [], description="valid batch")

    bad_dir = bak_root / "20240101_000000_corrupt"
    bad_dir.mkdir(parents=True)
    (bad_dir / "manifest.json").write_text("{truncated_json", encoding="utf-8")

    listed = mgr.list_backups()
    assert len(listed) == 1
    assert listed[0].batch_id == good_batch.batch_id


# ---------------------------------------------------------------------------
# 7. Scale Sanity Test (1,000 items in DropTableWidget)
# ---------------------------------------------------------------------------

def test_scale_drop_table_1000_items_refresh_select_and_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_offscreen_app(monkeypatch)
    from src.core.models import TraceFinding
    from src.ui.widgets.drop_table import DropTableWidget

    dt = DropTableWidget()
    ts_2023 = TimestampSet(
        datetime(2023, 5, 1, 9, 0, 0),
        datetime(2023, 5, 1, 10, 0, 0),
        datetime(2023, 5, 1, 10, 0, 0),
    )
    ts_2024 = TimestampSet(
        datetime(2024, 5, 1, 9, 0, 0),
        datetime(2024, 5, 1, 10, 0, 0),
        datetime(2024, 5, 1, 10, 0, 0),
    )

    items: list[FilePlanItem] = []
    for i in range(1000):
        is_warn = (i % 2) == 0
        insp = FileInspection(
            path=Path(f"C:/scale/folder_{i // 50}/file_{i:04d}.docx"),
            is_dir=False,
            size=2048,
            ext=".docx",
            detected_format="Office OOXML (新版)",
            fs_times=ts_2023 if is_warn else ts_2024,
            findings=[
                TraceFinding(
                    "文件系统",
                    "创建时间",
                    "2023-05-01 09:00:00" if is_warn else "2024-05-01 09:00:00",
                    ts_2023.created if is_warn else ts_2024.created,
                    severity="warning" if is_warn else "ok",
                )
            ],
        )
        items.append(FilePlanItem(inspection=insp, selected=True, computed_target=ts_2024))

    dt.plan_items = items
    t0 = time_mod.perf_counter()
    dt.refresh_rows("2023")
    dt.select_all(False)
    assert dt.check_header.check_state() == Qt.CheckState.Unchecked
    dt.select_all(True)
    assert dt.check_header.check_state() == Qt.CheckState.Checked
    dt.set_filter(keyword="file_05", mode="warn")
    elapsed = time_mod.perf_counter() - t0

    assert dt.rowCount() == 1000
    # file_0500..file_0599 = 100 files, half (even indices) have warnings -> 50 visible
    assert dt.visible_row_count() == 50
    assert elapsed < 1.0, f"1000-row table ops exceeded 1.0s budget: {elapsed:.3f}s"
