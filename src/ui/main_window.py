"""Main application window for TimeForge."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.backup_manager import BackupManager
from src.core.models import FileInspection, FilePlanItem, ProcessResult, TimeRule
from src.core.processor import expand_input_paths, inspect_file, reapply_watch_year
from src.core.rule_engine import compute_batch_targets
from src.ui.widgets.archive_tab import ArchiveTab
from src.ui.widgets.backup_tab import BackupTab
from src.ui.widgets.copy_tab import CopyTab
from src.ui.widgets.drop_table import DropTableWidget
from src.ui.widgets.inspect_dialog import InspectDialog
from src.ui.widgets.override_dialog import OverrideDialog
from src.ui.widgets.rule_panel import RulePanel
from src.ui.workers import ProcessWorker, ScanWorker


class MainWindow(QMainWindow):
    """Primary desktop window hosting batch modifier, copy, archive, and backup tabs."""

    def __init__(self, backup_mgr: Optional[BackupManager] = None) -> None:
        super().__init__()
        self.setWindowTitle("TimeForge - 文件时间修改工具")
        self.resize(1120, 700)
        self.setMinimumSize(920, 600)

        self.backup_mgr = backup_mgr or BackupManager()
        self._scan_worker: Optional[ScanWorker] = None
        self._process_worker: Optional[ProcessWorker] = None
        self._last_output_paths: list[Path] = []
        self._last_output_root: Optional[Path] = None
        self._last_scan_roots: list[Path] = []
        self._last_preview_rule: Optional[TimeRule] = None

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ---- Top Navigation Bar ----
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(46)
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(16, 0, 16, 0)
        top_lay.setSpacing(6)

        lbl_title = QLabel("TimeForge")
        lbl_title.setObjectName("BrandTitle")
        lbl_title.setToolTip(
            "支持 Win32 NTFS、Office (OOXML/OLE2)、PDF、图片 EXIF/XMP、音视频原子与保时间 ZIP"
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
        main_layout.addWidget(top_bar)

        # ---- Main Stacked Workspace ----
        self.stack = QStackedWidget()
        self.page_batch = self._build_batch_page()
        self.page_copy = CopyTab()
        self.page_copy.packRequested.connect(self._send_copy_results_to_zip)
        self.page_archive = ArchiveTab()
        self.page_backup = BackupTab(self.backup_mgr)

        self.stack.addWidget(self.page_batch)
        self.stack.addWidget(self.page_copy)
        self.stack.addWidget(self.page_archive)
        self.stack.addWidget(self.page_backup)
        main_layout.addWidget(self.stack, 1)

        self.nav_group.idClicked.connect(self._on_nav_clicked)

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
        sub_hdr.setFixedHeight(44)
        sh_lay = QHBoxLayout(sub_hdr)
        sh_lay.setContentsMargins(14, 0, 14, 0)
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

        self.drop_table = DropTableWidget()
        self.drop_table.pathsDropped.connect(self.scan_paths)
        self.drop_table.inspectRequested.connect(self._open_inspect_dialog)
        self.drop_table.overrideRequested.connect(self._open_override_dialog)
        self.drop_table.clearOverrideRequested.connect(self._clear_row_override)
        self.drop_table.selectionChangedCustom.connect(self._update_summary)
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
        right_pane.setFixedWidth(348)
        rp_lay = QVBoxLayout(right_pane)
        rp_lay.setContentsMargins(0, 0, 0, 0)
        rp_lay.setSpacing(0)

        self.rule_panel = RulePanel()
        self.rule_panel.ruleChanged.connect(self.recompute_preview)
        self.rule_panel.rerollRequested.connect(self.recompute_preview)
        self.rule_panel.watchYearChanged.connect(self._on_watch_year_changed)
        self.btn_reroll = self.rule_panel.btn_reroll
        rp_lay.addWidget(self.rule_panel, 1)

        action_footer = QFrame()
        action_footer.setObjectName("ActionFooter")
        af_lay = QVBoxLayout(action_footer)
        af_lay.setContentsMargins(14, 10, 14, 12)
        af_lay.setSpacing(8)

        self.btn_pack_results = QPushButton("将结果打包为保时间 ZIP")
        self.btn_pack_results.setEnabled(False)
        self.btn_pack_results.setVisible(False)
        self.btn_pack_results.clicked.connect(self._send_results_to_zip)
        af_lay.addWidget(self.btn_pack_results)

        self.btn_execute = QPushButton("开始修改")
        self.btn_execute.setObjectName("PrimaryBtn")
        self.btn_execute.setMinimumHeight(36)
        self.btn_execute.clicked.connect(self._start_process)
        af_lay.addWidget(self.btn_execute)

        rp_lay.addWidget(action_footer)
        root.addWidget(right_pane)
        return page

    def _on_nav_clicked(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        if idx == 3:
            self.page_backup.refresh_batches()

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择待修改时间的文件")
        if files:
            self.scan_paths([Path(f) for f in files])

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要递归添加的文件夹")
        if d:
            self.scan_paths([Path(d)])

    def _clear_table(self) -> None:
        self.drop_table.clear_all()
        self._last_output_paths.clear()
        self._last_output_root = None
        self._last_scan_roots.clear()
        self._last_preview_rule = None
        self.btn_pack_results.setEnabled(False)
        self.btn_pack_results.setVisible(False)
        self.rule_panel.update_revision_notice(0, 0)
        self._update_summary()
        self.lbl_batch_status.setText("列表已清空。")

    def _rescan_all(self) -> None:
        paths = [it.inspection.path for it in self.drop_table.plan_items]
        if paths:
            self.scan_paths(paths)

    def scan_paths(self, raw_paths: list[Path]) -> None:
        if self._scan_worker and self._scan_worker.isRunning():
            return
        self._last_scan_roots = [Path(os.path.abspath(os.fspath(p))) for p in raw_paths]
        rule = self.rule_panel.build_rule()
        self._set_batch_busy(True, "正在扫描并解析文件各层时间戳...")
        self._scan_worker = ScanWorker(raw_paths, old_year_watch=rule.old_year_watch)
        self._scan_worker.progress.connect(self._on_worker_progress)
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_worker.error.connect(self._on_worker_error)
        self._scan_worker.start()

    def scan_paths_sync(self, raw_paths: list[Path]) -> None:
        """Synchronous helper used in automated tests and smoke checks."""
        self._last_scan_roots = [Path(os.path.abspath(os.fspath(p))) for p in raw_paths]
        rule = self.rule_panel.build_rule()
        files = expand_input_paths(raw_paths)
        inspections = [inspect_file(fp, old_year_watch=rule.old_year_watch) for fp in files]
        self._on_scan_finished(inspections)

    def _on_scan_finished(self, inspections: list[FileInspection]) -> None:
        self._set_batch_busy(False)
        if not inspections:
            self.lbl_batch_status.setText("未在所选路径下发现文件。")
            return
        anchor = self._last_scan_roots[0] if self._last_scan_roots else inspections[0].path
        self.rule_panel.suggest_default_output_dir(anchor)
        watch = self.rule_panel.edit_watch_year.text().strip()
        self.drop_table.add_or_update_inspections(inspections, watch_year=watch)
        self.recompute_preview()
        self.lbl_batch_status.setText(f"扫描完成，已载入 {len(inspections)} 个文件。")

    def _on_watch_year_changed(self, watch: str) -> None:
        for item in self.drop_table.plan_items:
            reapply_watch_year(item.inspection, watch)
        for res in self.drop_table.row_results.values():
            if res.post_inspection is not None:
                reapply_watch_year(res.post_inspection, watch)
        self.drop_table.refresh_rows(watch_year=watch)
        self._update_summary()

    def recompute_preview(self) -> None:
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
        self.btn_rescan.setEnabled(has_items)
        self.btn_clear.setEnabled(has_items)

    def _open_inspect_dialog(self, row: int) -> None:
        if 0 <= row < len(self.drop_table.plan_items):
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
        active = [it for it in self.drop_table.plan_items if it.selected]
        if not active:
            QMessageBox.information(self, "提示", "请先添加并勾选需要修改时间的文件。")
            return

        rule = self.rule_panel.build_rule()
        options = self.rule_panel.build_options()

        if options.output_mode == "in_place" and not options.create_backup:
            ans = QMessageBox.warning(
                self,
                "确认原地修改",
                "已关闭“修改前自动备份”，将直接覆盖原文件。\n确定继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        rule_key = replace(rule, old_year_watch="")
        if any(it.computed_target is None for it in active) or self._last_preview_rule != rule_key:
            self.recompute_preview()
        self.drop_table.row_results.clear()
        self._set_batch_busy(True, "正在执行全链路时间修改...")
        self._process_worker = ProcessWorker(
            self.drop_table.plan_items, rule, options, backup_mgr=self.backup_mgr
        )
        self._process_worker.progress.connect(self._on_worker_progress)
        self._process_worker.finished.connect(self._on_process_finished)
        self._process_worker.error.connect(self._on_worker_error)
        self._process_worker.start()

    def _on_process_finished(self, results: list[ProcessResult]) -> None:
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

        self._last_output_paths = [r.dst_path for r in ok_results if r.dst_path.exists()]
        opts = self.rule_panel.build_options()
        self._last_output_root = opts.output_dir if opts.output_mode == "output_dir" else None
        has_pack = bool(self._last_output_paths)
        self.btn_pack_results.setEnabled(has_pack)
        self.btn_pack_results.setVisible(has_pack)

        self.page_backup.refresh_batches()

        msg = f"处理完成：成功 {len(ok_results)} 项，失败 {fail_count} 项"
        if warn_count > 0:
            msg += f"，其中 {warn_count} 项仍有旧年份提示（可双击状态列查看详情）"
        self.lbl_batch_status.setText(msg)

        if fail_count == 0:
            QMessageBox.information(self, "修改完成", msg)
        else:
            QMessageBox.warning(self, "部分文件处理失败", msg)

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
        self.btn_reroll.setEnabled(not busy)
        self.btn_execute.setEnabled(not busy)
        self.batch_progress.setVisible(busy)
        if busy:
            self.batch_progress.setValue(0)
            if status_text:
                self.lbl_batch_status.setText(status_text)

    def _on_worker_progress(self, cur: int, tot: int, msg: str) -> None:
        self.batch_progress.setMaximum(max(tot, 1))
        self.batch_progress.setValue(cur)
        self.lbl_batch_status.setText(msg)

    def _on_worker_error(self, msg: str) -> None:
        self._set_batch_busy(False)
        self.lbl_batch_status.setText(f"发生错误：{msg}")
        QMessageBox.critical(self, "错误", msg)
