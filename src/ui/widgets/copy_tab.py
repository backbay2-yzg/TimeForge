"""Timestamp-preserving copy tab with compact two-pane layout and live preview."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.copy_engine import build_copy_plan
from src.core.models import (
    AccessedPolicy,
    CopyOptions,
    CopyPlanEntry,
    SpreadConfig,
    SpreadMode,
    TrackMode,
)
from src.core.win_fs import get_file_times
from src.ui.widgets.common import (
    CollapsibleSection,
    EmptyStateOverlay,
    h_divider,
    is_test_or_offscreen_env,
)
from src.ui.widgets.dual_rule_editor import DualTrackRuleEditor
from src.ui.workers import CopyPlanWorker, stop_worker

_h_divider = h_divider


class PathDropList(QListWidget):
    """Drag-and-drop list widget accepting files and directories."""

    pathsAdded = Signal(list)
    pathsChanged = Signal()

    def __init__(
        self,
        placeholder: str = "将文件或文件夹拖放到此处",
        empty_title: str = "",
        empty_subtitle: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setAlternatingRowColors(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setToolTip(placeholder)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self._paths: list[Path] = []
        self._seen: set[str] = set()
        self._empty_overlay: Optional[EmptyStateOverlay] = None
        if empty_title:
            self._empty_overlay = EmptyStateOverlay(self.viewport(), empty_title, empty_subtitle)
            self._empty_overlay.set_empty(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [
                Path(u.toLocalFile())
                for u in event.mimeData().urls()
                if u.isLocalFile() and u.toLocalFile()
            ]
            if paths:
                self.add_paths(paths)
                self.pathsAdded.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def add_paths(self, paths: list[Path]) -> None:
        for p in paths:
            abs_p = Path(os.path.abspath(os.fspath(p)))
            if not abs_p.exists():
                continue
            key = os.path.normcase(str(abs_p))
            if key in self._seen:
                continue
            self._seen.add(key)
            self._paths.append(abs_p)
            kind = "[目录]" if abs_p.is_dir() else "[文件]"
            try:
                ts = get_file_times(abs_p).format_compact()
            except OSError:
                ts = "-"
            item = QListWidgetItem(f"{kind}  {abs_p}   [{ts}]")
            item.setToolTip(f"{abs_p}\n{ts}")
            self.addItem(item)
        if self._empty_overlay is not None:
            self._empty_overlay.set_empty(len(self._paths) == 0)

    def get_paths(self) -> list[Path]:
        return list(self._paths)

    def remove_selected(self) -> int:
        rows = sorted({idx.row() for idx in self.selectedIndexes()}, reverse=True)
        if not rows:
            return 0
        for row in rows:
            if 0 <= row < len(self._paths):
                removed = self._paths.pop(row)
                self._seen.discard(os.path.normcase(str(removed)))
                self.takeItem(row)
        if self._empty_overlay is not None:
            self._empty_overlay.set_empty(len(self._paths) == 0)
        self.pathsChanged.emit()
        return len(rows)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self.remove_selected() > 0:
                event.accept()
                return
        super().keyPressEvent(event)

    def _on_context_menu(self, pos) -> None:
        item = self.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.clearSelection()
            item.setSelected(True)
        sel_cnt = len({idx.row() for idx in self.selectedIndexes()})
        menu = QMenu(self)
        act_remove = menu.addAction(f"移除选中的 {sel_cnt} 项" if sel_cnt > 1 else "移除此项")
        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen == act_remove:
            self.remove_selected()

    def clear_paths(self) -> None:
        self._paths.clear()
        self._seen.clear()
        self.clear()
        if self._empty_overlay is not None:
            self._empty_overlay.set_empty(True)


class CopyPreviewTable(QTableWidget):
    """5-column copy plan and verification table supporting direct drag-and-drop."""

    pathsDropped = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(0, 5, parent)
        self.setHorizontalHeaderLabels(
            ["类型", "相对路径", "原时间", "目标 / 结果时间", "状态"]
        )
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.verticalHeader().setVisible(False)
        row_h = max(44, self.fontMetrics().lineSpacing() * 2 + 12)
        self.verticalHeader().setDefaultSectionSize(row_h)
        self.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)

        hdr = self.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.setColumnWidth(0, 56)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.setColumnWidth(2, 176)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.setColumnWidth(3, 176)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.setColumnWidth(4, 82)

        self.empty_overlay = EmptyStateOverlay(
            self.viewport(),
            "将要复制的文件或文件夹拖放到此处",
            "支持原样 1:1 保留、整体偏移微调、顺序递增及区间随机复制",
        )
        self.empty_overlay.set_empty(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [
                Path(u.toLocalFile())
                for u in event.mimeData().urls()
                if u.isLocalFile() and u.toLocalFile()
            ]
            if paths:
                self.pathsDropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def sync_empty_state(self) -> None:
        self.empty_overlay.set_empty(self.rowCount() == 0)


class CopyTab(QWidget):
    """Built-in Windows timestamp-preserving copy workspace."""

    packRequested = Signal(list, object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._is_closing = False
        self._is_busy = False
        self._worker: Optional[CopyPlanWorker] = None
        self._current_plan: list[CopyPlanEntry] = []
        self._last_dst_root: Optional[Path] = None

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(200)
        self._preview_timer.timeout.connect(self.rebuild_preview)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Left Pane: Source Strip + 5-Column Preview Table + Status ----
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
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setEnabled(False)
        self.btn_clear.clicked.connect(self._clear_all)
        self.lbl_plan_stats = QLabel("未选择文件")
        self.lbl_plan_stats.setObjectName("BadgeInfo")

        sh_lay.addWidget(self.btn_add_files)
        sh_lay.addWidget(self.btn_add_dir)
        sh_lay.addWidget(self.btn_clear)
        sh_lay.addStretch(1)
        sh_lay.addWidget(self.lbl_plan_stats, 0, Qt.AlignmentFlag.AlignVCenter)
        lp_lay.addWidget(sub_hdr)

        self.source_strip = QFrame()
        self.source_strip.setObjectName("SourceStrip")
        ss_lay = QVBoxLayout(self.source_strip)
        ss_lay.setContentsMargins(14, 6, 14, 6)
        ss_lay.setSpacing(4)
        lbl_src = QLabel("已选源路径")
        lbl_src.setObjectName("SubSectionTitle")
        self.src_list = PathDropList("将待复制的文件或文件夹拖入此处（选中后按 Delete 或右键可单项移除）")
        self.src_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.src_list.setMaximumHeight(84)
        self.src_list.pathsAdded.connect(self._on_paths_added)
        self.src_list.pathsChanged.connect(self.rebuild_preview)
        ss_lay.addWidget(lbl_src)
        ss_lay.addWidget(self.src_list)
        self.source_strip.setVisible(False)
        lp_lay.addWidget(self.source_strip)

        self.res_table = CopyPreviewTable()
        self.res_table.pathsDropped.connect(self._on_table_dropped)
        lp_lay.addWidget(self.res_table, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QVBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(4)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        self.lbl_copy_status = QLabel("就绪：拖入文件或文件夹即可生成复制时间预览。")
        self.lbl_copy_status.setObjectName("MutedLabel")
        sb_lay.addWidget(self.progress)
        sb_lay.addWidget(self.lbl_copy_status)
        lp_lay.addWidget(status_bar)

        root.addWidget(left_pane, 1)

        # ---- Right Pane: Dual-Track Rule + Target + Collapsible Advanced + Pinned Footer ----
        right_pane = QFrame()
        right_pane.setObjectName("RightPane")
        right_pane.setFixedWidth(368)
        rp_lay = QVBoxLayout(right_pane)
        rp_lay.setContentsMargins(0, 0, 0, 0)
        rp_lay.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        cfg_container = QWidget()
        cfg_container.setObjectName("TransparentBox")
        cfg_lay = QVBoxLayout(cfg_container)
        cfg_lay.setContentsMargins(14, 12, 14, 12)
        cfg_lay.setSpacing(12)

        # Section 1: Dual-Track Time Rule
        mode_hdr = QHBoxLayout()
        mode_hdr.setContentsMargins(0, 0, 0, 0)
        mode_hdr.setSpacing(4)
        lbl_mode = QLabel("时间规则")
        lbl_mode.setObjectName("SectionTitle")
        self.btn_reroll = QPushButton("重新随机")
        self.btn_reroll.setObjectName("GhostBtn")
        self.btn_reroll.setToolTip("重新生成一组随机抖动或区间随机时间")
        self.btn_reroll.clicked.connect(self.rebuild_preview)
        self.btn_reset_rules = QPushButton("重置")
        self.btn_reset_rules.setObjectName("GhostMutedBtn")
        self.btn_reset_rules.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_rules.setToolTip("将创建时间与修改时间规则恢复为默认原样复制")
        self.btn_reset_rules.clicked.connect(self.reset_rules)
        mode_hdr.addWidget(lbl_mode)
        mode_hdr.addStretch(1)
        mode_hdr.addWidget(self.btn_reroll)
        mode_hdr.addWidget(self.btn_reset_rules)
        cfg_lay.addLayout(mode_hdr)

        self.dual_editor = DualTrackRuleEditor(
            default_created_mode=TrackMode.KEEP_ORIGINAL,
            default_modified_mode=TrackMode.FOLLOW_CREATED,
            default_rand_sort_asc=True,
        )
        cfg_lay.addWidget(self.dual_editor)
        cfg_lay.addWidget(_h_divider())

        # Section 2: Target Directory
        lbl_dst = QLabel("复制目标")
        lbl_dst.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_dst)

        dst_row = QHBoxLayout()
        dst_row.setSpacing(6)
        self.edit_dst = QLineEdit()
        self.edit_dst.setPlaceholderText("请选择复制目标文件夹...")
        self.btn_browse_dst = QPushButton("浏览")
        self.btn_browse_dst.clicked.connect(self._pick_dst)
        dst_row.addWidget(self.edit_dst, 1)
        dst_row.addWidget(self.btn_browse_dst)
        cfg_lay.addLayout(dst_row)

        self.chk_preserve = QCheckBox("保留目录结构")
        self.chk_preserve.setChecked(True)
        cfg_lay.addWidget(self.chk_preserve)

        # Section 3: Collapsible Advanced Options
        self.advanced_section = CollapsibleSection("高级选项")
        adv_lay = self.advanced_section.content_layout()

        self.chk_sync_meta = QCheckBox("同步更新副本内部元数据")
        self.chk_sync_meta.setToolTip("非纯原样模式下，同步修改副本内的 Office/PDF/图片/音视频时间戳")
        self.chk_sync_meta.setChecked(True)

        self.chk_realistic_folder = QCheckBox("文件夹自然错开")
        self.chk_realistic_folder.setToolTip("目录创建时间比内部最早文件早 5~60s，修改时间晚 0~30s")
        self.chk_realistic_folder.setChecked(True)

        self.chk_dedup_sec = QCheckBox("自动去重防撞秒")
        self.chk_dedup_sec.setChecked(True)

        self.chk_auto_edit_gap = QCheckBox("跟随时创=改自动生成耗时")
        self.chk_auto_edit_gap.setChecked(False)

        gap_row = QHBoxLayout()
        gap_row.setContentsMargins(18, 0, 0, 0)
        gap_row.setSpacing(6)
        gap_row.addWidget(QLabel("耗时范围"))
        self.spin_gap_min = QSpinBox()
        self.spin_gap_min.setRange(1, 1440)
        self.spin_gap_min.setValue(1)
        self.spin_gap_min.setMinimumWidth(52)
        self.spin_gap_max = QSpinBox()
        self.spin_gap_max.setRange(1, 1440)
        self.spin_gap_max.setValue(30)
        self.spin_gap_max.setMinimumWidth(52)
        gap_row.addWidget(self.spin_gap_min, 1)
        gap_row.addWidget(QLabel("~"))
        gap_row.addWidget(self.spin_gap_max, 1)
        gap_row.addWidget(QLabel("分"))

        self.chk_smart_baseline = QCheckBox("智能对齐时间基准")
        self.chk_smart_baseline.setChecked(True)
        self.chk_smart_baseline.setToolTip(
            "当源文件存在创建时间晚于修改时间时，自动以修改时间为基准进行偏移/替换"
        )
        self.chk_enforce_order = QCheckBox("智能顺位约束 (创建 ≤ 修改 ≤ 访问)")
        self.chk_enforce_order.setChecked(True)

        acc_row = QHBoxLayout()
        acc_row.setSpacing(8)
        acc_row.addWidget(QLabel("访问时间"))
        self.combo_accessed_policy = QComboBox()
        self.combo_accessed_policy.addItem("跟随修改时间", AccessedPolicy.FOLLOW_MODIFIED.value)
        self.combo_accessed_policy.addItem("保持原样", AccessedPolicy.KEEP_ORIGINAL.value)
        acc_row.addWidget(self.combo_accessed_policy, 1)

        adv_lay.addWidget(self.chk_sync_meta)
        adv_lay.addWidget(self.chk_realistic_folder)
        adv_lay.addWidget(self.chk_dedup_sec)
        adv_lay.addWidget(self.chk_auto_edit_gap)
        adv_lay.addLayout(gap_row)
        adv_lay.addWidget(_h_divider())
        adv_lay.addWidget(self.chk_smart_baseline)
        adv_lay.addWidget(self.chk_enforce_order)
        adv_lay.addLayout(acc_row)

        cfg_lay.addWidget(self.advanced_section)
        cfg_lay.addStretch(1)

        scroll.setWidget(cfg_container)
        rp_lay.addWidget(scroll, 1)

        action_footer = QFrame()
        action_footer.setObjectName("ActionFooter")
        af_lay = QVBoxLayout(action_footer)
        af_lay.setContentsMargins(14, 10, 14, 12)
        af_lay.setSpacing(8)

        post_row = QHBoxLayout()
        post_row.setSpacing(6)
        self.btn_open_dst = QPushButton("打开输出目录")
        self.btn_open_dst.setEnabled(False)
        self.btn_open_dst.setVisible(False)
        self.btn_open_dst.clicked.connect(self._open_dst_dir)
        self.btn_pack = QPushButton("打包为保时间 ZIP")
        self.btn_pack.setEnabled(False)
        self.btn_pack.setVisible(False)
        self.btn_pack.clicked.connect(self._emit_pack)
        post_row.addWidget(self.btn_open_dst, 1)
        post_row.addWidget(self.btn_pack, 1)
        af_lay.addLayout(post_row)

        run_row = QHBoxLayout()
        run_row.setSpacing(6)
        self.btn_run = QPushButton("开始复制")
        self.btn_run.setObjectName("PrimaryBtn")
        self.btn_run.setMinimumHeight(36)
        self.btn_run.clicked.connect(self._start_copy)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("DangerBtn")
        self.btn_cancel.setMinimumHeight(36)
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_copy)
        run_row.addWidget(self.btn_run, 1)
        run_row.addWidget(self.btn_cancel)
        af_lay.addLayout(run_row)

        rp_lay.addWidget(action_footer)
        root.addWidget(right_pane)

        # Wire live preview updates (debounced in interactive GUI mode)
        self.dual_editor.ruleChanged.connect(self._schedule_preview)
        for sp in (self.spin_gap_min, self.spin_gap_max):
            sp.valueChanged.connect(lambda *_: self._schedule_preview())
        self.combo_accessed_policy.currentIndexChanged.connect(
            lambda *_: self._schedule_preview()
        )
        for chk in (
            self.chk_sync_meta,
            self.chk_realistic_folder,
            self.chk_dedup_sec,
            self.chk_auto_edit_gap,
            self.chk_smart_baseline,
            self.chk_enforce_order,
            self.chk_preserve,
        ):
            chk.toggled.connect(lambda *_: self._schedule_preview())
        self.edit_dst.textChanged.connect(lambda *_: self._schedule_preview())

        self._sync_common_controls()

    def _schedule_preview(self) -> None:
        if self.is_busy():
            return
        if is_test_or_offscreen_env():
            self.rebuild_preview()
        else:
            self._sync_common_controls()
            self._preview_timer.start()

    def _get_last_dir(self) -> str:
        if is_test_or_offscreen_env():
            return ""
        return str(QSettings("TimeForge", "TimeForge").value("paths/last_copy_dir", ""))

    def _save_last_dir(self, path: Path) -> None:
        if is_test_or_offscreen_env():
            return
        d = path if path.is_dir() else path.parent
        QSettings("TimeForge", "TimeForge").setValue("paths/last_copy_dir", str(d))

    def _on_table_dropped(self, paths: list[Path]) -> None:
        self.src_list.add_paths(paths)
        self._on_paths_added(paths)

    def _sync_common_controls(self) -> None:
        c_rule, m_rule = self.dual_editor.build_rules()
        is_exact = (
            c_rule.mode == TrackMode.KEEP_ORIGINAL
            and m_rule.mode in (TrackMode.KEEP_ORIGINAL, TrackMode.FOLLOW_CREATED)
        )
        follow_active = (
            m_rule.mode == TrackMode.FOLLOW_CREATED
            and c_rule.mode != TrackMode.KEEP_ORIGINAL
        )
        for w in (
            self.chk_sync_meta,
            self.chk_realistic_folder,
            self.chk_dedup_sec,
            self.chk_smart_baseline,
            self.chk_enforce_order,
            self.combo_accessed_policy,
        ):
            w.setEnabled(not is_exact)

        self.chk_auto_edit_gap.setEnabled((not is_exact) and follow_active)
        gap_on = (not is_exact) and follow_active and self.chk_auto_edit_gap.isChecked()
        self.spin_gap_min.setEnabled(gap_on)
        self.spin_gap_max.setEnabled(gap_on)

        has_rand = (
            c_rule.has_randomness()
            or m_rule.has_randomness()
            or (follow_active and self.chk_auto_edit_gap.isChecked())
        )
        self.btn_reroll.setEnabled((not is_exact) and has_rand)
        self.btn_reroll.setVisible((not is_exact) and has_rand)

        if is_exact:
            self.advanced_section.set_summary("原样模式无需设置")
        else:
            parts: list[str] = []
            if self.chk_sync_meta.isChecked():
                parts.append("同步元数据")
            if self.chk_dedup_sec.isChecked():
                parts.append("防撞秒")
            if self.combo_accessed_policy.currentData() == AccessedPolicy.KEEP_ORIGINAL.value:
                parts.append("访问原样")
            self.advanced_section.set_summary(" · ".join(parts) if parts else "默认")

    def _on_paths_added(self, paths: list[Path]) -> None:
        if paths and not self.edit_dst.text().strip():
            first = Path(os.path.abspath(os.fspath(paths[0])))
            self.edit_dst.setText(str(first.parent / "复制_保时间输出"))
        has_src = len(self.src_list.get_paths()) > 0
        self.source_strip.setVisible(has_src)
        self.btn_clear.setEnabled(has_src)
        self.rebuild_preview()

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要复制的文件", self._get_last_dir())
        if files:
            ps = [Path(f) for f in files]
            self._save_last_dir(ps[0])
            self.src_list.add_paths(ps)
            self._on_paths_added(ps)

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要复制的文件夹", self._get_last_dir())
        if d:
            ps = [Path(d)]
            self._save_last_dir(ps[0])
            self.src_list.add_paths(ps)
            self._on_paths_added(ps)

    def _pick_dst(self) -> None:
        start_dir = self.edit_dst.text().strip() or self._get_last_dir()
        d = QFileDialog.getExistingDirectory(self, "选择目标文件夹", start_dir)
        if d:
            self._save_last_dir(Path(d))
            self.edit_dst.setText(d)

    def _clear_all(self) -> None:
        self._preview_timer.stop()
        self.src_list.clear_paths()
        self.source_strip.setVisible(False)
        self.btn_clear.setEnabled(False)
        self._current_plan.clear()
        self._last_dst_root = None
        self.btn_pack.setEnabled(False)
        self.btn_pack.setVisible(False)
        self.btn_open_dst.setEnabled(False)
        self.btn_open_dst.setVisible(False)
        self.res_table.setRowCount(0)
        self.res_table.sync_empty_state()
        self.lbl_plan_stats.setText("未选择文件")
        self.lbl_copy_status.setText("列表已清空。")

    def build_options(self) -> CopyOptions:
        c_rule, m_rule = self.dual_editor.build_rules()

        gap_min = self.spin_gap_min.value() * 60
        gap_max = max(gap_min, self.spin_gap_max.value() * 60)

        spread = SpreadConfig(
            spread_mode=SpreadMode.NONE,
            avoid_duplicate_seconds=self.chk_dedup_sec.isChecked(),
            auto_edit_gap=self.chk_auto_edit_gap.isChecked(),
            edit_gap_min_seconds=gap_min,
            edit_gap_max_seconds=gap_max,
            realistic_folder_times=self.chk_realistic_folder.isChecked(),
        )

        acc_val = str(
            self.combo_accessed_policy.currentData()
            or AccessedPolicy.FOLLOW_MODIFIED.value
        )

        return CopyOptions(
            preserve_structure=self.chk_preserve.isChecked(),
            sync_internal_metadata=self.chk_sync_meta.isChecked(),
            spread=spread,
            created_rule=c_rule,
            modified_rule=m_rule,
            accessed_policy=AccessedPolicy(acc_val),
            enforce_order=self.chk_enforce_order.isChecked(),
            smart_baseline=self.chk_smart_baseline.isChecked(),
        )

    def rebuild_preview(self) -> None:
        self._sync_common_controls()
        paths = self.src_list.get_paths()
        has_src = len(paths) > 0
        self.source_strip.setVisible(has_src)
        self.btn_clear.setEnabled(has_src)
        if not paths:
            self._current_plan = []
            self.res_table.setRowCount(0)
            self.res_table.sync_empty_state()
            self.lbl_plan_stats.setText("未选择文件")
            return

        dst_txt = self.edit_dst.text().strip()
        dst_root = Path(dst_txt) if dst_txt else paths[0].parent / "复制_保时间输出"
        opts = self.build_options()
        self._current_plan = build_copy_plan(paths, dst_root, opts)
        self._render_plan_preview()

    def _render_plan_preview(self) -> None:
        dir_cnt = sum(1 for e in self._current_plan if e.is_dir)
        file_cnt = len(self._current_plan) - dir_cnt
        self.lbl_plan_stats.setText(f"{file_cnt} 文件 · {dir_cnt} 目录")
        self.lbl_copy_status.setText(f"已生成 {len(self._current_plan)} 项复制时间预览。")

        self.res_table.setUpdatesEnabled(False)
        try:
            self.res_table.setRowCount(len(self._current_plan))
            for row, entry in enumerate(self._current_plan):
                kind_item = QTableWidgetItem("目录" if entry.is_dir else "文件")
                kind_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.res_table.setItem(row, 0, kind_item)

                path_item = QTableWidgetItem(entry.rel_display)
                path_item.setToolTip(f"源：{entry.src}\n目标：{entry.dst}")
                self.res_table.setItem(row, 1, path_item)

                self.res_table.setItem(row, 2, QTableWidgetItem(entry.orig_times.format_pair()))

                tgt_item = QTableWidgetItem(entry.planned_times.format_pair())
                if (
                    entry.planned_times.created != entry.orig_times.created
                    or entry.planned_times.modified != entry.orig_times.modified
                ):
                    tgt_item.setForeground(QColor("#1D4ED8"))
                self.res_table.setItem(row, 3, tgt_item)

                st = QTableWidgetItem("待复制")
                st.setForeground(QColor("#64748B"))
                st.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.res_table.setItem(row, 4, st)
        finally:
            self.res_table.setUpdatesEnabled(True)

        self.res_table.sync_empty_state()

    def _set_busy_ui(self, busy: bool) -> None:
        self._is_busy = busy
        has_src = len(self.src_list.get_paths()) > 0
        self.btn_add_files.setEnabled(not busy)
        self.btn_add_dir.setEnabled(not busy)
        self.btn_clear.setEnabled((not busy) and has_src)
        self.src_list.setEnabled(not busy)
        self.res_table.setEnabled(not busy)
        self.dual_editor.setEnabled(not busy)
        self.edit_dst.setEnabled(not busy)
        self.btn_browse_dst.setEnabled(not busy)
        self.chk_preserve.setEnabled(not busy)
        self.advanced_section.setEnabled(not busy)
        self.btn_run.setEnabled(not busy)
        self.btn_reset_rules.setEnabled(not busy)
        self.btn_cancel.setVisible(busy)
        self.btn_cancel.setEnabled(busy)
        self.progress.setVisible(busy)
        if busy:
            self.btn_reroll.setEnabled(False)
            self.btn_pack.setEnabled(False)
            self.btn_open_dst.setEnabled(False)
            self.progress.setValue(0)
        else:
            self._sync_common_controls()

    def _start_copy(self) -> None:
        if self.is_busy():
            return
        if self._preview_timer.isActive():
            self._preview_timer.stop()
            self.rebuild_preview()
        paths = self.src_list.get_paths()
        if not paths:
            QMessageBox.information(self, "提示", "请先添加或拖入要复制的文件/文件夹。")
            return
        dst_txt = self.edit_dst.text().strip()
        if not dst_txt:
            QMessageBox.information(self, "提示", "请先选择目标复制目录。")
            return

        if not self._current_plan:
            self.rebuild_preview()

        existing_dsts = [e.dst for e in self._current_plan if (not e.is_dir) and e.dst.exists()]
        if existing_dsts:
            ans = QMessageBox.warning(
                self,
                "目标文件已存在",
                f"目标目录中已有 {len(existing_dsts)} 个同名文件，继续复制将会覆盖这些文件。\n确定继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        opts = self.build_options()
        plan_snapshot = list(self._current_plan)
        self._last_dst_root = Path(dst_txt)
        self._set_busy_ui(True)
        self.lbl_copy_status.setText("正在执行保时间复制...")

        worker = CopyPlanWorker(plan_snapshot, opts)
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_finished)
        worker.error.connect(self._on_error)
        worker.finished.connect(lambda w=worker: self._cleanup_worker(w))
        worker.start()

    def _cancel_copy(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.btn_cancel.setEnabled(False)
            self.lbl_copy_status.setText("正在取消复制，请稍候...")
            self._worker.requestInterruption()

    def _cleanup_worker(self, worker: CopyPlanWorker) -> None:
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()

    def is_busy(self) -> bool:
        return bool(self._is_busy or (self._worker and self._worker.isRunning()))

    def reset_rules(self) -> None:
        """Reset dual-track copy rules to default exact mode and recompute preview."""
        self.dual_editor.reset_to_defaults(emit_signal=False)
        self.rebuild_preview()
        self.lbl_copy_status.setText("已恢复默认时间规则。")

    def reset_settings(self, status_text: str = "已恢复「保时间复制」默认设置。") -> None:
        """Reset copy rules, target directory, and advanced options while keeping source paths."""
        self.dual_editor.reset_to_defaults(emit_signal=False)
        widgets: list[object] = [
            self.edit_dst,
            self.chk_preserve,
            self.chk_sync_meta,
            self.chk_realistic_folder,
            self.chk_dedup_sec,
            self.chk_auto_edit_gap,
            self.spin_gap_min,
            self.spin_gap_max,
            self.chk_smart_baseline,
            self.chk_enforce_order,
            self.combo_accessed_policy,
        ]
        prev_blocked = [(w, w.blockSignals(True)) for w in widgets]
        try:
            paths = self.src_list.get_paths()
            self.edit_dst.setText(str(paths[0].parent / "复制_保时间输出") if paths else "")
            self.chk_preserve.setChecked(True)
            self.chk_sync_meta.setChecked(True)
            self.chk_realistic_folder.setChecked(True)
            self.chk_dedup_sec.setChecked(True)
            self.chk_auto_edit_gap.setChecked(False)
            self.spin_gap_min.setValue(1)
            self.spin_gap_max.setValue(30)
            self.chk_smart_baseline.setChecked(True)
            self.chk_enforce_order.setChecked(True)
            self.combo_accessed_policy.setCurrentIndex(0)
        finally:
            for w, was in prev_blocked:
                w.blockSignals(was)

        self.advanced_section.set_expanded(False)
        self.rebuild_preview()
        self.lbl_copy_status.setText(status_text)

    def shutdown_workers(self) -> None:
        self._is_closing = True
        self._is_busy = False
        self._preview_timer.stop()
        stop_worker(self._worker)
        self._worker = None

    def _on_progress(self, cur: int, tot: int, msg: str) -> None:
        if self._is_closing:
            return
        self.progress.setMaximum(max(tot, 1))
        self.progress.setValue(cur)
        if msg:
            self.lbl_copy_status.setText(msg)

    def _on_error(self, msg: str) -> None:
        if self._is_closing:
            return
        self._set_busy_ui(False)
        self.lbl_copy_status.setText(f"复制失败：{msg}")
        QMessageBox.critical(self, "复制失败", msg)

    def _on_finished(self, results: list[dict]) -> None:
        if self._is_closing:
            return
        was_cancelled = bool(self._worker and self._worker.was_cancelled)
        self._set_busy_ui(False)
        has_pack = bool(results and self._last_dst_root and self._last_dst_root.is_dir())
        self.btn_pack.setEnabled(has_pack)
        self.btn_pack.setVisible(has_pack)
        self.btn_open_dst.setEnabled(has_pack)
        self.btn_open_dst.setVisible(has_pack)

        res_by_dst = {os.path.normcase(str(r["dst"])): r for r in results}
        ordered = [res_by_dst.get(os.path.normcase(str(e.dst))) for e in self._current_plan]
        display_rows = [r for r in ordered if r is not None] or results

        ok_cnt = 0
        self.res_table.setUpdatesEnabled(False)
        try:
            self.res_table.setRowCount(len(display_rows))
            for row, r in enumerate(display_rows):
                orig = r["orig_times"]
                dst = r["dst_times"]
                kind_item = QTableWidgetItem("目录" if r["is_dir"] else "文件")
                kind_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.res_table.setItem(row, 0, kind_item)
                self.res_table.setItem(row, 1, QTableWidgetItem(r.get("rel_display", str(r["dst"]))))
                self.res_table.setItem(row, 2, QTableWidgetItem(orig.format_pair()))
                self.res_table.setItem(row, 3, QTableWidgetItem(dst.format_pair()))
                if r["matched"]:
                    ok_cnt += 1
                layers = ", ".join(r.get("updated_layers", []))
                ok_item = QTableWidgetItem("已完成" if r["matched"] else "存在偏差")
                ok_item.setToolTip(f"目标路径：{r['dst']}\n已应用层：{layers}")
                ok_item.setForeground(QColor("#15803D" if r["matched"] else "#B45309"))
                ok_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.res_table.setItem(row, 4, ok_item)
        finally:
            self.res_table.setUpdatesEnabled(True)

        self.res_table.sync_empty_state()
        if was_cancelled:
            self.lbl_plan_stats.setText(f"已取消 ({ok_cnt}/{len(display_rows)})")
            self.lbl_copy_status.setText(f"复制已取消：已完成 {ok_cnt}/{len(display_rows)} 项。")
        else:
            self.lbl_plan_stats.setText(f"完成 {ok_cnt}/{len(display_rows)}")
            self.lbl_copy_status.setText(f"复制完成：{ok_cnt}/{len(display_rows)} 项时间校验通过。")

    def _open_dst_dir(self) -> None:
        if self._last_dst_root and self._last_dst_root.is_dir():
            try:
                os.startfile(str(self._last_dst_root))  # type: ignore[attr-defined]
            except OSError:
                pass

    def _emit_pack(self) -> None:
        if self._last_dst_root and self._last_dst_root.is_dir():
            suggested = (
                self._last_dst_root.parent / f"{self._last_dst_root.name}_保时间压缩包.zip"
            )
            self.packRequested.emit([self._last_dst_root], suggested)
