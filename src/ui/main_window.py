"""Main application window for TimeForge."""

from __future__ import annotations

import csv
import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.models import FileInspection, ProcessOptions, ProcessResult, TimeRule
from src.ui.widgets.common import is_test_or_offscreen_env
from src.ui.widgets.drop_table import DropTableWidget
from src.ui.widgets.rule_panel import RulePanel

if TYPE_CHECKING:
    from src.core.backup_manager import BackupManager
    from src.ui.widgets.archive_tab import ArchiveTab
    from src.ui.widgets.backup_tab import BackupTab
    from src.ui.widgets.copy_tab import CopyTab
    from src.ui.workers import ProcessWorker, ScanWorker

try:
    import src.__version__ as _ver_mod

    APP_NAME = getattr(_ver_mod, "APP_NAME", "TimeForge")
    APP_VERSION = getattr(_ver_mod, "APP_VERSION", "1.0.0")
    APP_LICENSE = getattr(_ver_mod, "APP_LICENSE", "GPL-3.0-or-later")
    APP_REPO_URL = getattr(_ver_mod, "APP_REPO_URL", "https://github.com/backbay2-yzg/TimeForge")
except ImportError:
    APP_NAME = "TimeForge"
    APP_VERSION = "1.0.0"
    APP_LICENSE = "GPL-3.0-or-later"
    APP_REPO_URL = "https://github.com/backbay2-yzg/TimeForge"


