"""Compact rule configuration, output strategy, and collapsible advanced options panel."""

from __future__ import annotations

import calendar
from datetime import datetime, time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDateTime, QTime, Qt, Signal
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
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.models import (
    ProcessOptions,
    ReplacePrecision,
    RuleMode,
    SpreadConfig,
    SpreadMode,
    TimeRule,
    ensure_local_dt,
)
from src.ui.widgets.common import AutoHeightStackedWidget, CollapsibleSection


def _h_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("HDivider")
    line.setFrameShape(QFrame.Shape.NoFrame)
    line.setFixedHeight(1)
    return line


class RulePanel(QScrollArea):
    """Right-hand configuration panel with compact core controls and collapsible advanced options."""

    ruleChanged = Signal()
    rerollRequested = Signal()
    watchYearChanged = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)

        container = QWidget()
        container.setObjectName("TransparentBox")
        self.setWidget(container)
        root = QVBoxLayout(container)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(12)

        # ---- Section 1: Timestamp Rule ----
        rule_hdr = QHBoxLayout()
        rule_hdr.setContentsMargins(0, 0, 0, 0)
        title1 = QLabel("时间规则")
        title1.setObjectName("SectionTitle")
        self.btn_reroll = QPushButton("重新随机")
        self.btn_reroll.setObjectName("GhostBtn")
        self.btn_reroll.setToolTip("按当前随机或分散规则重新生成一组目标时间")
        self.btn_reroll.setVisible(False)
        self.btn_reroll.clicked.connect(self.rerollRequested.emit)
        rule_hdr.addWidget(title1)
        rule_hdr.addStretch(1)
        rule_hdr.addWidget(self.btn_reroll)
        root.addLayout(rule_hdr)

        seg_track = QFrame()
        seg_track.setObjectName("SegTrack")
        seg_row = QHBoxLayout(seg_track)
        seg_row.setContentsMargins(3, 3, 3, 3)
        seg_row.setSpacing(2)
        self.mode_group = QButtonGroup(self)
        mode_defs = [
            (0, "局部替换"),
            (1, "时间平移"),
            (2, "固定时间"),
            (3, "区间随机"),
        ]
        for idx, label in mode_defs:
            btn = QPushButton(label)
            btn.setObjectName("SegBtn")
            btn.setCheckable(True)
            if idx == 0:
                btn.setChecked(True)
            self.mode_group.addButton(btn, idx)
            seg_row.addWidget(btn, 1)
        root.addWidget(seg_track)

        self.mode_stack = AutoHeightStackedWidget()

        # Page 0: Cumulative Prefix Partial Replace
        p_year = QWidget()
        self.f_year = QFormLayout(p_year)
        self.f_year.setContentsMargins(0, 2, 0, 0)
        self.f_year.setVerticalSpacing(7)
        self.f_year.setHorizontalSpacing(10)

        self.combo_replace_precision = QComboBox()
        self.combo_replace_precision.setToolTip("仅替换选中的时间高位，其余低位保留各文件原有值")
        self.combo_replace_precision.addItem("仅改年份", ReplacePrecision.YEAR.value)
        self.combo_replace_precision.addItem("改年月", ReplacePrecision.YEAR_MONTH.value)
        self.combo_replace_precision.addItem("改年月日", ReplacePrecision.DATE.value)
        self.combo_replace_precision.addItem("改年月日时", ReplacePrecision.DATE_HOUR.value)
        self.combo_replace_precision.addItem("改年月日时分", ReplacePrecision.DATE_HOUR_MINUTE.value)

        self.spin_target_year = QSpinBox()
        self.spin_target_year.setRange(1980, 2099)
        self.spin_target_year.setValue(2024)

        self.spin_target_month = QSpinBox()
        self.spin_target_month.setRange(1, 12)
        self.spin_target_month.setValue(1)

        self.spin_target_day = QSpinBox()
        self.spin_target_day.setRange(1, 31)
        self.spin_target_day.setValue(1)

        self.spin_target_hour = QSpinBox()
        self.spin_target_hour.setRange(0, 23)
        self.spin_target_hour.setValue(9)

        self.spin_target_minute = QSpinBox()
        self.spin_target_minute.setRange(0, 59)
        self.spin_target_minute.setValue(0)

        self.f_year.addRow("替换精度", self.combo_replace_precision)
        self.f_year.addRow("目标年份", self.spin_target_year)
        self.f_year.addRow("目标月份", self.spin_target_month)
        self.f_year.addRow("目标日期", self.spin_target_day)
        self.f_year.addRow("目标小时", self.spin_target_hour)
        self.f_year.addRow("目标分钟", self.spin_target_minute)

        self.lbl_replace_hint = QLabel("")
        self.lbl_replace_hint.setWordWrap(True)
        self.lbl_replace_hint.setObjectName("MutedLabel")
        self.f_year.addRow(self.lbl_replace_hint)
        self.mode_stack.addWidget(p_year)

        # Page 1: Time Shift (2x2 compact grid)
        p_shift = QWidget()
        g_shift = QGridLayout(p_shift)
        g_shift.setContentsMargins(0, 2, 0, 0)
        g_shift.setHorizontalSpacing(8)
        g_shift.setVerticalSpacing(7)
        self.spin_shift_years = QSpinBox()
        self.spin_shift_years.setRange(-50, 50)
        self.spin_shift_years.setValue(1)
        self.spin_shift_days = QSpinBox()
        self.spin_shift_days.setRange(-3650, 3650)
        self.spin_shift_days.setValue(0)
        self.spin_shift_hours = QSpinBox()
        self.spin_shift_hours.setRange(-8760, 8760)
        self.spin_shift_hours.setValue(0)
        self.spin_shift_mins = QSpinBox()
        self.spin_shift_mins.setRange(-1440, 1440)
        self.spin_shift_mins.setValue(0)
        g_shift.addWidget(QLabel("年"), 0, 0)
        g_shift.addWidget(self.spin_shift_years, 0, 1)
        g_shift.addWidget(QLabel("天"), 0, 2)
        g_shift.addWidget(self.spin_shift_days, 0, 3)
        g_shift.addWidget(QLabel("时"), 1, 0)
        g_shift.addWidget(self.spin_shift_hours, 1, 1)
        g_shift.addWidget(QLabel("分"), 1, 2)
        g_shift.addWidget(self.spin_shift_mins, 1, 3)
        g_shift.setColumnStretch(1, 1)
        g_shift.setColumnStretch(3, 1)
        self.mode_stack.addWidget(p_shift)

        # Page 2: Fixed
        p_fixed = QWidget()
        f_fixed = QFormLayout(p_fixed)
        f_fixed.setContentsMargins(0, 2, 0, 0)
        f_fixed.setVerticalSpacing(7)
        f_fixed.setHorizontalSpacing(10)
        self.dt_fixed_c = QDateTimeEdit(QDateTime(2024, 5, 20, 10, 0, 0))
        self.dt_fixed_c.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_fixed_c.setCalendarPopup(True)
        self.dt_fixed_c.setMinimumWidth(140)
        self.dt_fixed_m = QDateTimeEdit(QDateTime(2024, 5, 20, 14, 30, 0))
        self.dt_fixed_m.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_fixed_m.setCalendarPopup(True)
        self.dt_fixed_m.setMinimumWidth(140)
        self.dt_fixed_a = QDateTimeEdit(QDateTime(2024, 5, 20, 14, 30, 0))
        self.dt_fixed_a.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_fixed_a.setCalendarPopup(True)
        self.dt_fixed_a.setMinimumWidth(140)
        f_fixed.addRow("创建时间", self.dt_fixed_c)
        f_fixed.addRow("修改时间", self.dt_fixed_m)
        f_fixed.addRow("访问时间", self.dt_fixed_a)
        self.mode_stack.addWidget(p_fixed)

        # Page 3: Random Range
        p_rand = QWidget()
        f_rand = QFormLayout(p_rand)
        f_rand.setContentsMargins(0, 2, 0, 0)
        f_rand.setVerticalSpacing(7)
        f_rand.setHorizontalSpacing(10)
        self.dt_rand_start = QDateTimeEdit(QDateTime(2024, 1, 2, 9, 0, 0))
        self.dt_rand_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_rand_start.setCalendarPopup(True)
        self.dt_rand_start.setMinimumWidth(140)
        self.dt_rand_end = QDateTimeEdit(QDateTime(2024, 12, 31, 18, 0, 0))
        self.dt_rand_end.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_rand_end.setCalendarPopup(True)
        self.dt_rand_end.setMinimumWidth(140)

        chk_w = QWidget()
        chk_row = QHBoxLayout(chk_w)
        chk_row.setContentsMargins(0, 0, 0, 0)
        chk_row.setSpacing(12)
        self.chk_weekdays = QCheckBox("仅限工作日")
        self.chk_weekdays.setChecked(True)
        self.chk_work_hours = QCheckBox("限工作时段")
        self.chk_work_hours.setChecked(True)
        chk_row.addWidget(self.chk_weekdays)
        chk_row.addWidget(self.chk_work_hours)
        chk_row.addStretch(1)

        wh_row = QHBoxLayout()
        wh_row.setContentsMargins(0, 0, 0, 0)
        wh_row.setSpacing(6)
        self.t_work_start = QTimeEdit(QTime(9, 0, 0))
        self.t_work_start.setDisplayFormat("HH:mm")
        self.t_work_start.setMinimumWidth(68)
        self.t_work_end = QTimeEdit(QTime(18, 0, 0))
        self.t_work_end.setDisplayFormat("HH:mm")
        self.t_work_end.setMinimumWidth(68)
        self.chk_work_hours.toggled.connect(self.t_work_start.setEnabled)
        self.chk_work_hours.toggled.connect(self.t_work_end.setEnabled)
        wh_row.addWidget(self.t_work_start, 1)
        wh_row.addWidget(QLabel("至"))
        wh_row.addWidget(self.t_work_end, 1)

        self.spin_rand_gap = QSpinBox()
        self.spin_rand_gap.setRange(0, 10080)
        self.spin_rand_gap.setValue(120)
        self.spin_rand_gap.setSuffix(" 分钟")
        self.spin_rand_gap.setToolTip("修改时间相对创建时间的随机延后上限（分钟）")

        f_rand.addRow("起始时间", self.dt_rand_start)
        f_rand.addRow("结束时间", self.dt_rand_end)
        f_rand.addRow(chk_w)
        f_rand.addRow("工作时段", wh_row)
        f_rand.addRow("修改延后", self.spin_rand_gap)
        self.mode_stack.addWidget(p_rand)

        root.addWidget(self.mode_stack)
        root.addWidget(_h_divider())

        # ---- Section 2: Output Policy ----
        title2 = QLabel("输出方式")
        title2.setObjectName("SectionTitle")
        root.addWidget(title2)

        out_mode_row = QHBoxLayout()
        out_mode_row.setSpacing(16)
        self.radio_out_dir = QRadioButton("输出到新目录")
        self.radio_out_dir.setToolTip("完整保留原文件，将修改结果写入指定目录")
        self.radio_out_dir.setChecked(True)
        self.radio_in_place = QRadioButton("原地修改")
        self.radio_in_place.setToolTip("直接修改原文件，建议开启自动备份")
        out_mode_row.addWidget(self.radio_out_dir)
        out_mode_row.addWidget(self.radio_in_place)
        out_mode_row.addStretch(1)
        root.addLayout(out_mode_row)

        self._out_dir_box = QWidget()
        od_lay = QVBoxLayout(self._out_dir_box)
        od_lay.setContentsMargins(0, 0, 0, 0)
        od_lay.setSpacing(6)
        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self.edit_out_dir = QLineEdit()
        self.edit_out_dir.setPlaceholderText("默认生成在源文件旁“输出_已修改时间”")
        self.btn_browse_out = QPushButton("浏览")
        self.btn_browse_out.clicked.connect(self._browse_out_dir)
        dir_row.addWidget(self.edit_out_dir, 1)
        dir_row.addWidget(self.btn_browse_out)
        od_lay.addLayout(dir_row)
        self.chk_preserve_tree = QCheckBox("保持原目录结构")
        self.chk_preserve_tree.setChecked(True)
        od_lay.addWidget(self.chk_preserve_tree)
        root.addWidget(self._out_dir_box)

        self._in_place_box = QWidget()
        ip_lay = QVBoxLayout(self._in_place_box)
        ip_lay.setContentsMargins(0, 0, 0, 0)
        ip_lay.setSpacing(4)
        self.chk_backup = QCheckBox("修改前自动备份")
        self.chk_backup.setToolTip("在「备份还原」中可一键恢复原文件与原时间戳")
        self.chk_backup.setChecked(True)
        self.chk_backup.setEnabled(False)
        ip_lay.addWidget(self.chk_backup)
        self._in_place_box.setVisible(False)
        root.addWidget(self._in_place_box)

        # Revision notice banner (only visible when office comments/revisions detected)
        self.lbl_rev_notice = QLabel("")
        self.lbl_rev_notice.setObjectName("BadgeWarn")
        self.lbl_rev_notice.setWordWrap(True)
        self.lbl_rev_notice.setVisible(False)
        root.addWidget(self.lbl_rev_notice)

        # ---- Section 3: Collapsible Advanced Options ----
        self.advanced_section = CollapsibleSection("高级选项")
        adv_lay = self.advanced_section.content_layout()

        # Subgroup A: Dispersion
        lbl_sub_spread = QLabel("防雷同分散")
        lbl_sub_spread.setObjectName("SubSectionTitle")
        adv_lay.addWidget(lbl_sub_spread)

        sp_hdr = QHBoxLayout()
        sp_hdr.setSpacing(8)
        sp_hdr.addWidget(QLabel("分散方式"))
        self.combo_spread = QComboBox()
        self.combo_spread.addItem("关闭", SpreadMode.NONE.value)
        self.combo_spread.addItem("随机抖动", SpreadMode.JITTER.value)
        self.combo_spread.addItem("顺序递增", SpreadMode.SEQUENTIAL_STEP.value)
        sp_hdr.addWidget(self.combo_spread, 1)
        adv_lay.addLayout(sp_hdr)

        self.spread_stack = AutoHeightStackedWidget()
        p_sp_none = QWidget()
        p_sp_none.setFixedHeight(0)
        self.spread_stack.addWidget(p_sp_none)

        p_sp_jit = QWidget()
        psj_lay = QHBoxLayout(p_sp_jit)
        psj_lay.setContentsMargins(0, 2, 0, 2)
        psj_lay.setSpacing(6)
        psj_lay.addWidget(QLabel("抖动 ±"))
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
        psj_lay.addWidget(self.spin_jit_val, 1)
        psj_lay.addWidget(self.combo_jit_unit)
        self.spread_stack.addWidget(p_sp_jit)

        p_sp_seq = QWidget()
        pss_lay = QVBoxLayout(p_sp_seq)
        pss_lay.setContentsMargins(0, 2, 0, 2)
        pss_lay.setSpacing(6)
        pss_r1 = QHBoxLayout()
        pss_r1.setSpacing(6)
        pss_r1.addWidget(QLabel("排序"))
        self.combo_step_sort = QComboBox()
        self.combo_step_sort.addItem("按文件名自然排序", "name")
        self.combo_step_sort.addItem("按原修改时间", "orig_time")
        pss_r1.addWidget(self.combo_step_sort, 1)
        pss_r2 = QHBoxLayout()
        pss_r2.setSpacing(4)
        pss_r2.addWidget(QLabel("步进"))
        self.spin_step_min = QSpinBox()
        self.spin_step_min.setRange(1, 10000)
        self.spin_step_min.setValue(1)
        self.spin_step_min.setMinimumWidth(52)
        self.spin_step_max = QSpinBox()
        self.spin_step_max.setRange(1, 10000)
        self.spin_step_max.setValue(15)
        self.spin_step_max.setMinimumWidth(52)
        self.combo_step_unit = QComboBox()
        self.combo_step_unit.addItem("秒", 1)
        self.combo_step_unit.addItem("分钟", 60)
        self.combo_step_unit.addItem("小时", 3600)
        self.combo_step_unit.setCurrentIndex(1)
        pss_r2.addWidget(self.spin_step_min, 1)
        pss_r2.addWidget(QLabel("~"))
        pss_r2.addWidget(self.spin_step_max, 1)
        pss_r2.addWidget(self.combo_step_unit)
        pss_lay.addLayout(pss_r1)
        pss_lay.addLayout(pss_r2)
        self.spread_stack.addWidget(p_sp_seq)

        adv_lay.addWidget(self.spread_stack)

        self.chk_auto_edit_gap = QCheckBox("创=改时自动生成耗时")
        self.chk_auto_edit_gap.setToolTip("当创建时间等于修改时间时，自动添加合理的编辑时长差")
        adv_lay.addWidget(self.chk_auto_edit_gap)

        eg_row = QHBoxLayout()
        eg_row.setContentsMargins(18, 0, 0, 0)
        eg_row.setSpacing(6)
        eg_row.addWidget(QLabel("耗时范围"))
        self.spin_edit_gap_min = QSpinBox()
        self.spin_edit_gap_min.setRange(1, 1440)
        self.spin_edit_gap_min.setValue(1)
        self.spin_edit_gap_min.setMinimumWidth(52)
        self.spin_edit_gap_min.setEnabled(False)
        self.spin_edit_gap_max = QSpinBox()
        self.spin_edit_gap_max.setRange(1, 1440)
        self.spin_edit_gap_max.setValue(30)
        self.spin_edit_gap_max.setMinimumWidth(52)
        self.spin_edit_gap_max.setEnabled(False)
        self.chk_auto_edit_gap.toggled.connect(self.spin_edit_gap_min.setEnabled)
        self.chk_auto_edit_gap.toggled.connect(self.spin_edit_gap_max.setEnabled)
        eg_row.addWidget(self.spin_edit_gap_min, 1)
        eg_row.addWidget(QLabel("~"))
        eg_row.addWidget(self.spin_edit_gap_max, 1)
        eg_row.addWidget(QLabel("分"))
        adv_lay.addLayout(eg_row)

        self.chk_realistic_folder = QCheckBox("文件夹自然错开")
        self.chk_realistic_folder.setToolTip("目录创建时间比内部最早文件早 5~60 秒，修改时间晚 0~30 秒")
        self.chk_realistic_folder.setChecked(True)
        self.chk_avoid_dup = QCheckBox("自动去重防撞秒")
        self.chk_avoid_dup.setToolTip("确保同批处理文件的时间戳精确到秒互不重复")
        self.chk_avoid_dup.setChecked(True)
        adv_lay.addWidget(self.chk_realistic_folder)
        adv_lay.addWidget(self.chk_avoid_dup)

        adv_lay.addWidget(_h_divider())

        # Subgroup B: Baseline & Detection
        lbl_sub_base = QLabel("基准与检测")
        lbl_sub_base.setObjectName("SubSectionTitle")
        adv_lay.addWidget(lbl_sub_base)

        self.chk_smart_baseline = QCheckBox("智能对齐时间基准")
        self.chk_smart_baseline.setChecked(True)
        self.chk_smart_baseline.setToolTip(
            "当文件因复制或下载导致文件系统创建时间晚于修改时间时，自动以内部元时间或修改时间为基准进行局部替换/平移。"
        )
        self.chk_enforce_order = QCheckBox("自动约束 创建 ≤ 修改 ≤ 访问")
        self.chk_enforce_order.setChecked(True)
        self.chk_enforce_order.setToolTip("防止局部替换或固定时间设置后出现创建时间晚于修改时间")
        adv_lay.addWidget(self.chk_smart_baseline)
        adv_lay.addWidget(self.chk_enforce_order)

        watch_row = QHBoxLayout()
        watch_row.setSpacing(8)
        watch_row.addWidget(QLabel("残留旧年份检测"))
        self.edit_watch_year = QLineEdit("2023")
        self.edit_watch_year.setMaximumWidth(84)
        self.edit_watch_year.setToolTip("检测文件系统与内部元数据中是否仍残留该年份")
        watch_row.addWidget(self.edit_watch_year)
        watch_row.addStretch(1)
        adv_lay.addLayout(watch_row)

        adv_lay.addWidget(_h_divider())

        # Subgroup C: Deep Metadata & Anti-Leakage
        lbl_sub_clean = QLabel("深度防残留")
        lbl_sub_clean.setObjectName("SubSectionTitle")
        adv_lay.addWidget(lbl_sub_clean)

        self.chk_ooxml_zip = QCheckBox("重写 Office 内部 ZIP 时间")
        self.chk_ooxml_zip.setToolTip("同步重写 docx/xlsx/pptx 内部 XML 条目的 DOS/NTFS 时间")
        self.chk_ooxml_zip.setChecked(True)
        self.chk_pdf_clean = QCheckBox("清除 PDF 修订历史与 XMP 轨迹")
        self.chk_pdf_clean.setToolTip("移除 PDF 增量更新旧对象段及 xmpMM:History 痕迹")
        self.chk_pdf_clean.setChecked(True)
        self.chk_sync_dirs = QCheckBox("同步更新涉及文件夹时间")
        self.chk_sync_dirs.setChecked(True)
        self.chk_shift_revisions = QCheckBox("一并平移 Office 正文批注/修订日期")
        self.chk_shift_revisions.setToolTip("同步改写 Word/Excel/PPT 正文批注及修订记录中的日期")
        self.chk_shift_revisions.setChecked(False)

        adv_lay.addWidget(self.chk_ooxml_zip)
        adv_lay.addWidget(self.chk_pdf_clean)
        adv_lay.addWidget(self.chk_sync_dirs)
        adv_lay.addWidget(self.chk_shift_revisions)

        root.addWidget(self.advanced_section)
        root.addStretch(1)

        self._sync_target_day_range()
        self._update_replace_precision_ui()
        self._update_reroll_visibility()
        self._update_advanced_summary()

        # Wire signals
        self.mode_group.idClicked.connect(self._on_mode_clicked)
        self.radio_out_dir.toggled.connect(self._sync_output_controls)
        self.radio_in_place.toggled.connect(self._sync_output_controls)

        self.combo_replace_precision.currentIndexChanged.connect(
            self._on_replace_precision_changed
        )
        self.spin_target_year.valueChanged.connect(self._on_target_year_month_changed)
        self.spin_target_month.valueChanged.connect(self._on_target_year_month_changed)

        for widget in (
            self.spin_target_day,
            self.spin_target_hour,
            self.spin_target_minute,
            self.spin_shift_years,
            self.spin_shift_days,
            self.spin_shift_hours,
            self.spin_shift_mins,
            self.spin_rand_gap,
            self.spin_jit_val,
            self.spin_step_min,
            self.spin_step_max,
            self.spin_edit_gap_min,
            self.spin_edit_gap_max,
        ):
            widget.valueChanged.connect(lambda *_: self._emit_rule_changed())
        self.combo_spread.currentIndexChanged.connect(self._on_spread_changed)
        for cb in (self.combo_jit_unit, self.combo_step_sort, self.combo_step_unit):
            cb.currentIndexChanged.connect(lambda *_: self._emit_rule_changed())
        for widget in (
            self.dt_fixed_c,
            self.dt_fixed_m,
            self.dt_fixed_a,
            self.dt_rand_start,
            self.dt_rand_end,
            self.t_work_start,
            self.t_work_end,
        ):
            widget.dateTimeChanged.connect(lambda *_: self._emit_rule_changed())
        for chk in (
            self.chk_weekdays,
            self.chk_work_hours,
            self.chk_smart_baseline,
            self.chk_enforce_order,
            self.chk_auto_edit_gap,
            self.chk_realistic_folder,
            self.chk_avoid_dup,
            self.chk_ooxml_zip,
            self.chk_pdf_clean,
            self.chk_sync_dirs,
            self.chk_shift_revisions,
        ):
            chk.toggled.connect(lambda *_: self._emit_rule_changed())
        self.edit_watch_year.textChanged.connect(self._on_watch_year_changed)

    def _on_watch_year_changed(self, text: str) -> None:
        self._update_advanced_summary()
        self.watchYearChanged.emit(text.strip())

    def _emit_rule_changed(self) -> None:
        self._update_reroll_visibility()
        self._update_advanced_summary()
        self.ruleChanged.emit()

    def _update_reroll_visibility(self) -> None:
        mode_idx = self.mode_group.checkedId()
        spread_val = str(self.combo_spread.currentData() or SpreadMode.NONE.value)
        can_reroll = (mode_idx == 3) or (spread_val != SpreadMode.NONE.value)
        self.btn_reroll.setVisible(can_reroll)

    def _update_advanced_summary(self) -> None:
        parts: list[str] = []
        spread_val = str(self.combo_spread.currentData() or SpreadMode.NONE.value)
        if spread_val == SpreadMode.JITTER.value:
            parts.append("随机抖动")
        elif spread_val == SpreadMode.SEQUENTIAL_STEP.value:
            parts.append("顺序步进")

        if (
            self.chk_ooxml_zip.isChecked()
            or self.chk_pdf_clean.isChecked()
            or self.chk_sync_dirs.isChecked()
        ):
            parts.append("防残留")

        watch = self.edit_watch_year.text().strip()
        if watch:
            parts.append(f"检测 {watch}")

        self.advanced_section.set_summary(" · ".join(parts) if parts else "默认")

    def _current_replace_precision(self) -> ReplacePrecision:
        val = str(self.combo_replace_precision.currentData() or ReplacePrecision.YEAR.value)
        return ReplacePrecision(val)

    def _sync_target_day_range(self) -> None:
        max_day = calendar.monthrange(
            self.spin_target_year.value(), self.spin_target_month.value()
        )[1]
        was_blocked = self.spin_target_day.blockSignals(True)
        try:
            self.spin_target_day.setMaximum(max_day)
        finally:
            self.spin_target_day.blockSignals(was_blocked)

    def _update_replace_precision_ui(self) -> None:
        prec = self._current_replace_precision()
        self.f_year.setRowVisible(
            self.spin_target_month,
            prec
            in (
                ReplacePrecision.YEAR_MONTH,
                ReplacePrecision.DATE,
                ReplacePrecision.DATE_HOUR,
                ReplacePrecision.DATE_HOUR_MINUTE,
            ),
        )
        self.f_year.setRowVisible(
            self.spin_target_day,
            prec
            in (
                ReplacePrecision.DATE,
                ReplacePrecision.DATE_HOUR,
                ReplacePrecision.DATE_HOUR_MINUTE,
            ),
        )
        self.f_year.setRowVisible(
            self.spin_target_hour,
            prec
            in (
                ReplacePrecision.DATE_HOUR,
                ReplacePrecision.DATE_HOUR_MINUTE,
            ),
        )
        self.f_year.setRowVisible(
            self.spin_target_minute,
            prec == ReplacePrecision.DATE_HOUR_MINUTE,
        )
        hints = {
            ReplacePrecision.YEAR: "保留原有月/日/时/分/秒，仅改年份（2月29日顺延为28日）",
            ReplacePrecision.YEAR_MONTH: "保留原有日/时/分/秒，日期超限自动顺延为月末",
            ReplacePrecision.DATE: "保留原有时/分/秒，统一替换年月日",
            ReplacePrecision.DATE_HOUR: "保留原有分/秒，统一替换年月日时",
            ReplacePrecision.DATE_HOUR_MINUTE: "保留原有秒，统一替换年月日时分",
        }
        self.lbl_replace_hint.setText(hints[prec])
        self.mode_stack.updateGeometry()

    def _on_replace_precision_changed(self, _idx: int = 0) -> None:
        self._update_replace_precision_ui()
        self._emit_rule_changed()

    def _on_target_year_month_changed(self, _val: int = 0) -> None:
        self._sync_target_day_range()
        self._emit_rule_changed()

    def _on_spread_changed(self, idx: int) -> None:
        self.spread_stack.setCurrentIndex(idx)
        self._emit_rule_changed()

    def _on_mode_clicked(self, idx: int) -> None:
        self.mode_stack.setCurrentIndex(idx)
        self._emit_rule_changed()

    def _sync_output_controls(self) -> None:
        out_mode = self.radio_out_dir.isChecked()
        self.edit_out_dir.setEnabled(out_mode)
        self.btn_browse_out.setEnabled(out_mode)
        self.chk_preserve_tree.setEnabled(out_mode)
        self.chk_backup.setEnabled(not out_mode)
        self._out_dir_box.setVisible(out_mode)
        self._in_place_box.setVisible(not out_mode)

    def _browse_out_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择输出文件夹", self.edit_out_dir.text())
        if chosen:
            self.edit_out_dir.setText(chosen)

    def suggest_default_output_dir(self, first_file: Path) -> None:
        if not self.edit_out_dir.text().strip():
            self.edit_out_dir.setText(str(first_file.parent / "输出_已修改时间"))

    def update_revision_notice(self, total_rev_count: int, files_with_rev: int) -> None:
        if total_rev_count > 0:
            self.lbl_rev_notice.setText(
                f"检测到 {files_with_rev} 份文档含 {total_rev_count} 处批注/修订日期，可在下方「高级选项」中勾选一并平移。"
            )
            self.lbl_rev_notice.setVisible(True)
        else:
            self.lbl_rev_notice.setVisible(False)

    def build_rule(self) -> TimeRule:
        mode_idx = self.mode_group.checkedId()
        mode_map = {
            0: RuleMode.YEAR_REPLACE,
            1: RuleMode.TIME_SHIFT,
            2: RuleMode.FIXED,
            3: RuleMode.RANDOM_RANGE,
        }

        def _qdt(w: QDateTimeEdit) -> datetime:
            qd = w.dateTime()
            d, t = qd.date(), qd.time()
            return ensure_local_dt(
                datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
            )

        ws = self.t_work_start.time()
        we = self.t_work_end.time()

        spread_val = str(self.combo_spread.currentData() or SpreadMode.NONE.value)
        spread_mode = SpreadMode(spread_val)
        jit_sec = self.spin_jit_val.value() * int(self.combo_jit_unit.currentData() or 1)
        step_unit = int(self.combo_step_unit.currentData() or 60)
        step_min = self.spin_step_min.value() * step_unit
        step_max = max(step_min, self.spin_step_max.value() * step_unit)
        gap_min = self.spin_edit_gap_min.value() * 60
        gap_max = max(gap_min, self.spin_edit_gap_max.value() * 60)

        spread = SpreadConfig(
            spread_mode=spread_mode,
            jitter_seconds=jit_sec,
            step_min_seconds=step_min,
            step_max_seconds=step_max,
            sort_by=str(self.combo_step_sort.currentData() or "name"),
            avoid_duplicate_seconds=self.chk_avoid_dup.isChecked(),
            auto_edit_gap=self.chk_auto_edit_gap.isChecked(),
            edit_gap_min_seconds=gap_min,
            edit_gap_max_seconds=gap_max,
            realistic_folder_times=self.chk_realistic_folder.isChecked(),
        )

        return TimeRule(
            mode=mode_map.get(mode_idx, RuleMode.YEAR_REPLACE),
            target_year=self.spin_target_year.value(),
            replace_precision=self._current_replace_precision(),
            target_month=self.spin_target_month.value(),
            target_day=self.spin_target_day.value(),
            target_hour=self.spin_target_hour.value(),
            target_minute=self.spin_target_minute.value(),
            shift_years=self.spin_shift_years.value(),
            shift_days=self.spin_shift_days.value(),
            shift_hours=self.spin_shift_hours.value(),
            shift_minutes=self.spin_shift_mins.value(),
            fixed_created=_qdt(self.dt_fixed_c),
            fixed_modified=_qdt(self.dt_fixed_m),
            fixed_accessed=_qdt(self.dt_fixed_a),
            rand_start=_qdt(self.dt_rand_start),
            rand_end=_qdt(self.dt_rand_end),
            rand_work_hours_only=self.chk_work_hours.isChecked(),
            rand_work_start=time(ws.hour(), ws.minute(), ws.second()),
            rand_work_end=time(we.hour(), we.minute(), we.second()),
            rand_weekdays_only=self.chk_weekdays.isChecked(),
            rand_max_gap_minutes=self.spin_rand_gap.value(),
            smart_baseline=self.chk_smart_baseline.isChecked(),
            enforce_order=self.chk_enforce_order.isChecked(),
            old_year_watch=self.edit_watch_year.text().strip(),
            spread=spread,
        )

    def build_options(self) -> ProcessOptions:
        out_txt = self.edit_out_dir.text().strip()
        out_dir: Optional[Path] = Path(out_txt) if out_txt else None
        return ProcessOptions(
            output_mode="output_dir" if self.radio_out_dir.isChecked() else "in_place",
            output_dir=out_dir,
            create_backup=self.chk_backup.isChecked(),
            sync_folder_times=self.chk_sync_dirs.isChecked(),
            rewrite_ooxml_zip_times=self.chk_ooxml_zip.isChecked(),
            clean_pdf_history=self.chk_pdf_clean.isChecked(),
            shift_office_revisions=self.chk_shift_revisions.isChecked(),
            preserve_folder_structure=self.chk_preserve_tree.isChecked(),
        )
