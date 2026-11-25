"""Timestamp-preserving copy tab with compact two-pane layout and live preview."""

from __future__ import annotations

import os
from datetime import datetime, time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDateTime, QTime, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.copy_engine import build_copy_plan
from src.core.models import (
    CopyOptions,
    CopyPlanEntry,
    CopyTimeMode,
    SpreadConfig,
    SpreadMode,
    ensure_local_dt,
)
from src.core.win_fs import get_file_times
from src.ui.widgets.common import (
    AutoHeightStackedWidget,
    CollapsibleSection,
    EmptyStateOverlay,
)
from src.ui.workers import CopyPlanWorker


def _h_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("HDivider")
    line.setFrameShape(QFrame.Shape.NoFrame)
    line.setFixedHeight(1)
    return line


class PathDropList(QListWidget):
    """Drag-and-drop list widget accepting files and directories."""

    pathsAdded = Signal(list)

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
        self.setAlternatingRowColors(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setToolTip(placeholder)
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
        self.verticalHeader().setDefaultSectionSize(44)
        self.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)

        hdr = self.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)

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
        self._worker: Optional[CopyPlanWorker] = None
        self._current_plan: list[CopyPlanEntry] = []
        self._last_dst_root: Optional[Path] = None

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

        b_add_f = QPushButton("添加文件")
        b_add_f.clicked.connect(self._pick_files)
        b_add_d = QPushButton("添加文件夹")
        b_add_d.clicked.connect(self._pick_dir)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setEnabled(False)
        self.btn_clear.clicked.connect(self._clear_all)
        self.lbl_plan_stats = QLabel("未选择文件")
        self.lbl_plan_stats.setObjectName("BadgeInfo")

        sh_lay.addWidget(b_add_f)
        sh_lay.addWidget(b_add_d)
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
        self.src_list = PathDropList("将待复制的文件或文件夹拖入此处")
        self.src_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.src_list.setMaximumHeight(54)
        self.src_list.pathsAdded.connect(self._on_paths_added)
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

        # ---- Right Pane: Mode + Target + Collapsible Advanced + Pinned Footer ----
        right_pane = QFrame()
        right_pane.setObjectName("RightPane")
        right_pane.setFixedWidth(348)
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

        # Section 1: Time Mode
        mode_hdr = QHBoxLayout()
        mode_hdr.setContentsMargins(0, 0, 0, 0)
        lbl_mode = QLabel("时间模式")
        lbl_mode.setObjectName("SectionTitle")
        self.btn_reroll = QPushButton("重新随机")
        self.btn_reroll.setObjectName("GhostBtn")
        self.btn_reroll.setToolTip("重新生成一组随机抖动或区间随机时间")
        self.btn_reroll.clicked.connect(self.rebuild_preview)
        mode_hdr.addWidget(lbl_mode)
        mode_hdr.addStretch(1)
        mode_hdr.addWidget(self.btn_reroll)
        cfg_lay.addLayout(mode_hdr)

        seg_track = QFrame()
        seg_track.setObjectName("SegTrack")
        mode_row = QHBoxLayout(seg_track)
        mode_row.setContentsMargins(3, 3, 3, 3)
        mode_row.setSpacing(2)
        self.mode_group = QButtonGroup(self)
        for idx, label in (
            (0, "原样保留"),
            (1, "偏移微调"),
            (2, "顺序递增"),
            (3, "区间随机"),
        ):
            btn = QPushButton(label)
            btn.setObjectName("SegBtn")
            btn.setCheckable(True)
            if idx == 0:
                btn.setChecked(True)
            self.mode_group.addButton(btn, idx)
            mode_row.addWidget(btn, 1)
        cfg_lay.addWidget(seg_track)

        self.mode_stack = AutoHeightStackedWidget()

        # Page 0: Exact 1:1
        p_exact = QWidget()
        pe_lay = QHBoxLayout(p_exact)
        pe_lay.setContentsMargins(0, 2, 0, 2)
        lbl_ex = QLabel("纯字节复制并精确还原原文件与文件夹的创建、修改和访问时间。")
        lbl_ex.setObjectName("MutedLabel")
        lbl_ex.setWordWrap(True)
        pe_lay.addWidget(lbl_ex)
        self.mode_stack.addWidget(p_exact)

        # Page 1: Offset + Jitter
        p_jit = QWidget()
        pj_lay = QGridLayout(p_jit)
        pj_lay.setContentsMargins(0, 2, 0, 2)
        pj_lay.setHorizontalSpacing(8)
        pj_lay.setVerticalSpacing(7)

        self.spin_off_y = QSpinBox()
        self.spin_off_y.setRange(-50, 50)
        self.spin_off_d = QSpinBox()
        self.spin_off_d.setRange(-3650, 3650)
        self.spin_off_h = QSpinBox()
        self.spin_off_h.setRange(-8760, 8760)
        self.spin_off_m = QSpinBox()
        self.spin_off_m.setRange(-1440, 1440)

        pj_lay.addWidget(QLabel("偏移年"), 0, 0)
        pj_lay.addWidget(self.spin_off_y, 0, 1)
        pj_lay.addWidget(QLabel("天"), 0, 2)
        pj_lay.addWidget(self.spin_off_d, 0, 3)
        pj_lay.addWidget(QLabel("时"), 1, 0)
        pj_lay.addWidget(self.spin_off_h, 1, 1)
        pj_lay.addWidget(QLabel("分"), 1, 2)
        pj_lay.addWidget(self.spin_off_m, 1, 3)
        pj_lay.setColumnStretch(1, 1)
        pj_lay.setColumnStretch(3, 1)

        jit_row = QHBoxLayout()
        jit_row.setContentsMargins(0, 0, 0, 0)
        jit_row.setSpacing(6)
        self.spin_jit_val = QSpinBox()
        self.spin_jit_val.setRange(0, 10000)
        self.spin_jit_val.setValue(5)
        self.spin_jit_val.setMinimumWidth(60)
        self.combo_jit_unit = QComboBox()
        self.combo_jit_unit.addItem("秒", 1)
        self.combo_jit_unit.addItem("分钟", 60)
        self.combo_jit_unit.addItem("小时", 3600)
        self.combo_jit_unit.addItem("天", 86400)
        self.combo_jit_unit.setCurrentIndex(1)
        jit_row.addWidget(QLabel("随机微调 ±"))
        jit_row.addWidget(self.spin_jit_val, 1)
        jit_row.addWidget(self.combo_jit_unit)
        pj_lay.addLayout(jit_row, 2, 0, 1, 4)
        self.mode_stack.addWidget(p_jit)

        # Page 2: Sequential Step
        p_seq = QWidget()
        ps_lay = QFormLayout(p_seq)
        ps_lay.setContentsMargins(0, 2, 0, 2)
        ps_lay.setVerticalSpacing(7)
        ps_lay.setHorizontalSpacing(10)

        self.combo_seq_sort = QComboBox()
        self.combo_seq_sort.addItem("按文件名自然排序", "name")
        self.combo_seq_sort.addItem("按原修改时间排序", "orig_time")

        self.chk_seq_custom_start = QCheckBox("指定起始")
        self.dt_seq_start = QDateTimeEdit(QDateTime(2024, 5, 20, 9, 0, 0))
        self.dt_seq_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_seq_start.setCalendarPopup(True)
        self.dt_seq_start.setMinimumWidth(140)
        self.dt_seq_start.setEnabled(False)
        self.chk_seq_custom_start.toggled.connect(self.dt_seq_start.setEnabled)

        step_row = QHBoxLayout()
        step_row.setContentsMargins(0, 0, 0, 0)
        step_row.setSpacing(4)
        self.spin_seq_min = QSpinBox()
        self.spin_seq_min.setRange(1, 10000)
        self.spin_seq_min.setValue(1)
        self.spin_seq_min.setMinimumWidth(52)
        self.spin_seq_max = QSpinBox()
        self.spin_seq_max.setRange(1, 10000)
        self.spin_seq_max.setValue(15)
        self.spin_seq_max.setMinimumWidth(52)
        self.combo_seq_unit = QComboBox()
        self.combo_seq_unit.addItem("秒", 1)
        self.combo_seq_unit.addItem("分钟", 60)
        self.combo_seq_unit.addItem("小时", 3600)
        self.combo_seq_unit.setCurrentIndex(1)
        step_row.addWidget(self.spin_seq_min, 1)
        step_row.addWidget(QLabel("~"))
        step_row.addWidget(self.spin_seq_max, 1)
        step_row.addWidget(self.combo_seq_unit)

        ps_lay.addRow("排序依据", self.combo_seq_sort)
        ps_lay.addRow(self.chk_seq_custom_start, self.dt_seq_start)
        ps_lay.addRow("递增步进", step_row)
        self.mode_stack.addWidget(p_seq)

        # Page 3: Random Range
        p_rnd = QWidget()
        pr_lay = QFormLayout(p_rnd)
        pr_lay.setContentsMargins(0, 2, 0, 2)
        pr_lay.setVerticalSpacing(7)
        pr_lay.setHorizontalSpacing(10)

        self.dt_rand_start = QDateTimeEdit(QDateTime(2024, 1, 2, 9, 0, 0))
        self.dt_rand_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_rand_start.setCalendarPopup(True)
        self.dt_rand_start.setMinimumWidth(140)
        self.dt_rand_end = QDateTimeEdit(QDateTime(2024, 12, 31, 18, 0, 0))
        self.dt_rand_end.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_rand_end.setCalendarPopup(True)
        self.dt_rand_end.setMinimumWidth(140)

        rnd_chk_w = QWidget()
        rnd_chk_row = QHBoxLayout(rnd_chk_w)
        rnd_chk_row.setContentsMargins(0, 0, 0, 0)
        rnd_chk_row.setSpacing(12)
        self.chk_rand_weekdays = QCheckBox("仅限工作日")
        self.chk_rand_weekdays.setChecked(True)
        self.chk_rand_work_hours = QCheckBox("限工作时段")
        self.chk_rand_work_hours.setChecked(True)
        rnd_chk_row.addWidget(self.chk_rand_weekdays)
        rnd_chk_row.addWidget(self.chk_rand_work_hours)
        rnd_chk_row.addStretch(1)

        wh_row = QHBoxLayout()
        wh_row.setContentsMargins(0, 0, 0, 0)
        wh_row.setSpacing(6)
        self.t_rand_ws = QTimeEdit(QTime(9, 0, 0))
        self.t_rand_ws.setDisplayFormat("HH:mm")
        self.t_rand_ws.setMinimumWidth(68)
        self.t_rand_we = QTimeEdit(QTime(18, 0, 0))
        self.t_rand_we.setDisplayFormat("HH:mm")
        self.t_rand_we.setMinimumWidth(68)
        self.chk_rand_work_hours.toggled.connect(self.t_rand_ws.setEnabled)
        self.chk_rand_work_hours.toggled.connect(self.t_rand_we.setEnabled)
        wh_row.addWidget(self.t_rand_ws, 1)
        wh_row.addWidget(QLabel("至"))
        wh_row.addWidget(self.t_rand_we, 1)

        self.chk_rand_sort_asc = QCheckBox("按文件名递增分配")
        self.chk_rand_sort_asc.setChecked(True)

        pr_lay.addRow("起始时间", self.dt_rand_start)
        pr_lay.addRow("结束时间", self.dt_rand_end)
        pr_lay.addRow(rnd_chk_w)
        pr_lay.addRow("工作时段", wh_row)
        pr_lay.addRow(self.chk_rand_sort_asc)
        self.mode_stack.addWidget(p_rnd)

        cfg_lay.addWidget(self.mode_stack)
        cfg_lay.addWidget(_h_divider())

        # Section 2: Target Directory
        lbl_dst = QLabel("复制目标")
        lbl_dst.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_dst)

        dst_row = QHBoxLayout()
        dst_row.setSpacing(6)
        self.edit_dst = QLineEdit()
        self.edit_dst.setPlaceholderText("请选择复制目标文件夹...")
        b_dst = QPushButton("浏览")
        b_dst.clicked.connect(self._pick_dst)
        dst_row.addWidget(self.edit_dst, 1)
        dst_row.addWidget(b_dst)
        cfg_lay.addLayout(dst_row)

        self.chk_preserve = QCheckBox("保留目录结构")
        self.chk_preserve.setChecked(True)
        cfg_lay.addWidget(self.chk_preserve)

        # Section 3: Collapsible Advanced Options
        self.advanced_section = CollapsibleSection("高级选项")
        adv_lay = self.advanced_section.content_layout()

        self.chk_sync_meta = QCheckBox("同步更新副本内部元数据")
        self.chk_sync_meta.setToolTip("偏移或随机模式下，同步修改副本内的 Office/PDF/图片/音视频时间戳")
        self.chk_sync_meta.setChecked(True)

        self.chk_realistic_folder = QCheckBox("文件夹自然错开")
        self.chk_realistic_folder.setToolTip("目录创建时间比内部最早文件早 5~60s，修改时间晚 0~30s")
        self.chk_realistic_folder.setChecked(True)

        self.chk_dedup_sec = QCheckBox("自动去重防撞秒")
        self.chk_dedup_sec.setChecked(True)

        self.chk_auto_edit_gap = QCheckBox("创=改时自动生成耗时")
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

        adv_lay.addWidget(self.chk_sync_meta)
        adv_lay.addWidget(self.chk_realistic_folder)
        adv_lay.addWidget(self.chk_dedup_sec)
        adv_lay.addWidget(self.chk_auto_edit_gap)
        adv_lay.addLayout(gap_row)

        cfg_lay.addWidget(self.advanced_section)
        cfg_lay.addStretch(1)

        scroll.setWidget(cfg_container)
        rp_lay.addWidget(scroll, 1)

        action_footer = QFrame()
        action_footer.setObjectName("ActionFooter")
        af_lay = QVBoxLayout(action_footer)
        af_lay.setContentsMargins(14, 10, 14, 12)
        af_lay.setSpacing(8)

        self.btn_pack = QPushButton("将结果打包为保时间 ZIP")
        self.btn_pack.setEnabled(False)
        self.btn_pack.setVisible(False)
        self.btn_pack.clicked.connect(self._emit_pack)
        af_lay.addWidget(self.btn_pack)

        self.btn_run = QPushButton("开始复制")
        self.btn_run.setObjectName("PrimaryBtn")
        self.btn_run.setMinimumHeight(36)
        self.btn_run.clicked.connect(self._start_copy)
        af_lay.addWidget(self.btn_run)

        rp_lay.addWidget(action_footer)
        root.addWidget(right_pane)

        # Wire live preview updates
        self.mode_group.idClicked.connect(self._on_mode_changed)
        for sp in (
            self.spin_off_y,
            self.spin_off_d,
            self.spin_off_h,
            self.spin_off_m,
            self.spin_jit_val,
            self.spin_seq_min,
            self.spin_seq_max,
            self.spin_gap_min,
            self.spin_gap_max,
        ):
            sp.valueChanged.connect(lambda *_: self.rebuild_preview())
        for cb in (self.combo_jit_unit, self.combo_seq_sort, self.combo_seq_unit):
            cb.currentIndexChanged.connect(lambda *_: self.rebuild_preview())
        for dtw in (
            self.dt_seq_start,
            self.dt_rand_start,
            self.dt_rand_end,
            self.t_rand_ws,
            self.t_rand_we,
        ):
            dtw.dateTimeChanged.connect(lambda *_: self.rebuild_preview())
        for chk in (
            self.chk_seq_custom_start,
            self.chk_rand_weekdays,
            self.chk_rand_work_hours,
            self.chk_rand_sort_asc,
            self.chk_sync_meta,
            self.chk_realistic_folder,
            self.chk_dedup_sec,
            self.chk_auto_edit_gap,
            self.chk_preserve,
        ):
            chk.toggled.connect(lambda *_: self.rebuild_preview())
        self.edit_dst.textChanged.connect(lambda *_: self.rebuild_preview())

        self._sync_common_controls()

    def _on_table_dropped(self, paths: list[Path]) -> None:
        self.src_list.add_paths(paths)
        self._on_paths_added(paths)

    def _on_mode_changed(self, idx: int) -> None:
        self.mode_stack.setCurrentIndex(idx)
        self._sync_common_controls()
        self.rebuild_preview()

    def _sync_common_controls(self) -> None:
        is_exact = self.mode_group.checkedId() == 0
        for w in (
            self.chk_sync_meta,
            self.chk_realistic_folder,
            self.chk_dedup_sec,
            self.chk_auto_edit_gap,
            self.spin_gap_min,
            self.spin_gap_max,
            self.btn_reroll,
        ):
            w.setEnabled(not is_exact)
        self.btn_reroll.setVisible(not is_exact)
        if not is_exact:
            gap_on = self.chk_auto_edit_gap.isChecked()
            self.spin_gap_min.setEnabled(gap_on)
            self.spin_gap_max.setEnabled(gap_on)

        if is_exact:
            self.advanced_section.set_summary("原样模式无需设置")
        else:
            parts: list[str] = []
            if self.chk_sync_meta.isChecked():
                parts.append("同步元数据")
            if self.chk_dedup_sec.isChecked():
                parts.append("防撞秒")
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
        files, _ = QFileDialog.getOpenFileNames(self, "选择要复制的文件")
        if files:
            ps = [Path(f) for f in files]
            self.src_list.add_paths(ps)
            self._on_paths_added(ps)

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要复制的文件夹")
        if d:
            ps = [Path(d)]
            self.src_list.add_paths(ps)
            self._on_paths_added(ps)

    def _pick_dst(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择目标文件夹", self.edit_dst.text())
        if d:
            self.edit_dst.setText(d)

    def _clear_all(self) -> None:
        self.src_list.clear_paths()
        self.source_strip.setVisible(False)
        self.btn_clear.setEnabled(False)
        self._current_plan.clear()
        self._last_dst_root = None
        self.btn_pack.setEnabled(False)
        self.btn_pack.setVisible(False)
        self.res_table.setRowCount(0)
        self.res_table.sync_empty_state()
        self.lbl_plan_stats.setText("未选择文件")
        self.lbl_copy_status.setText("列表已清空。")

    def build_options(self) -> CopyOptions:
        idx = self.mode_group.checkedId()
        mode_map = {
            0: CopyTimeMode.EXACT,
            1: CopyTimeMode.OFFSET_JITTER,
            2: CopyTimeMode.SEQUENTIAL_STEP,
            3: CopyTimeMode.RANDOM_RANGE,
        }
        mode = mode_map.get(idx, CopyTimeMode.EXACT)

        jit_sec = self.spin_jit_val.value() * int(self.combo_jit_unit.currentData() or 1)
        seq_unit = int(self.combo_seq_unit.currentData() or 60)
        step_min = self.spin_seq_min.value() * seq_unit
        step_max = self.spin_seq_max.value() * seq_unit
        if step_max < step_min:
            step_max = step_min

        gap_min = self.spin_gap_min.value() * 60
        gap_max = max(gap_min, self.spin_gap_max.value() * 60)

        def _qdt(w: QDateTimeEdit) -> datetime:
            qd = w.dateTime()
            d, t = qd.date(), qd.time()
            return ensure_local_dt(
                datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
            )

        ws = self.t_rand_ws.time()
        we = self.t_rand_we.time()

        spread = SpreadConfig(
            spread_mode=SpreadMode.NONE,
            jitter_seconds=jit_sec,
            step_min_seconds=step_min,
            step_max_seconds=step_max,
            sort_by=str(self.combo_seq_sort.currentData() or "name"),
            avoid_duplicate_seconds=self.chk_dedup_sec.isChecked(),
            auto_edit_gap=self.chk_auto_edit_gap.isChecked(),
            edit_gap_min_seconds=gap_min,
            edit_gap_max_seconds=gap_max,
            realistic_folder_times=self.chk_realistic_folder.isChecked(),
        )

        return CopyOptions(
            mode=mode,
            preserve_structure=self.chk_preserve.isChecked(),
            sync_internal_metadata=self.chk_sync_meta.isChecked(),
            shift_years=self.spin_off_y.value(),
            shift_days=self.spin_off_d.value(),
            shift_hours=self.spin_off_h.value(),
            shift_minutes=self.spin_off_m.value(),
            use_custom_start=self.chk_seq_custom_start.isChecked(),
            custom_start=_qdt(self.dt_seq_start),
            rand_start=_qdt(self.dt_rand_start),
            rand_end=_qdt(self.dt_rand_end),
            rand_work_hours_only=self.chk_rand_work_hours.isChecked(),
            rand_work_start=time(ws.hour(), ws.minute(), ws.second()),
            rand_work_end=time(we.hour(), we.minute(), we.second()),
            rand_weekdays_only=self.chk_rand_weekdays.isChecked(),
            rand_sort_ascending=self.chk_rand_sort_asc.isChecked(),
            spread=spread,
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
        self.res_table.setRowCount(len(self._current_plan))
        dir_cnt = sum(1 for e in self._current_plan if e.is_dir)
        file_cnt = len(self._current_plan) - dir_cnt
        self.lbl_plan_stats.setText(f"{file_cnt} 文件 · {dir_cnt} 目录")
        self.lbl_copy_status.setText(f"已生成 {len(self._current_plan)} 项复制时间预览。")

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

        self.res_table.sync_empty_state()

    def _start_copy(self) -> None:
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

        opts = self.build_options()
        self._last_dst_root = Path(dst_txt)
        self.btn_run.setEnabled(False)
        self.btn_reroll.setEnabled(False)
        self.btn_pack.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.lbl_copy_status.setText("正在执行保时间复制...")

        self._worker = CopyPlanWorker(list(self._current_plan), opts)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.error.connect(self._on_error)
        self._worker.start()

    def _on_progress(self, cur: int, tot: int, msg: str) -> None:
        self.progress.setMaximum(max(tot, 1))
        self.progress.setValue(cur)
        if msg:
            self.lbl_copy_status.setText(msg)

    def _on_error(self, msg: str) -> None:
        self.btn_run.setEnabled(True)
        self._sync_common_controls()
        self.progress.setVisible(False)
        self.lbl_copy_status.setText(f"复制失败：{msg}")
        QMessageBox.critical(self, "复制失败", msg)

    def _on_finished(self, results: list[dict]) -> None:
        self.btn_run.setEnabled(True)
        self._sync_common_controls()
        self.progress.setVisible(False)
        has_pack = bool(results and self._last_dst_root)
        self.btn_pack.setEnabled(has_pack)
        self.btn_pack.setVisible(has_pack)

        res_by_dst = {os.path.normcase(str(r["dst"])): r for r in results}
        ordered = [res_by_dst.get(os.path.normcase(str(e.dst))) for e in self._current_plan]
        display_rows = [r for r in ordered if r is not None] or results

        self.res_table.setRowCount(len(display_rows))
        ok_cnt = 0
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

        self.res_table.sync_empty_state()
        self.lbl_plan_stats.setText(f"完成 {ok_cnt}/{len(display_rows)}")
        self.lbl_copy_status.setText(f"复制完成：{ok_cnt}/{len(display_rows)} 项时间校验通过。")

    def _emit_pack(self) -> None:
        if self._last_dst_root and self._last_dst_root.is_dir():
            suggested = (
                self._last_dst_root.parent / f"{self._last_dst_root.name}_保时间压缩包.zip"
            )
            self.packRequested.emit([self._last_dst_root], suggested)