class MainWindow(QMainWindow):
    """Primary desktop window hosting batch modifier, copy, archive, and backup tabs."""

    def __init__(self, backup_mgr: Optional[BackupManager] = None) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} - 文件时间修改工具")
        self.resize(1120, 700)
        self.setMinimumSize(920, 600)

        self._is_closing = False
        self._scan_busy = False
        self._process_busy = False
        self._backup_mgr: Optional[BackupManager] = backup_mgr
        self._scan_worker: Optional[ScanWorker] = None
        self._process_worker: Optional[ProcessWorker] = None
        self._active_process_options: Optional[ProcessOptions] = None
        self._last_output_paths: list[Path] = []
        self._last_output_root: Optional[Path] = None
        self._last_process_results: list[ProcessResult] = []
        self._last_scan_roots: list[Path] = []
        self._last_preview_rule: Optional[TimeRule] = None
        self._pending_watch_year: Optional[str] = None

        self._page_copy: Optional[CopyTab] = None
        self._page_archive: Optional[ArchiveTab] = None
        self._page_backup: Optional[BackupTab] = None

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self.recompute_preview)

        self._watch_timer = QTimer(self)
        self._watch_timer.setSingleShot(True)
        self._watch_timer.setInterval(120)
        self._watch_timer.timeout.connect(self._flush_watch_year_change)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ---- Top Navigation Bar ----
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_bar.setMinimumHeight(46)
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(16, 4, 16, 4)
        top_lay.setSpacing(6)

        lbl_title = QLabel(APP_NAME)
        lbl_title.setObjectName("BrandTitle")
        lbl_title.setToolTip(
            f"{APP_NAME} v{APP_VERSION}\n支持 Win32 NTFS、Office (OOXML/OLE2)、PDF、图片 EXIF/XMP、音视频原子与保时间 ZIP"
        )
        top_lay.addWidget(lbl_title)

        v_div = QFrame()
        v_div.setObjectName("VDivider")
        v_div.setFrameShape(QFrame.Shape.NoFrame)
        v_div.setFixedWidth(1)
        v_div.setFixedHeight(18)
        top_lay.addSpacing(4)
        top_lay.addWidget(v_div)
        top_lay.addSpacing(4)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        nav_items = [
            (0, "批量修改"),
            (1, "保时间复制"),
            (2, "压缩 / 解压"),
            (3, "备份还原"),
        ]
        for idx, text in nav_items:
            btn = QPushButton(text)
            btn.setObjectName("TopTabBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if idx == 0:
                btn.setChecked(True)
            self.nav_group.addButton(btn, idx)
            top_lay.addWidget(btn)

        top_lay.addStretch(1)

        self.btn_about = QPushButton("关于")
        self.btn_about.setObjectName("GhostMutedBtn")
        self.btn_about.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_about.setToolTip("查看版本、许可声明与日志目录")
        self.btn_about.clicked.connect(self._open_about_dialog)
        top_lay.addWidget(self.btn_about, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_reset_menu = QPushButton("恢复默认")
        self.btn_reset_menu.setObjectName("TopActionBtn")
        self.btn_reset_menu.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_menu.setToolTip("重置当前页面设置或全部页面恢复默认")
        self.reset_menu = QMenu(self)
        self.act_reset_current = QAction("重置当前页设置", self)
        self.act_reset_current.triggered.connect(self.reset_current_page)
        self.act_reset_all = QAction("全部页面恢复默认...", self)
        self.act_reset_all.triggered.connect(lambda: self.reset_all_pages(confirm=True))
        self.reset_menu.addAction(self.act_reset_current)
        self.reset_menu.addSeparator()
        self.reset_menu.addAction(self.act_reset_all)
        self.reset_menu.aboutToShow.connect(self._sync_reset_menu_state)
        self.btn_reset_menu.setMenu(self.reset_menu)
        top_lay.addWidget(self.btn_reset_menu, 0, Qt.AlignmentFlag.AlignVCenter)

        main_layout.addWidget(top_bar)

        # ---- Main Stacked Workspace (lazy-load Copy / Archive / Backup tabs) ----
        self.stack = QStackedWidget()
        self.page_batch = self._build_batch_page()
        self._ph_copy = QWidget()
        self._ph_archive = QWidget()
        self._ph_backup = QWidget()

        self.stack.addWidget(self.page_batch)
        self.stack.addWidget(self._ph_copy)
        self.stack.addWidget(self._ph_archive)
        self.stack.addWidget(self._ph_backup)
        main_layout.addWidget(self.stack, 1)

        self.nav_group.idClicked.connect(self._on_nav_clicked)
        self._setup_shortcuts()
        self._restore_settings()

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self._shortcut_add_files)
        QShortcut(QKeySequence("Ctrl+Shift+O"), self, activated=self._shortcut_add_dir)
        QShortcut(QKeySequence("Ctrl+1"), self, activated=lambda: self._switch_tab(0))
        QShortcut(QKeySequence("Ctrl+2"), self, activated=lambda: self._switch_tab(1))
        QShortcut(QKeySequence("Ctrl+3"), self, activated=lambda: self._switch_tab(2))
        QShortcut(QKeySequence("Ctrl+4"), self, activated=lambda: self._switch_tab(3))
        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._shortcut_execute)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._shortcut_execute)
        QShortcut(QKeySequence("Escape"), self, activated=self._shortcut_cancel)

    def _switch_tab(self, idx: int) -> None:
        btn = self.nav_group.button(idx)
        if btn is not None:
            btn.setChecked(True)
        self._on_nav_clicked(idx)

    def _shortcut_add_files(self) -> None:
        if self.stack.currentIndex() == 0 and not self._is_batch_busy():
            self._pick_files()

    def _shortcut_add_dir(self) -> None:
        if self.stack.currentIndex() == 0 and not self._is_batch_busy():
            self._pick_dir()

    def _shortcut_execute(self) -> None:
        if self.stack.currentIndex() == 0 and not self._is_batch_busy():
            self._start_process()

    def _shortcut_cancel(self) -> None:
        idx = self.stack.currentIndex()
        if idx == 0 and self._is_batch_busy():
            self._cancel_batch()
        elif idx == 1 and self._page_copy is not None and self._page_copy.is_busy():
            self._page_copy._cancel_copy()
        elif idx == 2 and self._page_archive is not None and self._page_archive.is_busy():
            self._page_archive._cancel_pack()
            self._page_archive._cancel_extract()
        elif idx == 3 and self._page_backup is not None and self._page_backup.is_busy():
            self._page_backup._cancel_restore()

    @property
    def backup_mgr(self) -> BackupManager:
        if self._backup_mgr is None:
            from src.core.backup_manager import BackupManager

            custom_dir: Optional[Path] = None
            if not is_test_or_offscreen_env():
                saved = str(QSettings("TimeForge", "TimeForge").value("paths/backup_dir", "")).strip()
                if saved:
                    custom_dir = Path(saved)
            self._backup_mgr = BackupManager(custom_dir) if custom_dir else BackupManager()
        return self._backup_mgr

    @backup_mgr.setter
    def backup_mgr(self, value: BackupManager) -> None:
        self._backup_mgr = value

    def _replace_stack_placeholder(self, index: int, placeholder: QWidget, widget: QWidget) -> None:
        was_current = self.stack.currentIndex() == index
        self.stack.removeWidget(placeholder)
        placeholder.deleteLater()
        self.stack.insertWidget(index, widget)
        if was_current:
            self.stack.setCurrentIndex(index)

    @property
    def page_copy(self) -> CopyTab:
        if self._page_copy is None:
            from src.ui.widgets.copy_tab import CopyTab

            tab = CopyTab()
            tab.packRequested.connect(self._send_copy_results_to_zip)
            self._page_copy = tab
            self._replace_stack_placeholder(1, self._ph_copy, tab)
        return self._page_copy

    @property
    def page_archive(self) -> ArchiveTab:
        if self._page_archive is None:
            from src.ui.widgets.archive_tab import ArchiveTab

            tab = ArchiveTab()
            self._page_archive = tab
            self._replace_stack_placeholder(2, self._ph_archive, tab)
        return self._page_archive

    @property
    def page_backup(self) -> BackupTab:
        if self._page_backup is None:
            from src.ui.widgets.backup_tab import BackupTab

            tab = BackupTab(self.backup_mgr)
            tab.backupDirChanged.connect(self._on_backup_dir_changed)
            tab.restored_paths.connect(self._on_backup_restored_paths)
            self._page_backup = tab
            self._replace_stack_placeholder(3, self._ph_backup, tab)
        return self._page_backup

    def _on_backup_dir_changed(self, new_dir: Path) -> None:
        from src.core.backup_manager import BackupManager

        self._backup_mgr = BackupManager(Path(new_dir))

    def _on_backup_restored_paths(self, restored: list[Path]) -> None:
        if self._is_batch_busy() or not restored or not self.drop_table.plan_items:
            return
        restored_keys = {os.path.normcase(os.path.abspath(os.fspath(p))) for p in restored}
        matched = [
            it.inspection.path
            for it in self.drop_table.plan_items
            if os.path.normcase(os.path.abspath(os.fspath(it.inspection.path))) in restored_keys
            and it.inspection.path.exists()
        ]
        if matched:
            from src.core.processor import inspect_file

            watch = self.rule_panel.edit_watch_year.text().strip()
            refreshed = [inspect_file(fp, old_year_watch=watch) for fp in matched]
            self.drop_table.add_or_update_inspections(refreshed, watch_year=watch)
            self.recompute_preview()
            self.lbl_batch_status.setText(f"已根据备份还原自动刷新 {len(refreshed)} 个文件的时间状态。")

    def _restore_settings(self) -> None:
        if is_test_or_offscreen_env():
            return
        s = QSettings("TimeForge", "TimeForge")
        geom = s.value("window/geometry")
        if geom is not None:
            self.restoreGeometry(geom)
        saved_watch = s.value("batch/watch_year")
        if saved_watch is not None:
            watch_str = str(saved_watch)
            was = self.rule_panel.edit_watch_year.blockSignals(True)
            try:
                self.rule_panel.edit_watch_year.setText(watch_str)
            finally:
                self.rule_panel.edit_watch_year.blockSignals(was)
            self.rule_panel._update_advanced_summary()

    def _save_settings(self) -> None:
        if is_test_or_offscreen_env():
            return
        s = QSettings("TimeForge", "TimeForge")
        s.setValue("window/geometry", self.saveGeometry())
        s.setValue("batch/watch_year", self.rule_panel.edit_watch_year.text().strip())

    def _get_last_dir(self) -> str:
        if is_test_or_offscreen_env():
            return ""
        return str(QSettings("TimeForge", "TimeForge").value("paths/last_batch_dir", ""))

    def _save_last_dir(self, path: Path) -> None:
        if is_test_or_offscreen_env():
            return
        d = path if path.is_dir() else path.parent
        QSettings("TimeForge", "TimeForge").setValue("paths/last_batch_dir", str(d))

    def _build_batch_page(self) -> QWidget:
        page = QWidget()
        root = QHBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Left Pane: Toolbar + 5-Column File Table + Status Footer ----
        left_pane = QFrame()
        left_pane.setObjectName("LeftPane")
        lp_lay = QVBoxLayout(left_pane)
        lp_lay.setContentsMargins(0, 0, 0, 0)
        lp_lay.setSpacing(0)

        sub_hdr = QFrame()
        sub_hdr.setObjectName("SubHeader")
        sub_hdr.setMinimumHeight(44)
        sh_lay = QHBoxLayout(sub_hdr)
        sh_lay.setContentsMargins(14, 4, 14, 4)
        sh_lay.setSpacing(8)

        self.btn_add_files = QPushButton("添加文件")
        self.btn_add_files.clicked.connect(self._pick_files)
        self.btn_add_dir = QPushButton("添加文件夹")
        self.btn_add_dir.clicked.connect(self._pick_dir)
        self.btn_rescan = QPushButton("重新检测")
        self.btn_rescan.setEnabled(False)
        self.btn_rescan.clicked.connect(self._rescan_all)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setEnabled(False)
        self.btn_clear.clicked.connect(self._clear_table)

        self.lbl_summary = QLabel("0 个文件")
        self.lbl_summary.setObjectName("BadgeInfo")

        for w in (self.btn_add_files, self.btn_add_dir, self.btn_rescan, self.btn_clear):
            sh_lay.addWidget(w)
        sh_lay.addStretch(1)
        sh_lay.addWidget(self.lbl_summary, 0, Qt.AlignmentFlag.AlignVCenter)
        lp_lay.addWidget(sub_hdr)

        # ---- Compact Search & Filter Strip ----
        filter_strip = QFrame()
        filter_strip.setObjectName("SourceStrip")
        fs_lay = QHBoxLayout(filter_strip)
        fs_lay.setContentsMargins(14, 5, 14, 5)
        fs_lay.setSpacing(8)

        self.edit_table_search = QLineEdit()
        self.edit_table_search.setPlaceholderText("搜索文件名或路径...")
        self.edit_table_search.setClearButtonEnabled(True)
        self.edit_table_search.textChanged.connect(self._on_table_filter_changed)
        fs_lay.addWidget(self.edit_table_search, 1)

        seg_filter = QFrame()
        seg_filter.setObjectName("SegTrack")
        sf_lay = QHBoxLayout(seg_filter)
        sf_lay.setContentsMargins(2, 2, 2, 2)
        sf_lay.setSpacing(2)
        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        self._filter_modes = ["all", "warn", "failed"]
        for f_idx, f_label in ((0, "全部"), (1, "仅告警"), (2, "仅失败")):
            f_btn = QPushButton(f_label)
            f_btn.setObjectName("SegBtn")
            f_btn.setCheckable(True)
            f_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if f_idx == 0:
                f_btn.setChecked(True)
            self.filter_group.addButton(f_btn, f_idx)
            sf_lay.addWidget(f_btn)
        self.filter_group.idClicked.connect(lambda _i: self._on_table_filter_changed())
        fs_lay.addWidget(seg_filter)
        lp_lay.addWidget(filter_strip)

        # ---- Failure Recovery / Report Strip (shown after batch completion) ----
        self.result_action_strip = QFrame()
        self.result_action_strip.setObjectName("SourceStrip")
        ra_lay = QHBoxLayout(self.result_action_strip)
        ra_lay.setContentsMargins(14, 5, 14, 5)
        ra_lay.setSpacing(8)
        self.lbl_result_hint = QLabel("")
        self.lbl_result_hint.setObjectName("MutedLabel")
        self.btn_filter_failed = QPushButton("仅看失败项")
        self.btn_filter_failed.setObjectName("GhostBtn")
        self.btn_filter_failed.clicked.connect(self._activate_failed_filter)
        self.btn_retry_failed = QPushButton("重试失败项")
        self.btn_retry_failed.setObjectName("DangerBtn")
        self.btn_retry_failed.clicked.connect(self._retry_failed_items)
        self.btn_export_csv = QPushButton("导出报告 (CSV)")
        self.btn_export_csv.clicked.connect(self._export_results_csv)
        ra_lay.addWidget(self.lbl_result_hint, 1)
        ra_lay.addWidget(self.btn_filter_failed)
        ra_lay.addWidget(self.btn_retry_failed)
        ra_lay.addWidget(self.btn_export_csv)
        self.result_action_strip.setVisible(False)
        lp_lay.addWidget(self.result_action_strip)

        self.drop_table = DropTableWidget()
        self.drop_table.pathsDropped.connect(self.scan_paths)
        self.drop_table.inspectRequested.connect(self._open_inspect_dialog)
        self.drop_table.overrideRequested.connect(self._open_override_dialog)
        self.drop_table.clearOverrideRequested.connect(self._clear_row_override)
        self.drop_table.selectionChangedCustom.connect(self._on_table_selection_or_rows_changed)
        lp_lay.addWidget(self.drop_table, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QVBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(4)

        self.batch_progress = QProgressBar()
        self.batch_progress.setTextVisible(False)
        self.batch_progress.setVisible(False)
        sb_lay.addWidget(self.batch_progress)

        self.lbl_batch_status = QLabel("就绪：拖入文件或文件夹即可扫描时间与内部元数据。")
        self.lbl_batch_status.setObjectName("MutedLabel")
        sb_lay.addWidget(self.lbl_batch_status)
        lp_lay.addWidget(status_bar)

        root.addWidget(left_pane, 1)

        # ---- Right Pane: Rule Panel + Pinned Action Footer ----
        right_pane = QFrame()
        right_pane.setObjectName("RightPane")
        right_pane.setFixedWidth(368)
        rp_lay = QVBoxLayout(right_pane)
        rp_lay.setContentsMargins(0, 0, 0, 0)
        rp_lay.setSpacing(0)

        self.rule_panel = RulePanel()
        self.rule_panel.ruleChanged.connect(self._schedule_recompute_preview)
        self.rule_panel.rerollRequested.connect(self.recompute_preview)
        self.rule_panel.rulesReset.connect(
            lambda: self.lbl_batch_status.setText("已恢复默认时间规则。")
        )
        self.rule_panel.watchYearChanged.connect(self._schedule_watch_year_change)
        self.btn_reroll = self.rule_panel.btn_reroll
        rp_lay.addWidget(self.rule_panel, 1)

        action_footer = QFrame()
        action_footer.setObjectName("ActionFooter")
        af_lay = QVBoxLayout(action_footer)
        af_lay.setContentsMargins(14, 10, 14, 12)
        af_lay.setSpacing(8)

        post_row = QHBoxLayout()
        post_row.setSpacing(6)
        self.btn_open_output = QPushButton("打开输出目录")
        self.btn_open_output.setEnabled(False)
        self.btn_open_output.setVisible(False)
        self.btn_open_output.clicked.connect(self._open_output_dir)

        self.btn_pack_results = QPushButton("打包为保时间 ZIP")
        self.btn_pack_results.setEnabled(False)
        self.btn_pack_results.setVisible(False)
        self.btn_pack_results.clicked.connect(self._send_results_to_zip)
        post_row.addWidget(self.btn_open_output, 1)
        post_row.addWidget(self.btn_pack_results, 1)
        af_lay.addLayout(post_row)

        exec_row = QHBoxLayout()
        exec_row.setSpacing(6)
        self.btn_execute = QPushButton("开始修改")
        self.btn_execute.setObjectName("PrimaryBtn")
        self.btn_execute.setMinimumHeight(36)
        self.btn_execute.clicked.connect(self._start_process)

        self.btn_cancel_batch = QPushButton("取消")
        self.btn_cancel_batch.setObjectName("DangerBtn")
        self.btn_cancel_batch.setMinimumHeight(36)
        self.btn_cancel_batch.setVisible(False)
        self.btn_cancel_batch.clicked.connect(self._cancel_batch)

        exec_row.addWidget(self.btn_execute, 1)
        exec_row.addWidget(self.btn_cancel_batch)
        af_lay.addLayout(exec_row)

        rp_lay.addWidget(action_footer)
        root.addWidget(right_pane)
        return page

    def _open_about_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle(f"关于 {APP_NAME}")
        dlg.resize(460, 330)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel(f"{APP_NAME}  v{APP_VERSION}")
        title.setObjectName("BrandTitle")
        lay.addWidget(title)

        desc = QLabel(
            "Windows 全链路文件时间修改、保时间复制与保时间归档工具。\n"
            "支持 Win32 NTFS、Office (OOXML/OLE2)、PDF (DocInfo/XMP)、图片 EXIF/XMP、音视频原子与 NTFS 0x000a ZIP。"
        )
        desc.setWordWrap(True)
        lay.addWidget(desc)

        meta_lbl = QLabel(
            f"开源协议：{APP_LICENSE}<br>"
            f"项目主页：<a href=\"{APP_REPO_URL}\" style=\"color:#2563EB; text-decoration:none;\">{APP_REPO_URL}</a>"
        )
        meta_lbl.setTextFormat(Qt.TextFormat.RichText)
        meta_lbl.setOpenExternalLinks(True)
        meta_lbl.setWordWrap(True)
        lay.addWidget(meta_lbl)

        lic = QLabel(
            "第三方开源组件许可说明（详见 THIRD_PARTY_LICENSES.txt）：\n"
            "• PySide6 / Qt (LGPL-3.0)   • pikepdf / qpdf (MPL-2.0 / Apache-2.0)\n"
            "• Pillow (HPND)   • piexif (MIT)   • lxml (BSD-3)   • olefile (BSD-2)\n"
            "• python-dateutil (Apache-2.0 / BSD)   • mutagen (GPL-2.0-or-later)"
        )
        lic.setObjectName("MutedLabel")
        lic.setWordWrap(True)
        lay.addWidget(lic)

        log_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "TimeForge" / "logs"
        log_lbl = QLabel(f"日志目录：{log_dir}")
        log_lbl.setObjectName("MutedLabel")
        log_lbl.setWordWrap(True)
        lay.addWidget(log_lbl)
        lay.addStretch(1)

        btn_row = QHBoxLayout()
        btn_logs = QPushButton("打开日志目录")

        def _open_logs() -> None:
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                os.startfile(str(log_dir))  # type: ignore[attr-defined]
            except OSError as exc:
                QMessageBox.warning(dlg, "提示", f"无法打开日志目录：{exc}")

        btn_logs.clicked.connect(_open_logs)
        btn_close = QPushButton("关闭")
        btn_close.setObjectName("PrimaryBtn")
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_logs)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec()

    def _on_nav_clicked(self, idx: int) -> None:
        if idx == 1:
            _ = self.page_copy
        elif idx == 2:
            _ = self.page_archive
        elif idx == 3:
            self.page_backup.refresh_batches()
        self.stack.setCurrentIndex(idx)
        self._sync_reset_menu_state()

    def _is_batch_busy(self) -> bool:
        return bool(
            self._scan_busy
            or self._process_busy
            or (self._scan_worker and self._scan_worker.isRunning())
            or (self._process_worker and self._process_worker.isRunning())
        )

    def _has_active_write_workers(self) -> bool:
        process_busy = bool(
            self._process_busy or (self._process_worker and self._process_worker.isRunning())
        )
        copy_busy = self._page_copy.is_busy() if self._page_copy is not None else False
        archive_busy = self._page_archive.is_busy() if self._page_archive is not None else False
        backup_busy = self._page_backup.is_busy() if self._page_backup is not None else False
        return process_busy or copy_busy or archive_busy or backup_busy

    def _is_any_worker_running(self) -> bool:
        return self._is_batch_busy() or self._has_active_write_workers()

    def _sync_reset_menu_state(self) -> None:
        page_names = {0: "批量修改", 1: "保时间复制", 2: "压缩 / 解压"}
        idx = self.stack.currentIndex()
        if idx in page_names:
            self.act_reset_current.setText(f"重置当前页设置（{page_names[idx]}）")
            if idx == 0:
                busy = self._is_batch_busy()
            elif idx == 1:
                busy = self._page_copy.is_busy() if self._page_copy is not None else False
            else:
                busy = self._page_archive.is_busy() if self._page_archive is not None else False
            self.act_reset_current.setEnabled(not busy)
        else:
            self.act_reset_current.setText("重置当前页设置（本页无配置项）")
            self.act_reset_current.setEnabled(False)
        self.act_reset_all.setEnabled(not self._is_any_worker_running())

    def _reset_batch_settings(self, status_text: str = "已恢复「批量修改」默认设置。") -> None:
        self._preview_timer.stop()
        self._watch_timer.stop()
        suggested_out: Optional[Path] = None
        if self.drop_table.plan_items:
            anchor = (
                self._last_scan_roots[0]
                if self._last_scan_roots
                else self.drop_table.plan_items[0].inspection.path
            )
            suggested_out = anchor.parent / "输出_已修改时间"
        self.rule_panel.reset_all(suggested_out_dir=suggested_out)
        self.lbl_batch_status.setText(status_text)

    def reset_current_page(self) -> None:
        """Reset settings on the currently active page while keeping imported file lists."""
        idx = self.stack.currentIndex()
        if idx == 0 and not self._is_batch_busy():
            self._reset_batch_settings()
        elif idx == 1 and not (self._page_copy and self._page_copy.is_busy()):
            if self._page_copy is not None:
                self._page_copy.reset_settings()
        elif idx == 2 and not (self._page_archive and self._page_archive.is_busy()):
            if self._page_archive is not None:
                self._page_archive.reset_settings()

    def reset_all_pages(self, confirm: bool = True) -> None:
        """Reset settings across all configurable pages while keeping file lists and backups."""
        if self._is_any_worker_running():
            QMessageBox.information(self, "提示", "请等待当前任务完成后再执行重置。")
            return
        if confirm:
            ans = QMessageBox.question(
                self,
                "全部恢复默认",
                "确定将「批量修改」「保时间复制」「压缩 / 解压」的所有规则与选项恢复为默认设置吗？\n\n已导入的文件列表与备份记录不会被清除。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        msg = "已将全部页面恢复为默认设置。"
        self._reset_batch_settings(status_text=msg)
        if self._page_copy is not None:
            self._page_copy.reset_settings(status_text=msg)
        if self._page_archive is not None:
            self._page_archive.reset_settings(status_text=msg)

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择待修改时间的文件", self._get_last_dir())
        if files:
            ps = [Path(f) for f in files]
            self._save_last_dir(ps[0])
            self.scan_paths(ps)

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要递归添加的文件夹", self._get_last_dir())
        if d:
            p = Path(d)
            self._save_last_dir(p)
            self.scan_paths([p])

    def _clear_table(self) -> None:
        self._preview_timer.stop()
        self._watch_timer.stop()
        self.drop_table.clear_all()
        self._last_output_paths.clear()
        self._last_output_root = None
        self._last_process_results.clear()
        self._last_scan_roots.clear()
        self._last_preview_rule = None
        self.edit_table_search.clear()
        btn_all = self.filter_group.button(0)
        if btn_all is not None:
            btn_all.setChecked(True)
        self.drop_table.set_filter("", "all")
        self.result_action_strip.setVisible(False)
        self.btn_pack_results.setEnabled(False)
        self.btn_pack_results.setVisible(False)
        self.btn_open_output.setEnabled(False)
        self.btn_open_output.setVisible(False)
        self.rule_panel.update_revision_notice(0, 0)
        self._update_summary()
        self.lbl_batch_status.setText("列表已清空。")

    def _on_table_filter_changed(self) -> None:
        fid = self.filter_group.checkedId()
        mode = self._filter_modes[fid] if 0 <= fid < len(self._filter_modes) else "all"
        self.drop_table.set_filter(keyword=self.edit_table_search.text(), mode=mode)

    def _activate_failed_filter(self) -> None:
        btn = self.filter_group.button(2)
        if btn is not None:
            btn.setChecked(True)
        self._on_table_filter_changed()

    def _retry_failed_items(self) -> None:
        if self._is_batch_busy():
            return
        failed_keys = {
            os.path.normcase(str(r.src_path))
            for r in self._last_process_results
            if not r.success
        }
        if not failed_keys:
            QMessageBox.information(self, "提示", "当前没有需要重试的失败项。")
            return
        matched = 0
        for item in self.drop_table.plan_items:
            key = os.path.normcase(str(item.inspection.path))
            item.selected = key in failed_keys
            if item.selected:
                matched += 1
        if matched == 0:
            QMessageBox.information(self, "提示", "失败项已从列表中移除，无法重试。")
            return
        self.drop_table.refresh_rows()
        self._update_summary()
        self._start_process()

    def _export_results_csv(self) -> None:
        if not self._last_process_results:
            QMessageBox.information(self, "提示", "暂无可导出的处理报告。")
            return
        default_dir = self._get_last_dir() or str(Path.home())
        suggested = str(Path(default_dir) / "TimeForge_处理报告.csv")
        out_file, _ = QFileDialog.getSaveFileName(
            self, "导出处理报告 (CSV)", suggested, "CSV 文件 (*.csv);;所有文件 (*.*)"
        )
        if not out_file:
            return
        try:
            with open(out_file, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    [
                        "源路径",
                        "输出路径",
                        "状态",
                        "目标创建时间",
                        "目标修改时间",
                        "已更新层",
                        "告警数",
                        "错误信息",
                    ]
                )
                plan_map = {
                    os.path.normcase(str(it.inspection.path)): it
                    for it in self.drop_table.plan_items
                }
                for r in self._last_process_results:
                    ts = (
                        r.post_inspection.fs_times
                        if r.post_inspection is not None
                        else (
                            plan_map[os.path.normcase(str(r.src_path))].effective_target
                            if os.path.normcase(str(r.src_path)) in plan_map
                            else None
                        )
                    )
                    t_c = ts.created.strftime("%Y-%m-%d %H:%M:%S") if ts else ""
                    t_m = ts.modified.strftime("%Y-%m-%d %H:%M:%S") if ts else ""
                    warn_cnt = r.post_inspection.warning_count if r.post_inspection else 0
                    writer.writerow(
                        [
                            str(r.src_path),
                            str(r.dst_path),
                            "成功" if r.success else "失败",
                            t_c,
                            t_m,
                            "; ".join(r.updated_layers),
                            warn_cnt,
                            r.message or "",
                        ]
                    )
            self.lbl_batch_status.setText(f"已导出处理报告：{out_file}")
        except OSError as exc:
            QMessageBox.critical(self, "导出失败", f"无法写入报告文件：{exc}")

    def _rescan_all(self) -> None:
        paths = [it.inspection.path for it in self.drop_table.plan_items]
        if paths:
            self.scan_paths(paths)

    def scan_paths(self, raw_paths: list[Path]) -> None:
        if self._is_batch_busy():
            return
        from src.ui.workers import ScanWorker

        self._last_scan_roots = [Path(os.path.abspath(os.fspath(p))) for p in raw_paths]
        rule = self.rule_panel.build_rule()
        self._scan_busy = True
        self._set_batch_busy(True, "正在扫描并解析文件各层时间戳...")
        worker = ScanWorker(raw_paths, old_year_watch=rule.old_year_watch)
        self._scan_worker = worker
        worker.progress.connect(self._on_worker_progress)
        worker.completed.connect(self._on_scan_finished)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(lambda w=worker: self._cleanup_scan_worker(w))
        worker.start()

    def _cleanup_scan_worker(self, worker: ScanWorker) -> None:
        if self._scan_worker is worker:
            self._scan_worker = None
        worker.deleteLater()

    def scan_paths_sync(self, raw_paths: list[Path]) -> None:
        """Synchronous helper used in automated tests and smoke checks."""
        from src.core.processor import expand_input_paths, inspect_file

        self._last_scan_roots = [Path(os.path.abspath(os.fspath(p))) for p in raw_paths]
        rule = self.rule_panel.build_rule()
        files = expand_input_paths(raw_paths)
        inspections = [inspect_file(fp, old_year_watch=rule.old_year_watch) for fp in files]
        self._on_scan_finished(inspections)

    def _on_scan_finished(self, inspections: list[FileInspection]) -> None:
        if self._is_closing:
            return
        was_cancelled = bool(self._scan_worker and self._scan_worker.was_cancelled)
        self._scan_busy = False
        self._set_batch_busy(False)
        if not inspections:
            self.lbl_batch_status.setText(
                "已取消扫描。" if was_cancelled else "未在所选路径下发现文件。"
            )
            return
        anchor = self._last_scan_roots[0] if self._last_scan_roots else inspections[0].path
        self.rule_panel.suggest_default_output_dir(anchor)
        watch = self.rule_panel.edit_watch_year.text().strip()
        self.drop_table.add_or_update_inspections(inspections, watch_year=watch)
        self.recompute_preview()
        if was_cancelled:
            self.lbl_batch_status.setText(f"扫描已取消，已载入已检测的 {len(inspections)} 个文件。")
        else:
            self.lbl_batch_status.setText(f"扫描完成，已载入 {len(inspections)} 个文件。")

    def _schedule_watch_year_change(self, watch: str) -> None:
        if self._is_batch_busy():
            return
        self._pending_watch_year = watch
        if is_test_or_offscreen_env():
            self._flush_watch_year_change()
        else:
            self._watch_timer.start()

    def _flush_watch_year_change(self) -> None:
        watch = (
            self._pending_watch_year
            if self._pending_watch_year is not None
            else self.rule_panel.edit_watch_year.text().strip()
        )
        self._pending_watch_year = None
        self._on_watch_year_changed(watch)

    def _on_watch_year_changed(self, watch: str) -> None:
        from src.core.processor import reapply_watch_year

        for item in self.drop_table.plan_items:
            reapply_watch_year(item.inspection, watch)
        for res in self.drop_table.row_results.values():
            if res.post_inspection is not None:
                reapply_watch_year(res.post_inspection, watch)
        self.drop_table.refresh_rows(watch_year=watch)
        self._update_summary()

    def _schedule_recompute_preview(self) -> None:
        if self._is_batch_busy():
            return
        if is_test_or_offscreen_env():
            self.recompute_preview()
        else:
            self._preview_timer.start()

    def recompute_preview(self) -> None:
        from src.core.processor import reapply_watch_year
        from src.core.rule_engine import compute_batch_targets

        rule = self.rule_panel.build_rule()
        items = self.drop_table.plan_items
        for item in items:
            reapply_watch_year(item.inspection, rule.old_year_watch)
        computed = compute_batch_targets([it.inspection for it in items], rule)
        total_revs = 0
        files_with_revs = 0
        for item, tgt in zip(items, computed):
            item.computed_target = tgt
            if item.inspection.revision_dates_count > 0:
                total_revs += item.inspection.revision_dates_count
                files_with_revs += 1
        self._last_preview_rule = replace(rule, old_year_watch="")
        self.rule_panel.update_revision_notice(total_revs, files_with_revs)
        self.drop_table.refresh_rows(watch_year=rule.old_year_watch)
        self._update_summary()

    def _on_table_selection_or_rows_changed(self) -> None:
        items = self.drop_table.plan_items
        total_revs = sum(
            it.inspection.revision_dates_count for it in items if it.inspection.revision_dates_count > 0
        )
        files_with_revs = sum(1 for it in items if it.inspection.revision_dates_count > 0)
        self.rule_panel.update_revision_notice(total_revs, files_with_revs)
        self._update_summary()

    def _update_summary(self) -> None:
        items = self.drop_table.plan_items
        total = len(items)
        sel = sum(1 for it in items if it.selected)
        warn = sum(1 for it in items if it.inspection.has_warnings)
        if total == 0:
            self.lbl_summary.setText("0 个文件")
        elif warn > 0:
            self.lbl_summary.setText(f"共 {total} · 已选 {sel} · 含旧年 {warn}")
        else:
            self.lbl_summary.setText(f"共 {total} · 已选 {sel}")
        has_items = total > 0
        busy = self._scan_busy or self._process_busy
        self.btn_rescan.setEnabled((not busy) and has_items)
        self.btn_clear.setEnabled((not busy) and has_items)

    def _open_inspect_dialog(self, row: int) -> None:
        if 0 <= row < len(self.drop_table.plan_items):
            from src.core.processor import reapply_watch_year
            from src.ui.widgets.inspect_dialog import InspectDialog

            item = self.drop_table.plan_items[row]
            res = self.drop_table.row_results.get(
                os.path.normcase(str(item.inspection.path))
            )
            insp = (
                res.post_inspection
                if (res is not None and res.success and res.post_inspection is not None)
                else item.inspection
            )
            watch = self.rule_panel.edit_watch_year.text().strip()
            reapply_watch_year(insp, watch)
            dlg = InspectDialog(insp, watch_year=watch, parent=self)
            dlg.exec()

    def _open_override_dialog(self, row: int) -> None:
        if 0 <= row < len(self.drop_table.plan_items):
            from src.ui.widgets.override_dialog import OverrideDialog

            item = self.drop_table.plan_items[row]
            eff = item.effective_target or item.inspection.fs_times
            dlg = OverrideDialog(
                item.inspection.path.name,
                eff,
                has_override=item.manual_override is not None,
                parent=self,
            )
            if dlg.exec():
                if dlg.reset_requested:
                    item.manual_override = None
                else:
                    item.manual_override = dlg.result_override
                self.drop_table.refresh_rows(
                    watch_year=self.rule_panel.edit_watch_year.text().strip()
                )

    def _clear_row_override(self, row: int) -> None:
        if 0 <= row < len(self.drop_table.plan_items):
            self.drop_table.plan_items[row].manual_override = None
            self.drop_table.refresh_rows(
                watch_year=self.rule_panel.edit_watch_year.text().strip()
            )

    def _start_process(self) -> None:
        if self._is_batch_busy():
            return
        if self._preview_timer.isActive():
            self._preview_timer.stop()
            self.recompute_preview()
        if self._watch_timer.isActive():
            self._watch_timer.stop()
            self._flush_watch_year_change()

        active = [it for it in self.drop_table.plan_items if it.selected]
        if not active:
            QMessageBox.information(self, "提示", "请先添加并勾选需要修改时间的文件。")
            return

        rule = self.rule_panel.build_rule()
        options = self.rule_panel.build_options()

        if options.output_mode == "output_dir":
            if options.output_dir is None or not str(options.output_dir).strip():
                QMessageBox.warning(self, "输出目录无效", "请先指定有效的输出目录路径，或切换到「原地修改」模式。")
                return
            if options.output_dir.exists() and not options.output_dir.is_dir():
                QMessageBox.warning(
                    self, "输出目录无效", f"指定的输出路径不是有效文件夹：\n{options.output_dir}"
                )
                return
            drive_root = Path(options.output_dir.anchor) if options.output_dir.anchor else None
            if drive_root is not None and not drive_root.exists():
                QMessageBox.warning(
                    self, "输出目录无效", f"输出路径所在磁盘或根目录不存在：\n{options.output_dir}"
                )
                return

        if options.output_mode == "in_place" and not options.create_backup:
            ans = QMessageBox.warning(
                self,
                "确认原地修改",
                "已关闭“修改前自动备份”，将直接覆盖原文件。\n确定继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        rule_key = replace(rule, old_year_watch="")
        if any(it.computed_target is None for it in active) or self._last_preview_rule != rule_key:
            self.recompute_preview()

        from src.ui.workers import ProcessWorker

        self.drop_table.row_results.clear()
        plan_snapshot = [replace(it) for it in self.drop_table.plan_items]
        self._active_process_options = options
        self._process_busy = True
        self._set_batch_busy(True, "正在执行全链路时间修改...")
        worker = ProcessWorker(plan_snapshot, rule, options, backup_mgr=self.backup_mgr)
        self._process_worker = worker
        worker.progress.connect(self._on_worker_progress)
        worker.completed.connect(self._on_process_finished)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(lambda w=worker: self._cleanup_process_worker(w))
        worker.start()

    def _cleanup_process_worker(self, worker: ProcessWorker) -> None:
        if self._process_worker is worker:
            self._process_worker = None
        worker.deleteLater()

    def _cancel_batch(self) -> None:
        self.btn_cancel_batch.setEnabled(False)
        self.lbl_batch_status.setText("正在取消任务，请稍候...")
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.requestInterruption()
        if self._process_worker is not None and self._process_worker.isRunning():
            self._process_worker.requestInterruption()

    def _on_process_finished(self, results: list[ProcessResult]) -> None:
        if self._is_closing:
            return
        was_cancelled = bool(self._process_worker and self._process_worker.was_cancelled)
        self._process_busy = False
        self._set_batch_busy(False)
        for res in results:
            self.drop_table.row_results[os.path.normcase(str(res.src_path))] = res

        watch = self.rule_panel.edit_watch_year.text().strip()
        self.drop_table.refresh_rows(watch_year=watch)

        ok_results = [r for r in results if r.success]
        fail_count = len(results) - len(ok_results)
        warn_count = sum(
            1 for r in ok_results if r.post_inspection and r.post_inspection.has_warnings
        )

        self._last_process_results = list(results)
        self._last_output_paths = [r.dst_path for r in ok_results if r.dst_path.exists()]
        opts = self._active_process_options or self.rule_panel.build_options()
        self._last_output_root = opts.output_dir if opts.output_mode == "output_dir" else None
        has_pack = bool(self._last_output_paths)
        self.btn_pack_results.setEnabled(has_pack)
        self.btn_pack_results.setVisible(has_pack)
        self.btn_open_output.setEnabled(has_pack)
        self.btn_open_output.setVisible(has_pack)

        self.result_action_strip.setVisible(bool(results))
        self.btn_filter_failed.setVisible(fail_count > 0)
        self.btn_retry_failed.setVisible(fail_count > 0)
        if fail_count > 0:
            self.lbl_result_hint.setText(f"本次有 {fail_count} 项处理失败，可筛选排查或一键重试。")
        else:
            self.lbl_result_hint.setText(f"本次处理 {len(ok_results)} 项全部成功，可导出 CSV 报告存档。")

        if self._page_backup is not None and opts.output_mode == "in_place" and opts.create_backup:
            self._page_backup.refresh_batches()

        if was_cancelled:
            msg = f"任务已取消：已成功处理 {len(ok_results)} 项，失败 {fail_count} 项"
            self.lbl_batch_status.setText(msg)
            QMessageBox.information(self, "任务已取消", msg)
            return

        msg = f"处理完成：成功 {len(ok_results)} 项，失败 {fail_count} 项"
        if warn_count > 0:
            msg += f"，其中 {warn_count} 项仍有旧年份提示（可双击状态列查看详情）"
        self.lbl_batch_status.setText(msg)

        if fail_count == 0:
            QMessageBox.information(self, "修改完成", msg)
        else:
            QMessageBox.warning(self, "部分文件处理失败", msg)

    def _open_output_dir(self) -> None:
        target_dir: Optional[Path] = None
        if self._last_output_root and self._last_output_root.is_dir():
            target_dir = self._last_output_root
        elif self._last_output_paths:
            p = self._last_output_paths[0]
            target_dir = p if p.is_dir() else p.parent
        if target_dir and target_dir.is_dir():
            try:
                os.startfile(str(target_dir))  # type: ignore[attr-defined]
            except OSError:
                pass

    def _send_results_to_zip(self) -> None:
        if not self._last_output_paths:
            return
        if self._last_output_root and self._last_output_root.is_dir():
            pack_inputs = [self._last_output_root]
            suggested = (
                self._last_output_root.parent / f"{self._last_output_root.name}_保时间压缩包.zip"
            )
        else:
            pack_inputs = self._last_output_paths
            suggested = pack_inputs[0].parent / "已修改时间_保时间压缩包.zip"

        self.page_archive.load_files_for_zip(pack_inputs, suggested_out=suggested)
        self.nav_group.button(2).setChecked(True)
        self.stack.setCurrentIndex(2)

    def _send_copy_results_to_zip(self, paths: list[Path], suggested: Path) -> None:
        self.page_archive.load_files_for_zip(paths, suggested_out=suggested)
        self.nav_group.button(2).setChecked(True)
        self.stack.setCurrentIndex(2)

    def _set_batch_busy(self, busy: bool, status_text: str = "") -> None:
        has_items = len(self.drop_table.plan_items) > 0
        self.btn_add_files.setEnabled(not busy)
        self.btn_add_dir.setEnabled(not busy)
        self.btn_rescan.setEnabled((not busy) and has_items)
        self.btn_clear.setEnabled((not busy) and has_items)
        self.drop_table.setEnabled(not busy)
        self.rule_panel.setEnabled(not busy)
        self.edit_table_search.setEnabled(not busy)
        self.btn_retry_failed.setEnabled(not busy)
        self.btn_export_csv.setEnabled(not busy)
        self.btn_reroll.setEnabled(not busy)
        self.rule_panel.btn_reset_rules.setEnabled(not busy)
        self.btn_execute.setEnabled(not busy)
        self.btn_cancel_batch.setVisible(busy)
        self.btn_cancel_batch.setEnabled(busy)
        self.batch_progress.setVisible(busy)
        if busy:
            self.btn_pack_results.setEnabled(False)
            self.btn_open_output.setEnabled(False)
            self.batch_progress.setValue(0)
            if status_text:
                self.lbl_batch_status.setText(status_text)

    def _on_worker_progress(self, cur: int, tot: int, msg: str) -> None:
        if self._is_closing:
            return
        self.batch_progress.setMaximum(max(tot, 1))
        self.batch_progress.setValue(cur)
        self.lbl_batch_status.setText(msg)

    def _on_worker_error(self, msg: str) -> None:
        if self._is_closing:
            return
        self._scan_busy = False
        self._process_busy = False
        self._set_batch_busy(False)
        self.lbl_batch_status.setText(f"发生错误：{msg}")
        QMessageBox.critical(self, "错误", msg)

    def shutdown_all_workers(self) -> None:
        from src.ui.workers import stop_worker

        self._is_closing = True
        self._scan_busy = False
        self._process_busy = False
        self._preview_timer.stop()
        self._watch_timer.stop()
        stop_worker(self._scan_worker)
        self._scan_worker = None
        stop_worker(self._process_worker)
        self._process_worker = None
        if self._page_copy is not None:
            self._page_copy.shutdown_workers()
        if self._page_archive is not None:
            self._page_archive.shutdown_workers()
        if self._page_backup is not None:
            self._page_backup.shutdown_workers()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._has_active_write_workers():
            ans = QMessageBox.warning(
                self,
                "任务正在执行",
                "当前仍有文件修改、复制、归档或还原任务正在执行。\n强制关闭将中止未完成的任务，确定要退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._save_settings()
        self.shutdown_all_workers()
        event.accept()
        super().closeEvent(event)
