"""Timestamp-preserving ZIP (NTFS 0x000a + 0x5455) and optional 7z pack/extract tab."""

from __future__ import annotations

import os
import random
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDateTime, QSettings, QTime, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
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
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.models import TimestampSet
from src.core.rule_engine import generate_random_single_dt
from src.core.zip_ntfs import detect_7z_executable
from src.ui.widgets.common import (
    AutoHeightStackedWidget,
    EmptyStateOverlay,
    h_divider,
    is_test_or_offscreen_env,
    qdt_to_local_dt,
)
from src.ui.widgets.copy_tab import PathDropList
from src.ui.workers import ArchiveCreateWorker, ArchiveExtractWorker, stop_worker

_h_divider = h_divider


class ArchiveLineEdit(QLineEdit):
    """LineEdit accepting drag-and-drop of a .zip or .7z archive file."""

    fileDropped = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile() and u.toLocalFile():
                    local_p = u.toLocalFile()
                    self.setText(local_p)
                    self.fileDropped.emit(local_p)
                    break
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


class ArchiveTab(QWidget):
    """Built-in timestamp-preserving ZIP/7z packing & extraction workspace."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._is_closing = False
        self._pack_busy = False
        self._ext_busy = False
        self._seven_zip_exe: Optional[Path] = self._load_initial_7z_path()
        self._pack_worker: Optional[ArchiveCreateWorker] = None
        self._extract_worker: Optional[ArchiveExtractWorker] = None
        self._last_auto_ext_dst: str = ""
        self._ext_src_user_custom = False
        self._ext_dst_user_custom = False
        self._preview_arc_times: Optional[TimestampSet] = None
        self._last_pack_archive: Optional[Path] = None
        self._last_ext_dir: Optional[Path] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Top Sub-Navigation Bar (Pack | Extract + 7z status button) ----
        top_bar = QFrame()
        top_bar.setObjectName("SubHeader")
        top_bar.setFixedHeight(46)
        tb_lay = QHBoxLayout(top_bar)
        tb_lay.setContentsMargins(14, 0, 14, 0)
        tb_lay.setSpacing(10)

        seg_track = QFrame()
        seg_track.setObjectName("SegTrack")
        seg_lay = QHBoxLayout(seg_track)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(2)

        self.sub_nav_group = QButtonGroup(self)
        for idx, text in ((0, "压缩打包"), (1, "解压还原")):
            btn = QPushButton(text)
            btn.setObjectName("SegBtn")
            btn.setCheckable(True)
            btn.setMinimumWidth(86)
            if idx == 0:
                btn.setChecked(True)
            self.sub_nav_group.addButton(btn, idx)
            seg_lay.addWidget(btn)
        tb_lay.addWidget(seg_track, 0, Qt.AlignmentFlag.AlignVCenter)
        tb_lay.addStretch(1)

        self.btn_pick_7z = QPushButton()
        self.btn_pick_7z.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pick_7z.clicked.connect(self._pick_7z)
        tb_lay.addWidget(self.btn_pick_7z, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(top_bar)

        # ---- Sub-Pages Stack ----
        self.sub_stack = QStackedWidget()
        self.sub_stack.addWidget(self._build_pack_page())
        self.sub_stack.addWidget(self._build_extract_page())
        root.addWidget(self.sub_stack, 1)

        self.sub_nav_group.idClicked.connect(self.sub_stack.setCurrentIndex)
        self._refresh_7z_ui(repolish=False)

    def _load_initial_7z_path(self) -> Optional[Path]:
        if not is_test_or_offscreen_env():
            saved = str(QSettings("TimeForge", "TimeForge").value("tools/seven_zip_exe", "")).strip()
            if saved:
                p = Path(saved)
                if p.is_file():
                    return p
        return detect_7z_executable()

    def _get_last_dir(self) -> str:
        if is_test_or_offscreen_env():
            return ""
        return str(QSettings("TimeForge", "TimeForge").value("paths/last_archive_dir", ""))

    def _save_last_dir(self, path: Path) -> None:
        if is_test_or_offscreen_env():
            return
        d = path if path.is_dir() else path.parent
        QSettings("TimeForge", "TimeForge").setValue("paths/last_archive_dir", str(d))

    def _build_pack_page(self) -> QWidget:
        page = QWidget()
        lay = QHBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Left Pane: Toolbar + File List + Status
        left_pane = QFrame()
        left_pane.setObjectName("LeftPane")
        lp_lay = QVBoxLayout(left_pane)
        lp_lay.setContentsMargins(0, 0, 0, 0)
        lp_lay.setSpacing(0)

        tool_bar = QFrame()
        tool_bar.setObjectName("SourceStrip")
        tool_bar.setFixedHeight(42)
        tl_lay = QHBoxLayout(tool_bar)
        tl_lay.setContentsMargins(14, 0, 14, 0)
        tl_lay.setSpacing(8)

        self.btn_pack_add_f = QPushButton("添加文件")
        self.btn_pack_add_f.clicked.connect(self._pack_pick_files)
        self.btn_pack_add_d = QPushButton("添加文件夹")
        self.btn_pack_add_d.clicked.connect(self._pack_pick_dir)
        self.btn_pack_clear = QPushButton("清空")
        self.btn_pack_clear.setEnabled(False)
        self.btn_pack_clear.clicked.connect(self._pack_clear)
        self.lbl_pack_count = QLabel("0 项待打包")
        self.lbl_pack_count.setObjectName("BadgeInfo")

        tl_lay.addWidget(self.btn_pack_add_f)
        tl_lay.addWidget(self.btn_pack_add_d)
        tl_lay.addWidget(self.btn_pack_clear)
        tl_lay.addStretch(1)
        tl_lay.addWidget(self.lbl_pack_count, 0, Qt.AlignmentFlag.AlignVCenter)
        lp_lay.addWidget(tool_bar)

        self.pack_list = PathDropList(
            placeholder="将要压缩打包的文件或文件夹拖放到此处（选中后按 Delete 或右键可移除）",
            empty_title="将文件或文件夹拖放到此处",
            empty_subtitle="原生写入 NTFS 0x000a 时间扩展头，跨设备传输也能完整保留创建时间",
        )
        self.pack_list.pathsAdded.connect(self._on_pack_paths_added)
        self.pack_list.pathsChanged.connect(self._sync_pack_count)
        lp_lay.addWidget(self.pack_list, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QVBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(4)
        self.pack_progress = QProgressBar()
        self.pack_progress.setTextVisible(False)
        self.pack_progress.setVisible(False)
        self.lbl_pack_result = QLabel("就绪：添加文件或文件夹并设置输出路径。")
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.setWordWrap(True)
        sb_lay.addWidget(self.pack_progress)
        sb_lay.addWidget(self.lbl_pack_result)
        lp_lay.addWidget(status_bar)

        lay.addWidget(left_pane, 1)

        # Right Pane: Pack Options + Pinned Generate Button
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

        cfg = QWidget()
        cfg.setObjectName("TransparentBox")
        cfg_lay = QVBoxLayout(cfg)
        cfg_lay.setContentsMargins(14, 14, 14, 14)
        cfg_lay.setSpacing(12)

        lbl_fmt = QLabel("压缩格式")
        lbl_fmt.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_fmt)

        self.combo_fmt = QComboBox()
        self.combo_fmt.addItem("ZIP（原生保时间）", "zip")
        self.combo_fmt.setToolTip(
            "原生写入 NTFS 0x000a + 0x5455 时间头，7-Zip / WinRAR / 本软件均可完整还原"
        )
        self.combo_fmt.currentIndexChanged.connect(self._on_fmt_changed)
        cfg_lay.addWidget(self.combo_fmt)

        cfg_lay.addWidget(_h_divider())

        arc_time_hdr = QHBoxLayout()
        arc_time_hdr.setContentsMargins(0, 0, 0, 0)
        arc_time_hdr.setSpacing(4)
        lbl_time = QLabel("压缩包自身时间")
        lbl_time.setObjectName("SectionTitle")
        self.btn_arc_reroll = QPushButton("重新随机")
        self.btn_arc_reroll.setObjectName("GhostBtn")
        self.btn_arc_reroll.setToolTip("按当前随机或顺延规则重新生成压缩包预览时间")
        self.btn_arc_reroll.setVisible(False)
        self.btn_arc_reroll.clicked.connect(self._recompute_arc_preview)
        self.btn_arc_reset = QPushButton("重置")
        self.btn_arc_reset.setObjectName("GhostMutedBtn")
        self.btn_arc_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_arc_reset.setToolTip("恢复压缩包自身时间为默认（同步内部最新文件时间）")
        self.btn_arc_reset.clicked.connect(lambda *_: self.reset_archive_time_rules())
        arc_time_hdr.addWidget(lbl_time)
        arc_time_hdr.addStretch(1)
        arc_time_hdr.addWidget(self.btn_arc_reroll)
        arc_time_hdr.addWidget(self.btn_arc_reset)
        cfg_lay.addLayout(arc_time_hdr)

        self.chk_sync_arc_time = QCheckBox("同步为内部最新文件时间")
        self.chk_sync_arc_time.setChecked(True)
        self.chk_sync_arc_time.toggled.connect(self._toggle_custom_arc_time)
        cfg_lay.addWidget(self.chk_sync_arc_time)

        self._arc_custom_box = QWidget()
        acb_lay = QVBoxLayout(self._arc_custom_box)
        acb_lay.setContentsMargins(0, 2, 0, 0)
        acb_lay.setSpacing(8)

        # Mini Track Switcher
        arc_seg = QFrame()
        arc_seg.setObjectName("SegTrack")
        as_lay = QHBoxLayout(arc_seg)
        as_lay.setContentsMargins(3, 3, 3, 3)
        as_lay.setSpacing(3)
        self.arc_track_group = QButtonGroup(self)
        self.arc_track_group.setExclusive(True)
        b_arc_c = QPushButton("创建时间")
        b_arc_c.setObjectName("SegBtn")
        b_arc_c.setCheckable(True)
        b_arc_c.setChecked(True)
        b_arc_m = QPushButton("修改时间")
        b_arc_m.setObjectName("SegBtn")
        b_arc_m.setCheckable(True)
        self.arc_track_group.addButton(b_arc_c, 0)
        self.arc_track_group.addButton(b_arc_m, 1)
        as_lay.addWidget(b_arc_c, 1)
        as_lay.addWidget(b_arc_m, 1)
        acb_lay.addWidget(arc_seg)

        self.arc_track_stack = AutoHeightStackedWidget()

        # Page 0: Created Custom Time
        p_arc_c = QWidget()
        pac_lay = QVBoxLayout(p_arc_c)
        pac_lay.setContentsMargins(0, 0, 0, 0)
        pac_lay.setSpacing(7)

        self.combo_arc_c_mode = QComboBox()
        self.combo_arc_c_mode.addItem("自定义固定", "fixed")
        self.combo_arc_c_mode.addItem("区间随机", "random")
        c_mode_row = QHBoxLayout()
        c_mode_row.setSpacing(8)
        c_mode_row.addWidget(QLabel("创建方式"))
        c_mode_row.addWidget(self.combo_arc_c_mode, 1)
        pac_lay.addLayout(c_mode_row)

        self.arc_c_stack = AutoHeightStackedWidget()
        p_ac_fix = QWidget()
        f_acf = QFormLayout(p_ac_fix)
        f_acf.setContentsMargins(0, 0, 0, 0)
        f_acf.setVerticalSpacing(6)
        self.dt_arc_c_fixed = QDateTimeEdit(QDateTime(2024, 5, 20, 10, 0, 0))
        self.dt_arc_c_fixed.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_c_fixed.setCalendarPopup(True)
        self.dt_arc_c_fixed.setMinimumWidth(140)
        f_acf.addRow("目标时间", self.dt_arc_c_fixed)
        self.arc_c_stack.addWidget(p_ac_fix)

        p_ac_rnd = QWidget()
        f_acr = QFormLayout(p_ac_rnd)
        f_acr.setContentsMargins(0, 0, 0, 0)
        f_acr.setVerticalSpacing(6)
        self.dt_arc_c_rand_start = QDateTimeEdit(QDateTime(2024, 1, 2, 9, 0, 0))
        self.dt_arc_c_rand_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_c_rand_start.setCalendarPopup(True)
        self.dt_arc_c_rand_start.setMinimumWidth(140)
        self.dt_arc_c_rand_end = QDateTimeEdit(QDateTime(2024, 12, 31, 18, 0, 0))
        self.dt_arc_c_rand_end.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_c_rand_end.setCalendarPopup(True)
        self.dt_arc_c_rand_end.setMinimumWidth(140)
        ac_chk_w = QWidget()
        ac_chk_r = QHBoxLayout(ac_chk_w)
        ac_chk_r.setContentsMargins(0, 0, 0, 0)
        ac_chk_r.setSpacing(10)
        self.chk_arc_c_weekdays = QCheckBox("仅限工作日")
        self.chk_arc_c_weekdays.setChecked(True)
        self.chk_arc_c_work_hours = QCheckBox("限工作时段")
        self.chk_arc_c_work_hours.setChecked(True)
        ac_chk_r.addWidget(self.chk_arc_c_weekdays)
        ac_chk_r.addWidget(self.chk_arc_c_work_hours)
        ac_chk_r.addStretch(1)
        ac_wh_r = QHBoxLayout()
        ac_wh_r.setContentsMargins(0, 0, 0, 0)
        ac_wh_r.setSpacing(6)
        self.t_arc_c_ws = QTimeEdit(QTime(9, 0, 0))
        self.t_arc_c_ws.setDisplayFormat("HH:mm")
        self.t_arc_c_we = QTimeEdit(QTime(18, 0, 0))
        self.t_arc_c_we.setDisplayFormat("HH:mm")
        self.chk_arc_c_work_hours.toggled.connect(self.t_arc_c_ws.setEnabled)
        self.chk_arc_c_work_hours.toggled.connect(self.t_arc_c_we.setEnabled)
        ac_wh_r.addWidget(self.t_arc_c_ws, 1)
        ac_wh_r.addWidget(QLabel("至"))
        ac_wh_r.addWidget(self.t_arc_c_we, 1)
        f_acr.addRow("起始时间", self.dt_arc_c_rand_start)
        f_acr.addRow("结束时间", self.dt_arc_c_rand_end)
        f_acr.addRow(ac_chk_w)
        f_acr.addRow("工作时段", ac_wh_r)
        self.arc_c_stack.addWidget(p_ac_rnd)

        pac_lay.addWidget(self.arc_c_stack)
        self.arc_track_stack.addWidget(p_arc_c)

        # Page 1: Modified Custom Time
        p_arc_m = QWidget()
        pam_lay = QVBoxLayout(p_arc_m)
        pam_lay.setContentsMargins(0, 0, 0, 0)
        pam_lay.setSpacing(7)

        self.combo_arc_m_mode = QComboBox()
        self.combo_arc_m_mode.addItem("同创建时间", "same")
        self.combo_arc_m_mode.addItem("基于创建顺延", "lag")
        self.combo_arc_m_mode.addItem("自定义固定", "fixed")
        self.combo_arc_m_mode.addItem("区间随机", "random")
        m_mode_row = QHBoxLayout()
        m_mode_row.setSpacing(8)
        m_mode_row.addWidget(QLabel("修改方式"))
        m_mode_row.addWidget(self.combo_arc_m_mode, 1)
        pam_lay.addLayout(m_mode_row)

        self.arc_m_stack = AutoHeightStackedWidget()

        p_am_same = QWidget()
        pas_lay = QVBoxLayout(p_am_same)
        pas_lay.setContentsMargins(0, 2, 0, 2)
        lbl_same = QLabel("修改时间自动与压缩包创建时间一致。")
        lbl_same.setObjectName("MutedLabel")
        lbl_same.setWordWrap(True)
        pas_lay.addWidget(lbl_same)
        self.arc_m_stack.addWidget(p_am_same)

        p_am_lag = QWidget()
        f_aml = QFormLayout(p_am_lag)
        f_aml.setContentsMargins(0, 0, 0, 0)
        f_aml.setVerticalSpacing(6)
        lag_row = QHBoxLayout()
        lag_row.setContentsMargins(0, 0, 0, 0)
        lag_row.setSpacing(4)
        self.spin_arc_lag_min = QSpinBox()
        self.spin_arc_lag_min.setRange(0, 10000)
        self.spin_arc_lag_min.setValue(1)
        self.spin_arc_lag_min.setMinimumWidth(50)
        self.spin_arc_lag_max = QSpinBox()
        self.spin_arc_lag_max.setRange(0, 10000)
        self.spin_arc_lag_max.setValue(15)
        self.spin_arc_lag_max.setMinimumWidth(50)
        self.combo_arc_lag_unit = QComboBox()
        self.combo_arc_lag_unit.addItem("秒", 1)
        self.combo_arc_lag_unit.addItem("分钟", 60)
        self.combo_arc_lag_unit.addItem("小时", 3600)
        self.combo_arc_lag_unit.addItem("天", 86400)
        self.combo_arc_lag_unit.setCurrentIndex(1)
        lag_row.addWidget(self.spin_arc_lag_min, 1)
        lag_row.addWidget(QLabel("~"))
        lag_row.addWidget(self.spin_arc_lag_max, 1)
        lag_row.addWidget(self.combo_arc_lag_unit)
        f_aml.addRow("顺延范围", lag_row)
        self.arc_m_stack.addWidget(p_am_lag)

        p_am_fix = QWidget()
        f_amf = QFormLayout(p_am_fix)
        f_amf.setContentsMargins(0, 0, 0, 0)
        f_amf.setVerticalSpacing(6)
        self.dt_arc_m_fixed = QDateTimeEdit(QDateTime(2024, 5, 20, 14, 30, 0))
        self.dt_arc_m_fixed.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_m_fixed.setCalendarPopup(True)
        self.dt_arc_m_fixed.setMinimumWidth(140)
        f_amf.addRow("目标时间", self.dt_arc_m_fixed)
        self.arc_m_stack.addWidget(p_am_fix)

        p_am_rnd = QWidget()
        f_amr = QFormLayout(p_am_rnd)
        f_amr.setContentsMargins(0, 0, 0, 0)
        f_amr.setVerticalSpacing(6)
        self.dt_arc_m_rand_start = QDateTimeEdit(QDateTime(2024, 1, 2, 9, 0, 0))
        self.dt_arc_m_rand_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_m_rand_start.setCalendarPopup(True)
        self.dt_arc_m_rand_start.setMinimumWidth(140)
        self.dt_arc_m_rand_end = QDateTimeEdit(QDateTime(2024, 12, 31, 18, 0, 0))
        self.dt_arc_m_rand_end.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_m_rand_end.setCalendarPopup(True)
        self.dt_arc_m_rand_end.setMinimumWidth(140)
        am_chk_w = QWidget()
        am_chk_r = QHBoxLayout(am_chk_w)
        am_chk_r.setContentsMargins(0, 0, 0, 0)
        am_chk_r.setSpacing(10)
        self.chk_arc_m_weekdays = QCheckBox("仅限工作日")
        self.chk_arc_m_weekdays.setChecked(True)
        self.chk_arc_m_work_hours = QCheckBox("限工作时段")
        self.chk_arc_m_work_hours.setChecked(True)
        am_chk_r.addWidget(self.chk_arc_m_weekdays)
        am_chk_r.addWidget(self.chk_arc_m_work_hours)
        am_chk_r.addStretch(1)
        am_wh_r = QHBoxLayout()
        am_wh_r.setContentsMargins(0, 0, 0, 0)
        am_wh_r.setSpacing(6)
        self.t_arc_m_ws = QTimeEdit(QTime(9, 0, 0))
        self.t_arc_m_ws.setDisplayFormat("HH:mm")
        self.t_arc_m_we = QTimeEdit(QTime(18, 0, 0))
        self.t_arc_m_we.setDisplayFormat("HH:mm")
        self.chk_arc_m_work_hours.toggled.connect(self.t_arc_m_ws.setEnabled)
        self.chk_arc_m_work_hours.toggled.connect(self.t_arc_m_we.setEnabled)
        am_wh_r.addWidget(self.t_arc_m_ws, 1)
        am_wh_r.addWidget(QLabel("至"))
        am_wh_r.addWidget(self.t_arc_m_we, 1)
        f_amr.addRow("起始时间", self.dt_arc_m_rand_start)
        f_amr.addRow("结束时间", self.dt_arc_m_rand_end)
        f_amr.addRow(am_chk_w)
        f_amr.addRow("工作时段", am_wh_r)
        self.arc_m_stack.addWidget(p_am_rnd)

        pam_lay.addWidget(self.arc_m_stack)
        self.arc_track_stack.addWidget(p_arc_m)
        acb_lay.addWidget(self.arc_track_stack)

        # Live preview card for custom archive timestamp
        preview_card = QFrame()
        preview_card.setObjectName("DualSummaryCard")
        pv_lay = QVBoxLayout(preview_card)
        pv_lay.setContentsMargins(8, 6, 8, 6)
        self.lbl_arc_preview = QLabel("")
        self.lbl_arc_preview.setObjectName("MutedLabel")
        self.lbl_arc_preview.setWordWrap(True)
        pv_lay.addWidget(self.lbl_arc_preview)
        acb_lay.addWidget(preview_card)

        self._arc_custom_box.setVisible(False)
        cfg_lay.addWidget(self._arc_custom_box)

        cfg_lay.addWidget(_h_divider())

        lbl_out = QLabel("输出路径")
        lbl_out.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_out)

        out_row = QHBoxLayout()
        out_row.setSpacing(6)
        self.edit_pack_out = QLineEdit()
        self.edit_pack_out.setPlaceholderText("默认生成在首个项目同级目录...")
        self.btn_pack_out_browse = QPushButton("浏览")
        self.btn_pack_out_browse.clicked.connect(self._pick_pack_out)
        out_row.addWidget(self.edit_pack_out, 1)
        out_row.addWidget(self.btn_pack_out_browse)
        cfg_lay.addLayout(out_row)

        cfg_lay.addStretch(1)
        scroll.setWidget(cfg)
        rp_lay.addWidget(scroll, 1)

        footer = QFrame()
        footer.setObjectName("ActionFooter")
        ft_lay = QVBoxLayout(footer)
        ft_lay.setContentsMargins(14, 10, 14, 12)
        ft_lay.setSpacing(8)
        self.btn_open_pack_dir = QPushButton("打开输出目录")
        self.btn_open_pack_dir.setEnabled(False)
        self.btn_open_pack_dir.setVisible(False)
        self.btn_open_pack_dir.clicked.connect(self._open_pack_dir)
        ft_lay.addWidget(self.btn_open_pack_dir)
        pack_btn_row = QHBoxLayout()
        pack_btn_row.setSpacing(6)
        self.btn_pack = QPushButton("生成保时间压缩包")
        self.btn_pack.setObjectName("PrimaryBtn")
        self.btn_pack.setMinimumHeight(36)
        self.btn_pack.clicked.connect(self._start_pack)
        self.btn_pack_cancel = QPushButton("取消")
        self.btn_pack_cancel.setObjectName("DangerBtn")
        self.btn_pack_cancel.setMinimumHeight(36)
        self.btn_pack_cancel.setVisible(False)
        self.btn_pack_cancel.clicked.connect(self._cancel_pack)
        pack_btn_row.addWidget(self.btn_pack, 1)
        pack_btn_row.addWidget(self.btn_pack_cancel)
        ft_lay.addLayout(pack_btn_row)
        rp_lay.addWidget(footer)

        lay.addWidget(right_pane)

        # Wire custom archive time controls
        self.arc_track_group.idClicked.connect(self._on_arc_track_switched)
        self.combo_arc_c_mode.currentIndexChanged.connect(self._on_arc_c_mode_changed)
        self.combo_arc_m_mode.currentIndexChanged.connect(self._on_arc_m_mode_changed)
        for w in (
            self.dt_arc_c_fixed,
            self.dt_arc_c_rand_start,
            self.dt_arc_c_rand_end,
            self.t_arc_c_ws,
            self.t_arc_c_we,
            self.dt_arc_m_fixed,
            self.dt_arc_m_rand_start,
            self.dt_arc_m_rand_end,
            self.t_arc_m_ws,
            self.t_arc_m_we,
        ):
            w.dateTimeChanged.connect(lambda *_: self._recompute_arc_preview())
        for sp in (self.spin_arc_lag_min, self.spin_arc_lag_max):
            sp.valueChanged.connect(lambda *_: self._recompute_arc_preview())
        self.combo_arc_lag_unit.currentIndexChanged.connect(
            lambda *_: self._recompute_arc_preview()
        )
        for chk in (
            self.chk_arc_c_weekdays,
            self.chk_arc_c_work_hours,
            self.chk_arc_m_weekdays,
            self.chk_arc_m_work_hours,
        ):
            chk.toggled.connect(lambda *_: self._recompute_arc_preview())

        return page

    def _build_extract_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Compact Top Form
        form_bar = QFrame()
        form_bar.setObjectName("SourceStrip")
        fb_lay = QGridLayout(form_bar)
        fb_lay.setContentsMargins(14, 10, 14, 10)
        fb_lay.setHorizontalSpacing(8)
        fb_lay.setVerticalSpacing(8)

        self.edit_ext_src = ArchiveLineEdit()
        self.edit_ext_src.setPlaceholderText("拖入或选择 .zip / .7z 压缩包...")
        self.edit_ext_src.fileDropped.connect(self._on_ext_src_dropped)
        self.edit_ext_src.textEdited.connect(self._on_ext_src_edited)
        self.btn_ext_src_browse = QPushButton("选择压缩包")
        self.btn_ext_src_browse.clicked.connect(self._pick_extract_src)

        self.edit_ext_dst = QLineEdit()
        self.edit_ext_dst.setPlaceholderText("默认解压到压缩包同目录同名文件夹")
        self.edit_ext_dst.textEdited.connect(self._on_ext_dst_edited)
        self.btn_ext_dst_browse = QPushButton("浏览")
        self.btn_ext_dst_browse.clicked.connect(self._pick_extract_dst)
        self.btn_extract = QPushButton("解压并还原时间")
        self.btn_extract.setObjectName("PrimaryBtn")
        self.btn_extract.clicked.connect(self._start_extract)
        self.btn_ext_cancel = QPushButton("取消")
        self.btn_ext_cancel.setObjectName("DangerBtn")
        self.btn_ext_cancel.setVisible(False)
        self.btn_ext_cancel.clicked.connect(self._cancel_extract)

        ext_action_row = QHBoxLayout()
        ext_action_row.setContentsMargins(0, 0, 0, 0)
        ext_action_row.setSpacing(6)
        ext_action_row.addWidget(self.btn_extract)
        ext_action_row.addWidget(self.btn_ext_cancel)

        fb_lay.addWidget(QLabel("压缩包"), 0, 0)
        fb_lay.addWidget(self.edit_ext_src, 0, 1, 1, 2)
        fb_lay.addWidget(self.btn_ext_src_browse, 0, 3)

        fb_lay.addWidget(QLabel("解压到"), 1, 0)
        fb_lay.addWidget(self.edit_ext_dst, 1, 1)
        fb_lay.addWidget(self.btn_ext_dst_browse, 1, 2)
        fb_lay.addLayout(ext_action_row, 1, 3)
        fb_lay.setColumnStretch(1, 1)
        lay.addWidget(form_bar)

        self.ext_progress = QProgressBar()
        self.ext_progress.setTextVisible(False)
        self.ext_progress.setVisible(False)
        lay.addWidget(self.ext_progress)

        self.ext_table = QTableWidget(0, 4)
        self.ext_table.setHorizontalHeaderLabels(["类型", "解压条目", "还原后时间", "校验"])
        self.ext_table.verticalHeader().setVisible(False)
        ext_row_h = max(44, self.ext_table.fontMetrics().lineSpacing() * 2 + 12)
        self.ext_table.verticalHeader().setDefaultSectionSize(ext_row_h)
        self.ext_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.ext_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.ext_table.setAlternatingRowColors(True)

        hdr = self.ext_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

        self.ext_empty_overlay = EmptyStateOverlay(
            self.ext_table.viewport(),
            "选择或拖入压缩包开始解压",
            "自动读取 NTFS 0x000a 扩展头并还原所有文件与文件夹的创建/修改时间",
        )
        self.ext_empty_overlay.set_empty(True)
        lay.addWidget(self.ext_table, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QHBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        self.lbl_ext_status = QLabel("就绪：选择压缩包后点击“解压并还原时间”。")
        self.lbl_ext_status.setObjectName("MutedLabel")
        self.btn_open_ext_dir = QPushButton("打开解压目录")
        self.btn_open_ext_dir.setObjectName("GhostBtn")
        self.btn_open_ext_dir.setVisible(False)
        self.btn_open_ext_dir.clicked.connect(self._open_ext_dir)
        sb_lay.addWidget(self.lbl_ext_status, 1)
        sb_lay.addWidget(self.btn_open_ext_dir)
        lay.addWidget(status_bar)

        return page

    def _refresh_7z_ui(self, repolish: bool = True) -> None:
        has_7z_opt = any(
            self.combo_fmt.itemData(i) == "7z" for i in range(self.combo_fmt.count())
        )
        if self._seven_zip_exe and self._seven_zip_exe.is_file():
            self.btn_pick_7z.setText("7-Zip: 已就绪")
            self.btn_pick_7z.setObjectName("ToolStatusReady")
            self.btn_pick_7z.setToolTip(
                f"已检测到 7z.exe：{self._seven_zip_exe}\n已支持 .7z 格式打包与解压，点击可重新指定"
            )
            if not has_7z_opt:
                self.combo_fmt.addItem("7z（调用本机 7z.exe）", "7z")
        else:
            self.btn_pick_7z.setText("配置 7z.exe")
            self.btn_pick_7z.setObjectName("ToolStatusMuted")
            self.btn_pick_7z.setToolTip(
                "未检测到 7z.exe；内置原生 ZIP 已支持写入 NTFS 0x000a 完整时间，如需 .7z 格式请点击指定 7z.exe"
            )
        if repolish:
            self.btn_pick_7z.style().unpolish(self.btn_pick_7z)
            self.btn_pick_7z.style().polish(self.btn_pick_7z)

    def _pick_7z(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "选择 7z.exe", "", "7z.exe (7z.exe);;所有文件 (*.*)"
        )
        if f:
            self._seven_zip_exe = Path(f)
            if not is_test_or_offscreen_env():
                QSettings("TimeForge", "TimeForge").setValue("tools/seven_zip_exe", str(self._seven_zip_exe))
            self._refresh_7z_ui(repolish=True)

    def _sync_pack_count(self) -> None:
        cnt = len(self.pack_list.get_paths())
        self.lbl_pack_count.setText(f"{cnt} 项待打包")
        self.btn_pack_clear.setEnabled(cnt > 0)

    def _on_pack_paths_added(self, paths: list[Path]) -> None:
        self._sync_pack_count()
        if paths and not self.edit_pack_out.text().strip():
            first = paths[0]
            name = f"{first.name}_保时间.zip" if first.is_dir() else "保时间压缩包.zip"
            self.edit_pack_out.setText(str(first.parent / name))

    def load_files_for_zip(
        self, paths: list[Path], suggested_out: Optional[Path] = None
    ) -> None:
        self.sub_nav_group.button(0).setChecked(True)
        self.sub_stack.setCurrentIndex(0)
        self.pack_list.clear_paths()
        self.pack_list.add_paths(paths)
        self._sync_pack_count()
        if suggested_out:
            self.edit_pack_out.setText(str(suggested_out))
        elif paths:
            base_parent = paths[0].parent
            self.edit_pack_out.setText(str(base_parent / "已修改时间_保时间压缩包.zip"))

    def _pack_pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要打包的文件", self._get_last_dir())
        if files:
            ps = [Path(f) for f in files]
            self._save_last_dir(ps[0])
            self.pack_list.add_paths(ps)
            self._on_pack_paths_added(ps)

    def _pack_pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要打包的文件夹", self._get_last_dir())
        if d:
            p = Path(d)
            self._save_last_dir(p)
            self.pack_list.add_paths([p])
            self._on_pack_paths_added([p])

    def _pack_clear(self) -> None:
        self.pack_list.clear_paths()
        self._sync_pack_count()
        self._last_pack_archive = None
        self.btn_open_pack_dir.setEnabled(False)
        self.btn_open_pack_dir.setVisible(False)
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText("列表已清空。")

    def _toggle_custom_arc_time(self, checked: bool) -> None:
        custom_on = not checked
        self._arc_custom_box.setVisible(custom_on)
        self._arc_custom_box.setEnabled(custom_on)
        self._update_arc_reroll_visibility()
        if custom_on:
            self._recompute_arc_preview()

    def _on_arc_track_switched(self, idx: int) -> None:
        self.arc_track_stack.setCurrentIndex(idx)
        self._arc_custom_box.updateGeometry()

    def _on_arc_c_mode_changed(self, idx: int) -> None:
        self.arc_c_stack.setCurrentIndex(idx)
        self._update_arc_reroll_visibility()
        self._recompute_arc_preview()

    def _on_arc_m_mode_changed(self, idx: int) -> None:
        self.arc_m_stack.setCurrentIndex(idx)
        self._update_arc_reroll_visibility()
        self._recompute_arc_preview()

    def _update_arc_reroll_visibility(self) -> None:
        if self.chk_sync_arc_time.isChecked():
            self.btn_arc_reroll.setVisible(False)
            return
        c_mode = str(self.combo_arc_c_mode.currentData() or "fixed")
        m_mode = str(self.combo_arc_m_mode.currentData() or "same")
        lag_rand = (
            m_mode == "lag"
            and self.spin_arc_lag_max.value() > self.spin_arc_lag_min.value()
        )
        has_rand = (c_mode == "random") or (m_mode == "random") or lag_rand
        self.btn_arc_reroll.setVisible(has_rand)

    def compute_custom_archive_times(
        self, rng: Optional[random.Random] = None
    ) -> TimestampSet:
        """Compute custom (created, modified, accessed) timestamps for the archive file itself."""
        if rng is None:
            rng = random.Random()

        _qdt = qdt_to_local_dt

        c_mode = str(self.combo_arc_c_mode.currentData() or "fixed")
        if c_mode == "random":
            qc_ws = self.t_arc_c_ws.time()
            qc_we = self.t_arc_c_we.time()
            arc_c = generate_random_single_dt(
                _qdt(self.dt_arc_c_rand_start),
                _qdt(self.dt_arc_c_rand_end),
                weekdays_only=self.chk_arc_c_weekdays.isChecked(),
                work_hours_only=self.chk_arc_c_work_hours.isChecked(),
                work_start=time(qc_ws.hour(), qc_ws.minute(), qc_ws.second()),
                work_end=time(qc_we.hour(), qc_we.minute(), qc_we.second()),
                rng=rng,
            )
        else:
            arc_c = _qdt(self.dt_arc_c_fixed)

        m_mode = str(self.combo_arc_m_mode.currentData() or "same")
        if m_mode == "same":
            arc_m = arc_c
        elif m_mode == "lag":
            unit = int(self.combo_arc_lag_unit.currentData() or 60)
            lo = max(0, min(self.spin_arc_lag_min.value(), self.spin_arc_lag_max.value())) * unit
            hi = max(lo, self.spin_arc_lag_max.value() * unit)
            lag_sec = rng.randint(lo, hi) if hi > lo else lo
            arc_m = arc_c + timedelta(seconds=lag_sec)
        elif m_mode == "random":
            m_start = _qdt(self.dt_arc_m_rand_start)
            m_end = _qdt(self.dt_arc_m_rand_end)
            if m_end < m_start:
                m_end = m_start
            if m_end >= arc_c:
                eff_start = max(m_start, arc_c)
                qm_ws = self.t_arc_m_ws.time()
                qm_we = self.t_arc_m_we.time()
                arc_m = generate_random_single_dt(
                    eff_start,
                    m_end,
                    weekdays_only=self.chk_arc_m_weekdays.isChecked(),
                    work_hours_only=self.chk_arc_m_work_hours.isChecked(),
                    work_start=time(qm_ws.hour(), qm_ws.minute(), qm_ws.second()),
                    work_end=time(qm_we.hour(), qm_we.minute(), qm_we.second()),
                    rng=rng,
                )
            else:
                arc_m = arc_c
        else:
            arc_m = _qdt(self.dt_arc_m_fixed)

        return TimestampSet(created=arc_c, modified=arc_m, accessed=arc_m).clamped()

    def _recompute_arc_preview(self) -> None:
        self._update_arc_reroll_visibility()
        if self.chk_sync_arc_time.isChecked():
            self._preview_arc_times = None
            return
        ts = self.compute_custom_archive_times()
        self._preview_arc_times = ts
        self.lbl_arc_preview.setText(
            f"预览：{ts.format_pair()}"
        )

    def _on_fmt_changed(self) -> None:
        fmt = self.combo_fmt.currentData()
        txt = self.edit_pack_out.text().strip()
        if txt:
            p = Path(txt)
            self.edit_pack_out.setText(str(p.with_suffix(f".{fmt}")))

    def _pick_pack_out(self) -> None:
        fmt = self.combo_fmt.currentData()
        filt = "ZIP 压缩包 (*.zip)" if fmt == "zip" else "7z 压缩包 (*.7z)"
        start_path = self.edit_pack_out.text().strip() or self._get_last_dir()
        f, _ = QFileDialog.getSaveFileName(self, "保存保时间压缩包", start_path, filt)
        if f:
            self._save_last_dir(Path(f))
            self.edit_pack_out.setText(f)

    def _set_pack_busy_ui(self, busy: bool) -> None:
        self._pack_busy = busy
        has_items = len(self.pack_list.get_paths()) > 0
        self.btn_pack_add_f.setEnabled(not busy)
        self.btn_pack_add_d.setEnabled(not busy)
        self.btn_pack_clear.setEnabled((not busy) and has_items)
        self.pack_list.setEnabled(not busy)
        self.combo_fmt.setEnabled(not busy)
        self.chk_sync_arc_time.setEnabled(not busy)
        self._arc_custom_box.setEnabled((not busy) and (not self.chk_sync_arc_time.isChecked()))
        self.edit_pack_out.setEnabled(not busy)
        self.btn_pack_out_browse.setEnabled(not busy)
        self.btn_arc_reroll.setEnabled(not busy)
        self.btn_arc_reset.setEnabled(not busy)
        self.btn_pack.setEnabled(not busy)
        self.btn_pick_7z.setEnabled(not self.is_busy())
        self.btn_pack_cancel.setVisible(busy)
        self.btn_pack_cancel.setEnabled(busy)
        self.pack_progress.setVisible(busy)
        if busy:
            self.pack_progress.setValue(0)
            self.btn_open_pack_dir.setEnabled(False)

    def _start_pack(self) -> None:
        if self._pack_busy or (self._pack_worker and self._pack_worker.isRunning()):
            return
        paths = self.pack_list.get_paths()
        if not paths:
            QMessageBox.information(self, "提示", "请先添加或拖入要压缩的文件或文件夹。")
            return
        out_txt = self.edit_pack_out.text().strip()
        if not out_txt:
            out_txt = str(paths[0].parent / f"保时间压缩包.{self.combo_fmt.currentData()}")
            self.edit_pack_out.setText(out_txt)

        out_path = Path(out_txt)
        if out_path.exists():
            ans = QMessageBox.warning(
                self,
                "压缩包已存在",
                f"目标压缩包已存在：\n{out_path}\n\n确定覆盖原文件吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        fmt = self.combo_fmt.currentData()
        arc_times: Optional[TimestampSet] = None
        if not self.chk_sync_arc_time.isChecked():
            arc_times = self._preview_arc_times or self.compute_custom_archive_times()

        self._set_pack_busy_ui(True)
        self._set_pack_status_muted("正在生成保时间压缩包...")

        worker = ArchiveCreateWorker(
            src_paths=list(paths),
            dst_archive=Path(out_txt),
            fmt=fmt,
            archive_times=arc_times,
            preserve_structure=True,
            seven_zip_exe=self._seven_zip_exe,
        )
        self._pack_worker = worker
        worker.progress.connect(self._on_pack_progress)
        worker.completed.connect(self._on_pack_finished)
        worker.error.connect(self._on_pack_error)
        worker.finished.connect(lambda w=worker: self._cleanup_pack_worker(w))
        worker.start()

    def _cancel_pack(self) -> None:
        if self._pack_worker is not None and self._pack_worker.isRunning():
            self.btn_pack_cancel.setEnabled(False)
            self.lbl_pack_result.setText("正在取消打包，请稍候...")
            self._pack_worker.requestInterruption()

    def _cleanup_pack_worker(self, worker: ArchiveCreateWorker) -> None:
        if self._pack_worker is worker:
            self._pack_worker = None
        worker.deleteLater()

    def is_busy(self) -> bool:
        return bool(
            self._pack_busy
            or self._ext_busy
            or (self._pack_worker and self._pack_worker.isRunning())
            or (self._extract_worker and self._extract_worker.isRunning())
        )

    def _set_pack_status_muted(self, text: str) -> None:
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText(text)

    def reset_archive_time_rules(self, update_status: bool = True) -> None:
        """Reset custom archive timestamp settings back to syncing with latest inner file."""
        widgets: list[object] = [
            self.chk_sync_arc_time,
            self.arc_track_group,
            self.combo_arc_c_mode,
            self.dt_arc_c_fixed,
            self.dt_arc_c_rand_start,
            self.dt_arc_c_rand_end,
            self.chk_arc_c_weekdays,
            self.chk_arc_c_work_hours,
            self.t_arc_c_ws,
            self.t_arc_c_we,
            self.combo_arc_m_mode,
            self.spin_arc_lag_min,
            self.spin_arc_lag_max,
            self.combo_arc_lag_unit,
            self.dt_arc_m_fixed,
            self.dt_arc_m_rand_start,
            self.dt_arc_m_rand_end,
            self.chk_arc_m_weekdays,
            self.chk_arc_m_work_hours,
            self.t_arc_m_ws,
            self.t_arc_m_we,
        ]
        prev_blocked = [(w, w.blockSignals(True)) for w in widgets]
        try:
            self.chk_sync_arc_time.setChecked(True)
            b_c = self.arc_track_group.button(0)
            if b_c is not None:
                b_c.setChecked(True)
            self.arc_track_stack.setCurrentIndex(0)

            self.combo_arc_c_mode.setCurrentIndex(0)
            self.arc_c_stack.setCurrentIndex(0)
            self.dt_arc_c_fixed.setDateTime(QDateTime(2024, 5, 20, 10, 0, 0))
            self.dt_arc_c_rand_start.setDateTime(QDateTime(2024, 1, 2, 9, 0, 0))
            self.dt_arc_c_rand_end.setDateTime(QDateTime(2024, 12, 31, 18, 0, 0))
            self.chk_arc_c_weekdays.setChecked(True)
            self.chk_arc_c_work_hours.setChecked(True)
            self.t_arc_c_ws.setTime(QTime(9, 0, 0))
            self.t_arc_c_we.setTime(QTime(18, 0, 0))
            self.t_arc_c_ws.setEnabled(True)
            self.t_arc_c_we.setEnabled(True)

            self.combo_arc_m_mode.setCurrentIndex(0)
            self.arc_m_stack.setCurrentIndex(0)
            self.spin_arc_lag_min.setValue(1)
            self.spin_arc_lag_max.setValue(15)
            self.combo_arc_lag_unit.setCurrentIndex(1)
            self.dt_arc_m_fixed.setDateTime(QDateTime(2024, 5, 20, 14, 30, 0))
            self.dt_arc_m_rand_start.setDateTime(QDateTime(2024, 1, 2, 9, 0, 0))
            self.dt_arc_m_rand_end.setDateTime(QDateTime(2024, 12, 31, 18, 0, 0))
            self.chk_arc_m_weekdays.setChecked(True)
            self.chk_arc_m_work_hours.setChecked(True)
            self.t_arc_m_ws.setTime(QTime(9, 0, 0))
            self.t_arc_m_we.setTime(QTime(18, 0, 0))
            self.t_arc_m_ws.setEnabled(True)
            self.t_arc_m_we.setEnabled(True)
        finally:
            for w, was in prev_blocked:
                w.blockSignals(was)

        self._preview_arc_times = None
        self.lbl_arc_preview.setText("")
        self._toggle_custom_arc_time(True)
        if update_status:
            self._set_pack_status_muted("已恢复默认压缩包时间设置。")

    def reset_settings(self, status_text: str = "已恢复「压缩 / 解压」默认设置。") -> None:
        """Reset pack and extract options to defaults while preserving queued files, source archive, and 7z path."""
        was_fmt = self.combo_fmt.blockSignals(True)
        try:
            self.combo_fmt.setCurrentIndex(0)
        finally:
            self.combo_fmt.blockSignals(was_fmt)

        self.reset_archive_time_rules(update_status=False)

        paths = self.pack_list.get_paths()
        if paths:
            first = paths[0]
            name = f"{first.name}_保时间.zip" if first.is_dir() else "保时间压缩包.zip"
            self.edit_pack_out.setText(str(first.parent / name))
        else:
            self.edit_pack_out.setText("")

        self._ext_src_user_custom = False
        self._ext_dst_user_custom = False
        src_txt = self.edit_ext_src.text().strip()
        if src_txt:
            arc_p = Path(src_txt)
            suggested = str(arc_p.parent / f"{arc_p.stem}_已还原时间")
            self.edit_ext_dst.setText(suggested)
            self._last_auto_ext_dst = suggested
        else:
            self.edit_ext_dst.setText("")
            self._last_auto_ext_dst = ""

        self._set_pack_status_muted(status_text)
        self.lbl_ext_status.setText(status_text)

    def shutdown_workers(self) -> None:
        self._is_closing = True
        self._pack_busy = False
        self._ext_busy = False
        stop_worker(self._pack_worker)
        self._pack_worker = None
        stop_worker(self._extract_worker)
        self._extract_worker = None

    def _on_pack_progress(self, c: int, t: int, msg: str) -> None:
        if self._is_closing:
            return
        self.pack_progress.setMaximum(max(t, 1))
        self.pack_progress.setValue(c)
        if msg:
            self.lbl_pack_result.setText(msg)

    def _on_pack_error(self, msg: str) -> None:
        if self._is_closing:
            return
        self._set_pack_busy_ui(False)
        self.lbl_pack_result.setObjectName("BadgeWarn")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText(f"打包失败：{msg}")
        QMessageBox.critical(self, "打包失败", msg)

    def _on_ext_src_dropped(self, p: str) -> None:
        self._ext_src_user_custom = True
        self._update_extract_src(Path(p), force_dst_reset=False)

    def _on_ext_src_edited(self, text: str) -> None:
        self._ext_src_user_custom = bool(text.strip())

    def _on_ext_dst_edited(self, text: str) -> None:
        t = text.strip()
        self._ext_dst_user_custom = bool(t) and t != self._last_auto_ext_dst

    def _update_extract_src(self, arc_path: Path, force_dst_reset: bool = False) -> None:
        self.edit_ext_src.setText(str(arc_path))
        suggested_dst = str(arc_path.parent / f"{arc_path.stem}_已还原时间")
        cur_dst = self.edit_ext_dst.text().strip()
        if force_dst_reset or not cur_dst or cur_dst == self._last_auto_ext_dst:
            self.edit_ext_dst.setText(suggested_dst)
            self._last_auto_ext_dst = suggested_dst

    def _on_pack_finished(self, info: dict) -> None:
        if self._is_closing:
            return
        self._set_pack_busy_ui(False)
        if info.get("cancelled"):
            self._set_pack_status_muted("已取消打包。")
            return
        arc_ts = info["archive_times"]
        arc_path = Path(info["archive_path"])
        self._last_pack_archive = arc_path
        has_dir = arc_path.parent.is_dir()
        self.btn_open_pack_dir.setEnabled(has_dir)
        self.btn_open_pack_dir.setVisible(has_dir)
        self.lbl_pack_result.setObjectName("BadgeSuccess")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText(
            f"已生成：{info['archive_path']}（{info['file_count']} 文件 / {info['dir_count']} 目录，压缩包时间 {arc_ts.format_compact()}）"
        )
        if not self._ext_src_user_custom:
            self._update_extract_src(arc_path, force_dst_reset=not self._ext_dst_user_custom)

    def _open_pack_dir(self) -> None:
        if self._last_pack_archive and self._last_pack_archive.parent.is_dir():
            try:
                os.startfile(str(self._last_pack_archive.parent))  # type: ignore[attr-defined]
            except OSError:
                pass

    def _pick_extract_src(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "选择压缩包", self._get_last_dir(), "支持的压缩包 (*.zip *.7z);;所有文件 (*.*)"
        )
        if f:
            p = Path(f)
            self._save_last_dir(p)
            self._ext_src_user_custom = True
            self._update_extract_src(p, force_dst_reset=False)

    def _pick_extract_dst(self) -> None:
        start_dir = self.edit_ext_dst.text().strip() or self._get_last_dir()
        d = QFileDialog.getExistingDirectory(self, "选择解压目标目录", start_dir)
        if d:
            self._save_last_dir(Path(d))
            self._ext_dst_user_custom = True
            self.edit_ext_dst.setText(d)

    def _set_ext_busy_ui(self, busy: bool) -> None:
        self._ext_busy = busy
        self.edit_ext_src.setEnabled(not busy)
        self.btn_ext_src_browse.setEnabled(not busy)
        self.edit_ext_dst.setEnabled(not busy)
        self.btn_ext_dst_browse.setEnabled(not busy)
        self.btn_extract.setEnabled(not busy)
        self.btn_pick_7z.setEnabled(not self.is_busy())
        self.btn_ext_cancel.setVisible(busy)
        self.btn_ext_cancel.setEnabled(busy)
        self.ext_progress.setVisible(busy)
        if busy:
            self.ext_progress.setValue(0)
            self.btn_open_ext_dir.setVisible(False)

    def _start_extract(self) -> None:
        if self._ext_busy or (self._extract_worker and self._extract_worker.isRunning()):
            return
        src_txt = self.edit_ext_src.text().strip()
        if not src_txt or not Path(src_txt).is_file():
            QMessageBox.information(self, "提示", "请先选择有效的 .zip 或 .7z 压缩包。")
            return
        src_p = Path(src_txt)
        dst_txt = self.edit_ext_dst.text().strip()
        if not dst_txt:
            dst_txt = str(src_p.parent / f"{src_p.stem}_已还原时间")
            self.edit_ext_dst.setText(dst_txt)

        self._last_ext_dir = Path(dst_txt)
        self._set_ext_busy_ui(True)
        self.ext_table.setRowCount(0)
        self.ext_empty_overlay.set_empty(True)
        self.lbl_ext_status.setText("正在解压并还原 NTFS 时间戳...")

        worker = ArchiveExtractWorker(
            archive_path=src_p,
            dst_dir=self._last_ext_dir,
            seven_zip_exe=self._seven_zip_exe,
        )
        self._extract_worker = worker
        worker.progress.connect(self._on_ext_progress)
        worker.completed.connect(self._on_ext_finished)
        worker.error.connect(self._on_ext_error)
        worker.finished.connect(lambda w=worker: self._cleanup_ext_worker(w))
        worker.start()

    def _cancel_extract(self) -> None:
        if self._extract_worker is not None and self._extract_worker.isRunning():
            self.btn_ext_cancel.setEnabled(False)
            self.lbl_ext_status.setText("正在取消解压，请稍候...")
            self._extract_worker.requestInterruption()

    def _cleanup_ext_worker(self, worker: ArchiveExtractWorker) -> None:
        if self._extract_worker is worker:
            self._extract_worker = None
        worker.deleteLater()

    def _on_ext_progress(self, c: int, t: int, msg: str) -> None:
        if self._is_closing:
            return
        self.ext_progress.setMaximum(max(t, 1))
        self.ext_progress.setValue(c)
        if msg:
            self.lbl_ext_status.setText(msg)

    def _on_ext_error(self, msg: str) -> None:
        if self._is_closing:
            return
        self._set_ext_busy_ui(False)
        self.lbl_ext_status.setText(f"解压失败：{msg}")
        QMessageBox.critical(self, "解压失败", msg)

    def _on_ext_finished(self, results: list[dict]) -> None:
        if self._is_closing:
            return
        was_cancelled = bool(self._extract_worker and self._extract_worker.was_cancelled)
        self._set_ext_busy_ui(False)
        matched_cnt = 0
        dos_only_cnt = 0
        self.ext_table.setUpdatesEnabled(False)
        try:
            self.ext_table.setRowCount(len(results))
            for row, r in enumerate(results):
                ts = r["restored_times"]
                kind = QTableWidgetItem("目录" if r["is_dir"] else "文件")
                kind.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.ext_table.setItem(row, 0, kind)
                self.ext_table.setItem(row, 1, QTableWidgetItem(r["name"]))
                self.ext_table.setItem(row, 2, QTableWidgetItem(ts.format_pair()))
                has_ext = r.get("has_extended_time", True)
                if r["matched"] and has_ext:
                    matched_cnt += 1
                    ok = QTableWidgetItem("已还原")
                    ok.setForeground(QColor("#15803D"))
                elif not has_ext:
                    dos_only_cnt += 1
                    ok = QTableWidgetItem("仅 DOS 精度")
                    ok.setForeground(QColor("#B45309"))
                else:
                    ok = QTableWidgetItem("存在偏差")
                    ok.setForeground(QColor("#B45309"))
                ok.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.ext_table.setItem(row, 3, ok)
        finally:
            self.ext_table.setUpdatesEnabled(True)

        self.ext_empty_overlay.set_empty(len(results) == 0)
        can_open = bool(self._last_ext_dir and self._last_ext_dir.is_dir())
        self.btn_open_ext_dir.setVisible(can_open)
        if was_cancelled:
            self.lbl_ext_status.setText(f"解压已取消：已处理 {len(results)} 项。")
            return
        msg = f"解压完成：共 {len(results)} 项，{matched_cnt} 项已完整还原创建时间"
        if dos_only_cnt > 0:
            msg += f"，{dos_only_cnt} 项仅含 DOS 精度（无 NTFS 扩展头）"
        self.lbl_ext_status.setText(msg + "。")

    def _open_ext_dir(self) -> None:
        if self._last_ext_dir and self._last_ext_dir.is_dir():
            try:
                os.startfile(str(self._last_ext_dir))  # type: ignore[attr-defined]
            except OSError:
                pass
