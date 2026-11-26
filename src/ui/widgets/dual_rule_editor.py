"""Reusable single-track and dual-track timestamp rule editor widgets."""

from __future__ import annotations

import calendar
from datetime import datetime, time
from typing import Optional

from PySide6.QtCore import QDateTime, QTime, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.models import (
    ReplacePrecision,
    TrackMode,
    TrackRule,
    ensure_local_dt,
)
from src.ui.widgets.common import AutoHeightStackedWidget, dt_to_qdt, qdt_to_local_dt

_qdt_to_local_dt = qdt_to_local_dt


class SingleTrackEditor(QWidget):
    """Per-track rule editor supporting all modes plus optional inline jitter."""

    changed = Signal()

    _JITTER_MODES = {
        TrackMode.PARTIAL_REPLACE,
        TrackMode.TIME_SHIFT,
        TrackMode.FIXED,
    }

    _ATTR_TO_MODE: dict[str, TrackMode] = {
        "f_partial": TrackMode.PARTIAL_REPLACE,
        "combo_replace_precision": TrackMode.PARTIAL_REPLACE,
        "spin_target_year": TrackMode.PARTIAL_REPLACE,
        "spin_target_month": TrackMode.PARTIAL_REPLACE,
        "spin_target_day": TrackMode.PARTIAL_REPLACE,
        "spin_target_hour": TrackMode.PARTIAL_REPLACE,
        "spin_target_minute": TrackMode.PARTIAL_REPLACE,
        "lbl_replace_hint": TrackMode.PARTIAL_REPLACE,
        "spin_shift_years": TrackMode.TIME_SHIFT,
        "spin_shift_days": TrackMode.TIME_SHIFT,
        "spin_shift_hours": TrackMode.TIME_SHIFT,
        "spin_shift_mins": TrackMode.TIME_SHIFT,
        "dt_fixed": TrackMode.FIXED,
        "dt_rand_start": TrackMode.RANDOM_RANGE,
        "dt_rand_end": TrackMode.RANDOM_RANGE,
        "chk_weekdays": TrackMode.RANDOM_RANGE,
        "chk_work_hours": TrackMode.RANDOM_RANGE,
        "t_work_start": TrackMode.RANDOM_RANGE,
        "t_work_end": TrackMode.RANDOM_RANGE,
        "chk_rand_sort_asc": TrackMode.RANDOM_RANGE,
        "combo_step_sort": TrackMode.SEQUENTIAL_STEP,
        "chk_step_custom_start": TrackMode.SEQUENTIAL_STEP,
        "dt_step_start": TrackMode.SEQUENTIAL_STEP,
        "spin_step_min": TrackMode.SEQUENTIAL_STEP,
        "spin_step_max": TrackMode.SEQUENTIAL_STEP,
        "combo_step_unit": TrackMode.SEQUENTIAL_STEP,
        "spin_lag_min": TrackMode.RELATIVE_LAG,
        "spin_lag_max": TrackMode.RELATIVE_LAG,
        "combo_lag_unit": TrackMode.RELATIVE_LAG,
        "chk_lag_weekdays": TrackMode.RELATIVE_LAG,
        "chk_lag_work_hours": TrackMode.RELATIVE_LAG,
        "t_lag_ws": TrackMode.RELATIVE_LAG,
        "t_lag_we": TrackMode.RELATIVE_LAG,
    }

    def __init__(
        self,
        is_modified: bool = False,
        default_mode: TrackMode = TrackMode.PARTIAL_REPLACE,
        default_rand_sort_asc: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._is_modified = is_modified
        self._mode_order: list[TrackMode] = []
        self._mode_to_idx: dict[TrackMode, int] = {}
        self._built_modes: set[TrackMode] = set()
        self._default_rand_sort_asc = default_rand_sort_asc

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # ---- Compact 2-row mode grid ----
        grid_track = QFrame()
        grid_track.setObjectName("SegTrack")
        mode_grid = QGridLayout(grid_track)
        mode_grid.setContentsMargins(3, 3, 3, 3)
        mode_grid.setHorizontalSpacing(3)
        mode_grid.setVerticalSpacing(3)

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)

        if is_modified:
            mode_defs = [
                (0, 0, TrackMode.FOLLOW_CREATED, "跟随创建"),
                (0, 1, TrackMode.RELATIVE_LAG, "相对顺延"),
                (0, 2, TrackMode.KEEP_ORIGINAL, "保持原样"),
                (0, 3, TrackMode.PARTIAL_REPLACE, "局部替换"),
                (1, 0, TrackMode.TIME_SHIFT, "时间平移"),
                (1, 1, TrackMode.FIXED, "固定时间"),
                (1, 2, TrackMode.RANDOM_RANGE, "区间随机"),
                (1, 3, TrackMode.SEQUENTIAL_STEP, "顺序顺延"),
            ]
        else:
            mode_defs = [
                (0, 0, TrackMode.KEEP_ORIGINAL, "保持原样"),
                (0, 1, TrackMode.PARTIAL_REPLACE, "局部替换"),
                (0, 2, TrackMode.TIME_SHIFT, "时间平移"),
                (1, 0, TrackMode.FIXED, "固定时间"),
                (1, 1, TrackMode.RANDOM_RANGE, "区间随机"),
                (1, 2, TrackMode.SEQUENTIAL_STEP, "顺序顺延"),
            ]

        for idx, (row, col, mode, label) in enumerate(mode_defs):
            self._mode_order.append(mode)
            self._mode_to_idx[mode] = idx
            btn = QPushButton(label)
            btn.setObjectName("ModeGridBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mode_group.addButton(btn, idx)
            mode_grid.addWidget(btn, row, col)
        for col in range(4 if is_modified else 3):
            mode_grid.setColumnStretch(col, 1)

        root.addWidget(grid_track)

        # ---- Parameter Stack (lazy-build non-default pages on first access/selection) ----
        if default_mode not in self._mode_to_idx:
            default_mode = self._mode_order[0]
        self._default_mode = default_mode

        self.mode_stack = AutoHeightStackedWidget()
        for mode in self._mode_order:
            self.mode_stack.addLazyWidget(lambda m=mode: self._create_and_wire_mode_page(m))
        root.addWidget(self.mode_stack)

        # ---- Inline Jitter Box (for PARTIAL_REPLACE / TIME_SHIFT / FIXED) ----
        self.jitter_box = QWidget()
        jb_lay = QHBoxLayout(self.jitter_box)
        jb_lay.setContentsMargins(0, 2, 0, 0)
        jb_lay.setSpacing(6)

        self.chk_jitter = QCheckBox("附加随机抖动 ±")
        self.chk_jitter.setToolTip("仅对当前轨道结果叠加 ± 随机偏移，防止批量时间雷同")
        self.spin_jitter_val = QSpinBox()
        self.spin_jitter_val.setRange(0, 10000)
        self.spin_jitter_val.setValue(5)
        self.spin_jitter_val.setMinimumWidth(56)
        self.spin_jitter_val.setEnabled(False)
        self.combo_jitter_unit = QComboBox()
        self.combo_jitter_unit.addItem("秒", 1)
        self.combo_jitter_unit.addItem("分钟", 60)
        self.combo_jitter_unit.addItem("小时", 3600)
        self.combo_jitter_unit.addItem("天", 86400)
        self.combo_jitter_unit.setCurrentIndex(1)
        self.combo_jitter_unit.setEnabled(False)

        self.chk_jitter.toggled.connect(self.spin_jitter_val.setEnabled)
        self.chk_jitter.toggled.connect(self.combo_jitter_unit.setEnabled)

        jb_lay.addWidget(self.chk_jitter)
        jb_lay.addWidget(self.spin_jitter_val, 1)
        jb_lay.addWidget(self.combo_jitter_unit)
        root.addWidget(self.jitter_box)

        # Set initial mode cleanly before connecting external change signals
        init_idx = self._mode_to_idx[default_mode]
        init_btn = self.mode_group.button(init_idx)
        if init_btn is not None:
            init_btn.setChecked(True)
        self.mode_stack.setCurrentIndex(init_idx)
        self._update_jitter_visibility()

        # Wire non-lazy signals
        self.mode_group.idClicked.connect(self._on_mode_btn_clicked)
        self.spin_jitter_val.valueChanged.connect(lambda *_: self.changed.emit())
        self.combo_jitter_unit.currentIndexChanged.connect(lambda *_: self.changed.emit())
        self.chk_jitter.toggled.connect(lambda *_: self.changed.emit())

    def __getattr__(self, name: str):
        mode = self._ATTR_TO_MODE.get(name)
        if mode is not None and mode in self._mode_to_idx:
            self._ensure_mode_page(mode)
            return object.__getattribute__(self, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _ensure_mode_page(self, mode: TrackMode) -> None:
        if mode not in self._built_modes and mode in self._mode_to_idx:
            self.mode_stack.widget(self._mode_to_idx[mode])

    def _create_and_wire_mode_page(self, mode: TrackMode) -> QWidget:
        page = self._build_mode_page(mode, default_rand_sort_asc=self._default_rand_sort_asc)
        self._built_modes.add(mode)
        if mode == TrackMode.PARTIAL_REPLACE:
            self._sync_target_day_range()
            self._update_replace_precision_ui()
            self.combo_replace_precision.currentIndexChanged.connect(self._on_precision_changed)
            self.spin_target_year.valueChanged.connect(self._on_ym_changed)
            self.spin_target_month.valueChanged.connect(self._on_ym_changed)
            for w in (self.spin_target_day, self.spin_target_hour, self.spin_target_minute):
                w.valueChanged.connect(lambda *_: self.changed.emit())
        elif mode == TrackMode.TIME_SHIFT:
            for w in (
                self.spin_shift_years,
                self.spin_shift_days,
                self.spin_shift_hours,
                self.spin_shift_mins,
            ):
                w.valueChanged.connect(lambda *_: self.changed.emit())
        elif mode == TrackMode.FIXED:
            self.dt_fixed.dateTimeChanged.connect(lambda *_: self.changed.emit())
        elif mode == TrackMode.RANDOM_RANGE:
            for dtw in (
                self.dt_rand_start,
                self.dt_rand_end,
                self.t_work_start,
                self.t_work_end,
            ):
                dtw.dateTimeChanged.connect(lambda *_: self.changed.emit())
            for chk in (self.chk_weekdays, self.chk_work_hours, self.chk_rand_sort_asc):
                chk.toggled.connect(lambda *_: self.changed.emit())
        elif mode == TrackMode.SEQUENTIAL_STEP:
            for w in (self.spin_step_min, self.spin_step_max):
                w.valueChanged.connect(lambda *_: self.changed.emit())
            for cb in (self.combo_step_sort, self.combo_step_unit):
                cb.currentIndexChanged.connect(lambda *_: self.changed.emit())
            self.dt_step_start.dateTimeChanged.connect(lambda *_: self.changed.emit())
            self.chk_step_custom_start.toggled.connect(lambda *_: self.changed.emit())
        elif mode == TrackMode.RELATIVE_LAG:
            for w in (self.spin_lag_min, self.spin_lag_max):
                w.valueChanged.connect(lambda *_: self.changed.emit())
            self.combo_lag_unit.currentIndexChanged.connect(lambda *_: self.changed.emit())
            for dtw in (self.t_lag_ws, self.t_lag_we):
                dtw.dateTimeChanged.connect(lambda *_: self.changed.emit())
            for chk in (self.chk_lag_weekdays, self.chk_lag_work_hours):
                chk.toggled.connect(lambda *_: self.changed.emit())
        return page

    def _build_mode_page(
        self, mode: TrackMode, default_rand_sort_asc: bool
    ) -> QWidget:
        if mode == TrackMode.KEEP_ORIGINAL:
            p = QWidget()
            lay = QVBoxLayout(p)
            lay.setContentsMargins(0, 2, 0, 2)
            txt = (
                "保持各文件原有的修改时间不变。"
                if self._is_modified
                else "保持各文件原有的创建时间不变。"
            )
            lbl = QLabel(txt)
            lbl.setObjectName("MutedLabel")
            lbl.setWordWrap(True)
            lay.addWidget(lbl)
            return p

        if mode == TrackMode.FOLLOW_CREATED:
            p = QWidget()
            lay = QVBoxLayout(p)
            lay.setContentsMargins(0, 2, 0, 2)
            lbl = QLabel("修改时间与创建时间采用同一规则同步变化，无需重复配置。")
            lbl.setObjectName("MutedLabel")
            lbl.setWordWrap(True)
            lay.addWidget(lbl)
            return p

        if mode == TrackMode.RELATIVE_LAG:
            p = QWidget()
            f = QFormLayout(p)
            f.setContentsMargins(0, 2, 0, 2)
            f.setVerticalSpacing(7)
            f.setHorizontalSpacing(10)

            lag_row = QHBoxLayout()
            lag_row.setContentsMargins(0, 0, 0, 0)
            lag_row.setSpacing(4)
            self.spin_lag_min = QSpinBox()
            self.spin_lag_min.setRange(0, 10000)
            self.spin_lag_min.setValue(5)
            self.spin_lag_min.setMinimumWidth(52)
            self.spin_lag_max = QSpinBox()
            self.spin_lag_max.setRange(0, 10000)
            self.spin_lag_max.setValue(60)
            self.spin_lag_max.setMinimumWidth(52)
            self.combo_lag_unit = QComboBox()
            self.combo_lag_unit.addItem("秒", 1)
            self.combo_lag_unit.addItem("分钟", 60)
            self.combo_lag_unit.addItem("小时", 3600)
            self.combo_lag_unit.addItem("天", 86400)
            self.combo_lag_unit.setCurrentIndex(1)
            lag_row.addWidget(self.spin_lag_min, 1)
            lag_row.addWidget(QLabel("~"))
            lag_row.addWidget(self.spin_lag_max, 1)
            lag_row.addWidget(self.combo_lag_unit)

            hint = QLabel("在创建时间基础上向后顺延；最小=最大时为固定顺延")
            hint.setObjectName("MutedLabel")
            hint.setWordWrap(True)

            chk_w = QWidget()
            chk_lay = QHBoxLayout(chk_w)
            chk_lay.setContentsMargins(0, 0, 0, 0)
            chk_lay.setSpacing(12)
            self.chk_lag_weekdays = QCheckBox("仅限工作日")
            self.chk_lag_work_hours = QCheckBox("限工作时段")
            chk_lay.addWidget(self.chk_lag_weekdays)
            chk_lay.addWidget(self.chk_lag_work_hours)
            chk_lay.addStretch(1)

            wh_w = QWidget()
            wh_lay = QHBoxLayout(wh_w)
            wh_lay.setContentsMargins(0, 0, 0, 0)
            wh_lay.setSpacing(6)
            self.t_lag_ws = QTimeEdit(QTime(9, 0, 0))
            self.t_lag_ws.setDisplayFormat("HH:mm")
            self.t_lag_ws.setMinimumWidth(64)
            self.t_lag_we = QTimeEdit(QTime(18, 0, 0))
            self.t_lag_we.setDisplayFormat("HH:mm")
            self.t_lag_we.setMinimumWidth(64)
            self.t_lag_ws.setEnabled(False)
            self.t_lag_we.setEnabled(False)
            self.chk_lag_work_hours.toggled.connect(self.t_lag_ws.setEnabled)
            self.chk_lag_work_hours.toggled.connect(self.t_lag_we.setEnabled)
            wh_lay.addWidget(self.t_lag_ws, 1)
            wh_lay.addWidget(QLabel("至"))
            wh_lay.addWidget(self.t_lag_we, 1)

            f.addRow("延后范围", lag_row)
            f.addRow(hint)
            f.addRow(chk_w)
            f.addRow("工作时段", wh_w)
            return p

        if mode == TrackMode.PARTIAL_REPLACE:
            p = QWidget()
            self.f_partial = QFormLayout(p)
            self.f_partial.setContentsMargins(0, 2, 0, 2)
            self.f_partial.setVerticalSpacing(7)
            self.f_partial.setHorizontalSpacing(10)

            self.combo_replace_precision = QComboBox()
            self.combo_replace_precision.setToolTip("仅替换选中的时间高位，其余低位保留各文件原有值")
            self.combo_replace_precision.addItem("仅改年份", ReplacePrecision.YEAR.value)
            self.combo_replace_precision.addItem("改年月", ReplacePrecision.YEAR_MONTH.value)
            self.combo_replace_precision.addItem("改年月日", ReplacePrecision.DATE.value)
            self.combo_replace_precision.addItem("改年月日时", ReplacePrecision.DATE_HOUR.value)
            self.combo_replace_precision.addItem(
                "改年月日时分", ReplacePrecision.DATE_HOUR_MINUTE.value
            )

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

            self.f_partial.addRow("替换精度", self.combo_replace_precision)
            self.f_partial.addRow("目标年份", self.spin_target_year)
            self.f_partial.addRow("目标月份", self.spin_target_month)
            self.f_partial.addRow("目标日期", self.spin_target_day)
            self.f_partial.addRow("目标小时", self.spin_target_hour)
            self.f_partial.addRow("目标分钟", self.spin_target_minute)

            self.lbl_replace_hint = QLabel("")
            self.lbl_replace_hint.setWordWrap(True)
            self.lbl_replace_hint.setObjectName("MutedLabel")
            self.f_partial.addRow(self.lbl_replace_hint)
            return p

        if mode == TrackMode.TIME_SHIFT:
            p = QWidget()
            g = QGridLayout(p)
            g.setContentsMargins(0, 2, 0, 2)
            g.setHorizontalSpacing(8)
            g.setVerticalSpacing(7)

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

            g.addWidget(QLabel("年"), 0, 0)
            g.addWidget(self.spin_shift_years, 0, 1)
            g.addWidget(QLabel("天"), 0, 2)
            g.addWidget(self.spin_shift_days, 0, 3)
            g.addWidget(QLabel("时"), 1, 0)
            g.addWidget(self.spin_shift_hours, 1, 1)
            g.addWidget(QLabel("分"), 1, 2)
            g.addWidget(self.spin_shift_mins, 1, 3)
            g.setColumnStretch(1, 1)
            g.setColumnStretch(3, 1)
            return p

        if mode == TrackMode.FIXED:
            p = QWidget()
            f = QFormLayout(p)
            f.setContentsMargins(0, 2, 0, 2)
            f.setVerticalSpacing(7)
            f.setHorizontalSpacing(10)

            default_qdt = (
                QDateTime(2024, 5, 20, 14, 30, 0)
                if self._is_modified
                else QDateTime(2024, 5, 20, 10, 0, 0)
            )
            self.dt_fixed = QDateTimeEdit(default_qdt)
            self.dt_fixed.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            self.dt_fixed.setCalendarPopup(True)
            self.dt_fixed.setMinimumWidth(140)
            f.addRow("目标时间", self.dt_fixed)
            return p

        if mode == TrackMode.RANDOM_RANGE:
            p = QWidget()
            f = QFormLayout(p)
            f.setContentsMargins(0, 2, 0, 2)
            f.setVerticalSpacing(7)
            f.setHorizontalSpacing(10)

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
            self.t_work_start.setMinimumWidth(64)
            self.t_work_end = QTimeEdit(QTime(18, 0, 0))
            self.t_work_end.setDisplayFormat("HH:mm")
            self.t_work_end.setMinimumWidth(64)
            self.chk_work_hours.toggled.connect(self.t_work_start.setEnabled)
            self.chk_work_hours.toggled.connect(self.t_work_end.setEnabled)
            wh_row.addWidget(self.t_work_start, 1)
            wh_row.addWidget(QLabel("至"))
            wh_row.addWidget(self.t_work_end, 1)

            self.chk_rand_sort_asc = QCheckBox("按文件名递增分配")
            self.chk_rand_sort_asc.setChecked(default_rand_sort_asc)

            f.addRow("起始时间", self.dt_rand_start)
            f.addRow("结束时间", self.dt_rand_end)
            f.addRow(chk_w)
            f.addRow("工作时段", wh_row)
            f.addRow(self.chk_rand_sort_asc)
            return p

        if mode == TrackMode.SEQUENTIAL_STEP:
            p = QWidget()
            f = QFormLayout(p)
            f.setContentsMargins(0, 2, 0, 2)
            f.setVerticalSpacing(7)
            f.setHorizontalSpacing(10)

            self.combo_step_sort = QComboBox()
            self.combo_step_sort.addItem("按文件名自然排序", "name")
            self.combo_step_sort.addItem("按原时间排序", "orig_time")

            self.chk_step_custom_start = QCheckBox("指定起始")
            self.dt_step_start = QDateTimeEdit(
                QDateTime(2024, 5, 20, 10, 0, 0)
                if self._is_modified
                else QDateTime(2024, 5, 20, 9, 0, 0)
            )
            self.dt_step_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            self.dt_step_start.setCalendarPopup(True)
            self.dt_step_start.setMinimumWidth(140)
            self.dt_step_start.setEnabled(False)
            self.chk_step_custom_start.toggled.connect(self.dt_step_start.setEnabled)

            step_row = QHBoxLayout()
            step_row.setContentsMargins(0, 0, 0, 0)
            step_row.setSpacing(4)
            self.spin_step_min = QSpinBox()
            self.spin_step_min.setRange(0, 10000)
            self.spin_step_min.setValue(1)
            self.spin_step_min.setMinimumWidth(52)
            self.spin_step_max = QSpinBox()
            self.spin_step_max.setRange(0, 10000)
            self.spin_step_max.setValue(15)
            self.spin_step_max.setMinimumWidth(52)
            self.combo_step_unit = QComboBox()
            self.combo_step_unit.addItem("秒", 1)
            self.combo_step_unit.addItem("分钟", 60)
            self.combo_step_unit.addItem("小时", 3600)
            self.combo_step_unit.addItem("天", 86400)
            self.combo_step_unit.setCurrentIndex(1)
            step_row.addWidget(self.spin_step_min, 1)
            step_row.addWidget(QLabel("~"))
            step_row.addWidget(self.spin_step_max, 1)
            step_row.addWidget(self.combo_step_unit)

            f.addRow("排序依据", self.combo_step_sort)
            f.addRow(self.chk_step_custom_start, self.dt_step_start)
            f.addRow("顺延步进", step_row)
            return p

        raise ValueError(f"Unsupported TrackMode: {mode}")

    def current_mode(self) -> TrackMode:
        idx = self.mode_group.checkedId()
        if 0 <= idx < len(self._mode_order):
            return self._mode_order[idx]
        return self._mode_order[0]

    def set_mode(self, mode: TrackMode) -> None:
        if mode not in self._mode_to_idx:
            return
        idx = self._mode_to_idx[mode]
        btn = self.mode_group.button(idx)
        if btn is not None:
            btn.setChecked(True)
        self._on_mode_btn_clicked(idx)

    def _on_mode_btn_clicked(self, idx: int) -> None:
        self.mode_stack.setCurrentIndex(idx)
        self._update_jitter_visibility()
        self.updateGeometry()
        self.changed.emit()

    def _update_jitter_visibility(self) -> None:
        self.jitter_box.setVisible(self.current_mode() in self._JITTER_MODES)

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
        self.f_partial.setRowVisible(
            self.spin_target_month,
            prec
            in (
                ReplacePrecision.YEAR_MONTH,
                ReplacePrecision.DATE,
                ReplacePrecision.DATE_HOUR,
                ReplacePrecision.DATE_HOUR_MINUTE,
            ),
        )
        self.f_partial.setRowVisible(
            self.spin_target_day,
            prec
            in (
                ReplacePrecision.DATE,
                ReplacePrecision.DATE_HOUR,
                ReplacePrecision.DATE_HOUR_MINUTE,
            ),
        )
        self.f_partial.setRowVisible(
            self.spin_target_hour,
            prec in (ReplacePrecision.DATE_HOUR, ReplacePrecision.DATE_HOUR_MINUTE),
        )
        self.f_partial.setRowVisible(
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

    def _on_precision_changed(self, _idx: int = 0) -> None:
        self._update_replace_precision_ui()
        self.changed.emit()

    def _on_ym_changed(self, _val: int = 0) -> None:
        self._sync_target_day_range()
        self.changed.emit()

    def build_track_rule(self) -> TrackRule:
        built = self._built_modes

        if TrackMode.PARTIAL_REPLACE in built:
            replace_precision = self._current_replace_precision()
            target_year = self.spin_target_year.value()
            target_month = self.spin_target_month.value()
            target_day = self.spin_target_day.value()
            target_hour = self.spin_target_hour.value()
            target_minute = self.spin_target_minute.value()
        else:
            replace_precision = ReplacePrecision.YEAR
            target_year = 2024
            target_month = 1
            target_day = 1
            target_hour = 9
            target_minute = 0

        if TrackMode.TIME_SHIFT in built:
            shift_years = self.spin_shift_years.value()
            shift_days = self.spin_shift_days.value()
            shift_hours = self.spin_shift_hours.value()
            shift_minutes = self.spin_shift_mins.value()
        else:
            shift_years = 1
            shift_days = 0
            shift_hours = 0
            shift_minutes = 0

        if TrackMode.FIXED in built:
            fixed_dt = _qdt_to_local_dt(self.dt_fixed)
        else:
            fixed_dt = ensure_local_dt(
                datetime(2024, 5, 20, 14, 30, 0)
                if self._is_modified
                else datetime(2024, 5, 20, 10, 0, 0)
            )

        if TrackMode.RANDOM_RANGE in built:
            ws = self.t_work_start.time()
            we = self.t_work_end.time()
            rand_start = _qdt_to_local_dt(self.dt_rand_start)
            rand_end = _qdt_to_local_dt(self.dt_rand_end)
            rand_work_hours_only = self.chk_work_hours.isChecked()
            rand_work_start = time(ws.hour(), ws.minute(), ws.second())
            rand_work_end = time(we.hour(), we.minute(), we.second())
            rand_weekdays_only = self.chk_weekdays.isChecked()
            rand_sort_ascending = self.chk_rand_sort_asc.isChecked()
        else:
            rand_start = ensure_local_dt(datetime(2024, 1, 2, 9, 0, 0))
            rand_end = ensure_local_dt(datetime(2024, 12, 31, 18, 0, 0))
            rand_work_hours_only = True
            rand_work_start = time(9, 0, 0)
            rand_work_end = time(18, 0, 0)
            rand_weekdays_only = True
            rand_sort_ascending = self._default_rand_sort_asc

        if TrackMode.SEQUENTIAL_STEP in built:
            step_unit = int(self.combo_step_unit.currentData() or 60)
            step_min = self.spin_step_min.value() * step_unit
            step_max = max(step_min, self.spin_step_max.value() * step_unit)
            step_sort_by = str(self.combo_step_sort.currentData() or "name")
            step_use_custom_start = self.chk_step_custom_start.isChecked()
            step_custom_start = _qdt_to_local_dt(self.dt_step_start)
        else:
            step_min = 60
            step_max = 900
            step_sort_by = "name"
            step_use_custom_start = False
            step_custom_start = ensure_local_dt(
                datetime(2024, 5, 20, 10, 0, 0)
                if self._is_modified
                else datetime(2024, 5, 20, 9, 0, 0)
            )

        jit_unit = int(self.combo_jitter_unit.currentData() or 60)
        jit_sec = self.spin_jitter_val.value() * jit_unit

        lag_min = 300
        lag_max = 3600
        lag_weekdays = False
        lag_work_hours = False
        lag_ws = time(9, 0, 0)
        lag_we = time(18, 0, 0)
        if self._is_modified and TrackMode.RELATIVE_LAG in built:
            lag_unit = int(self.combo_lag_unit.currentData() or 60)
            lag_min = self.spin_lag_min.value() * lag_unit
            lag_max = max(lag_min, self.spin_lag_max.value() * lag_unit)
            lag_weekdays = self.chk_lag_weekdays.isChecked()
            lag_work_hours = self.chk_lag_work_hours.isChecked()
            qls = self.t_lag_ws.time()
            qle = self.t_lag_we.time()
            lag_ws = time(qls.hour(), qls.minute(), qls.second())
            lag_we = time(qle.hour(), qle.minute(), qle.second())

        return TrackRule(
            mode=self.current_mode(),
            replace_precision=replace_precision,
            target_year=target_year,
            target_month=target_month,
            target_day=target_day,
            target_hour=target_hour,
            target_minute=target_minute,
            shift_years=shift_years,
            shift_days=shift_days,
            shift_hours=shift_hours,
            shift_minutes=shift_minutes,
            fixed_dt=fixed_dt,
            rand_start=rand_start,
            rand_end=rand_end,
            rand_work_hours_only=rand_work_hours_only,
            rand_work_start=rand_work_start,
            rand_work_end=rand_work_end,
            rand_weekdays_only=rand_weekdays_only,
            rand_sort_ascending=rand_sort_ascending,
            step_sort_by=step_sort_by,
            step_use_custom_start=step_use_custom_start,
            step_custom_start=step_custom_start,
            step_min_seconds=step_min,
            step_max_seconds=step_max,
            lag_min_seconds=lag_min,
            lag_max_seconds=lag_max,
            lag_work_hours_only=lag_work_hours,
            lag_work_start=lag_ws,
            lag_work_end=lag_we,
            lag_weekdays_only=lag_weekdays,
            jitter_enabled=self.chk_jitter.isChecked(),
            jitter_seconds=jit_sec,
        )

    def summary_text(self) -> str:
        return self.build_track_rule().format_summary()

    @staticmethod
    def _set_seconds_with_unit(
        seconds: int, spin_min: QSpinBox, spin_max: Optional[QSpinBox], combo_unit: QComboBox, max_seconds: Optional[int] = None
    ) -> None:
        s_lo = max(0, int(seconds))
        s_hi = max(s_lo, int(max_seconds if max_seconds is not None else s_lo))
        unit_idx = 0
        unit_val = 1
        for idx, u in ((3, 86400), (2, 3600), (1, 60), (0, 1)):
            if s_lo % u == 0 and s_hi % u == 0 and (s_hi // u) <= 10000:
                unit_idx = idx
                unit_val = u
                break
        combo_unit.setCurrentIndex(unit_idx)
        spin_min.setValue(min(10000, s_lo // unit_val))
        if spin_max is not None:
            spin_max.setValue(min(10000, s_hi // unit_val))

    def apply_track_rule(self, rule: TrackRule, emit_signal: bool = True) -> None:
        """Populate this editor from a TrackRule (materializing only the target mode page)."""
        mode = rule.mode if rule.mode in self._mode_to_idx else self._default_mode
        self._ensure_mode_page(mode)

        widgets: list[object] = [
            self.mode_group,
            self.chk_jitter,
            self.spin_jitter_val,
            self.combo_jitter_unit,
        ]
        if mode == TrackMode.PARTIAL_REPLACE:
            widgets.extend(
                [
                    self.combo_replace_precision,
                    self.spin_target_year,
                    self.spin_target_month,
                    self.spin_target_day,
                    self.spin_target_hour,
                    self.spin_target_minute,
                ]
            )
        elif mode == TrackMode.TIME_SHIFT:
            widgets.extend(
                [
                    self.spin_shift_years,
                    self.spin_shift_days,
                    self.spin_shift_hours,
                    self.spin_shift_mins,
                ]
            )
        elif mode == TrackMode.FIXED:
            widgets.append(self.dt_fixed)
        elif mode == TrackMode.RANDOM_RANGE:
            widgets.extend(
                [
                    self.dt_rand_start,
                    self.dt_rand_end,
                    self.chk_weekdays,
                    self.chk_work_hours,
                    self.t_work_start,
                    self.t_work_end,
                    self.chk_rand_sort_asc,
                ]
            )
        elif mode == TrackMode.SEQUENTIAL_STEP:
            widgets.extend(
                [
                    self.combo_step_sort,
                    self.chk_step_custom_start,
                    self.dt_step_start,
                    self.spin_step_min,
                    self.spin_step_max,
                    self.combo_step_unit,
                ]
            )
        elif mode == TrackMode.RELATIVE_LAG and self._is_modified:
            widgets.extend(
                [
                    self.spin_lag_min,
                    self.spin_lag_max,
                    self.combo_lag_unit,
                    self.chk_lag_weekdays,
                    self.chk_lag_work_hours,
                    self.t_lag_ws,
                    self.t_lag_we,
                ]
            )

        prev_blocked = [(w, w.blockSignals(True)) for w in widgets]
        try:
            if mode == TrackMode.PARTIAL_REPLACE:
                p_idx = self.combo_replace_precision.findData(rule.replace_precision.value)
                self.combo_replace_precision.setCurrentIndex(max(0, p_idx))
                self.spin_target_year.setValue(rule.target_year)
                self.spin_target_month.setValue(rule.target_month)
                self._sync_target_day_range()
                self.spin_target_day.setValue(min(rule.target_day, self.spin_target_day.maximum()))
                self.spin_target_hour.setValue(rule.target_hour)
                self.spin_target_minute.setValue(rule.target_minute)
            elif mode == TrackMode.TIME_SHIFT:
                self.spin_shift_years.setValue(rule.shift_years)
                self.spin_shift_days.setValue(rule.shift_days)
                self.spin_shift_hours.setValue(rule.shift_hours)
                self.spin_shift_mins.setValue(rule.shift_minutes)
            elif mode == TrackMode.FIXED:
                self.dt_fixed.setDateTime(dt_to_qdt(rule.fixed_dt))
            elif mode == TrackMode.RANDOM_RANGE:
                self.dt_rand_start.setDateTime(dt_to_qdt(rule.rand_start))
                self.dt_rand_end.setDateTime(dt_to_qdt(rule.rand_end))
                self.chk_weekdays.setChecked(rule.rand_weekdays_only)
                self.chk_work_hours.setChecked(rule.rand_work_hours_only)
                ws, we = rule.rand_work_start, rule.rand_work_end
                self.t_work_start.setTime(QTime(ws.hour, ws.minute, ws.second))
                self.t_work_end.setTime(QTime(we.hour, we.minute, we.second))
                self.t_work_start.setEnabled(rule.rand_work_hours_only)
                self.t_work_end.setEnabled(rule.rand_work_hours_only)
                self.chk_rand_sort_asc.setChecked(rule.rand_sort_ascending)
            elif mode == TrackMode.SEQUENTIAL_STEP:
                s_idx = self.combo_step_sort.findData(rule.step_sort_by)
                self.combo_step_sort.setCurrentIndex(max(0, s_idx))
                self.chk_step_custom_start.setChecked(rule.step_use_custom_start)
                self.dt_step_start.setDateTime(dt_to_qdt(rule.step_custom_start))
                self.dt_step_start.setEnabled(rule.step_use_custom_start)
                self._set_seconds_with_unit(
                    rule.step_min_seconds,
                    self.spin_step_min,
                    self.spin_step_max,
                    self.combo_step_unit,
                    rule.step_max_seconds,
                )
            elif mode == TrackMode.RELATIVE_LAG and self._is_modified:
                self._set_seconds_with_unit(
                    rule.lag_min_seconds,
                    self.spin_lag_min,
                    self.spin_lag_max,
                    self.combo_lag_unit,
                    rule.lag_max_seconds,
                )
                self.chk_lag_weekdays.setChecked(rule.lag_weekdays_only)
                self.chk_lag_work_hours.setChecked(rule.lag_work_hours_only)
                ws, we = rule.lag_work_start, rule.lag_work_end
                self.t_lag_ws.setTime(QTime(ws.hour, ws.minute, ws.second))
                self.t_lag_we.setTime(QTime(we.hour, we.minute, we.second))
                self.t_lag_ws.setEnabled(rule.lag_work_hours_only)
                self.t_lag_we.setEnabled(rule.lag_work_hours_only)

            self.chk_jitter.setChecked(rule.jitter_enabled)
            self._set_seconds_with_unit(
                rule.jitter_seconds, self.spin_jitter_val, None, self.combo_jitter_unit
            )
            self.spin_jitter_val.setEnabled(rule.jitter_enabled)
            self.combo_jitter_unit.setEnabled(rule.jitter_enabled)

            idx = self._mode_to_idx[mode]
            btn = self.mode_group.button(idx)
            if btn is not None:
                btn.setChecked(True)
            self.mode_stack.setCurrentIndex(idx)
        finally:
            for w, was in prev_blocked:
                w.blockSignals(was)

        if mode == TrackMode.PARTIAL_REPLACE:
            self._sync_target_day_range()
            self._update_replace_precision_ui()
        self._update_jitter_visibility()
        self.updateGeometry()
        if emit_signal:
            self.changed.emit()

    def reset_to_defaults(self, emit_signal: bool = True) -> None:
        """Reset all built mode parameters and active mode for this track back to initial defaults."""
        built = self._built_modes
        widgets: list[object] = [
            self.mode_group,
            self.chk_jitter,
            self.spin_jitter_val,
            self.combo_jitter_unit,
        ]
        if TrackMode.PARTIAL_REPLACE in built:
            widgets.extend(
                [
                    self.combo_replace_precision,
                    self.spin_target_year,
                    self.spin_target_month,
                    self.spin_target_day,
                    self.spin_target_hour,
                    self.spin_target_minute,
                ]
            )
        if TrackMode.TIME_SHIFT in built:
            widgets.extend(
                [
                    self.spin_shift_years,
                    self.spin_shift_days,
                    self.spin_shift_hours,
                    self.spin_shift_mins,
                ]
            )
        if TrackMode.FIXED in built:
            widgets.append(self.dt_fixed)
        if TrackMode.RANDOM_RANGE in built:
            widgets.extend(
                [
                    self.dt_rand_start,
                    self.dt_rand_end,
                    self.chk_weekdays,
                    self.chk_work_hours,
                    self.t_work_start,
                    self.t_work_end,
                    self.chk_rand_sort_asc,
                ]
            )
        if TrackMode.SEQUENTIAL_STEP in built:
            widgets.extend(
                [
                    self.combo_step_sort,
                    self.chk_step_custom_start,
                    self.dt_step_start,
                    self.spin_step_min,
                    self.spin_step_max,
                    self.combo_step_unit,
                ]
            )
        if self._is_modified and TrackMode.RELATIVE_LAG in built:
            widgets.extend(
                [
                    self.spin_lag_min,
                    self.spin_lag_max,
                    self.combo_lag_unit,
                    self.chk_lag_weekdays,
                    self.chk_lag_work_hours,
                    self.t_lag_ws,
                    self.t_lag_we,
                ]
            )

        prev_blocked = [(w, w.blockSignals(True)) for w in widgets]
        try:
            if TrackMode.PARTIAL_REPLACE in built:
                self.combo_replace_precision.setCurrentIndex(0)
                self.spin_target_year.setValue(2024)
                self.spin_target_month.setValue(1)
                self._sync_target_day_range()
                self.spin_target_day.setValue(1)
                self.spin_target_hour.setValue(9)
                self.spin_target_minute.setValue(0)

            if TrackMode.TIME_SHIFT in built:
                self.spin_shift_years.setValue(1)
                self.spin_shift_days.setValue(0)
                self.spin_shift_hours.setValue(0)
                self.spin_shift_mins.setValue(0)

            if TrackMode.FIXED in built:
                self.dt_fixed.setDateTime(
                    QDateTime(2024, 5, 20, 14, 30, 0)
                    if self._is_modified
                    else QDateTime(2024, 5, 20, 10, 0, 0)
                )

            if TrackMode.RANDOM_RANGE in built:
                self.dt_rand_start.setDateTime(QDateTime(2024, 1, 2, 9, 0, 0))
                self.dt_rand_end.setDateTime(QDateTime(2024, 12, 31, 18, 0, 0))
                self.chk_weekdays.setChecked(True)
                self.chk_work_hours.setChecked(True)
                self.t_work_start.setTime(QTime(9, 0, 0))
                self.t_work_end.setTime(QTime(18, 0, 0))
                self.t_work_start.setEnabled(True)
                self.t_work_end.setEnabled(True)
                self.chk_rand_sort_asc.setChecked(self._default_rand_sort_asc)

            if TrackMode.SEQUENTIAL_STEP in built:
                self.combo_step_sort.setCurrentIndex(0)
                self.chk_step_custom_start.setChecked(False)
                self.dt_step_start.setDateTime(
                    QDateTime(2024, 5, 20, 10, 0, 0)
                    if self._is_modified
                    else QDateTime(2024, 5, 20, 9, 0, 0)
                )
                self.dt_step_start.setEnabled(False)
                self.spin_step_min.setValue(1)
                self.spin_step_max.setValue(15)
                self.combo_step_unit.setCurrentIndex(1)

            self.chk_jitter.setChecked(False)
            self.spin_jitter_val.setValue(5)
            self.spin_jitter_val.setEnabled(False)
            self.combo_jitter_unit.setCurrentIndex(1)
            self.combo_jitter_unit.setEnabled(False)

            if self._is_modified and TrackMode.RELATIVE_LAG in built:
                self.spin_lag_min.setValue(5)
                self.spin_lag_max.setValue(60)
                self.combo_lag_unit.setCurrentIndex(1)
                self.chk_lag_weekdays.setChecked(False)
                self.chk_lag_work_hours.setChecked(False)
                self.t_lag_ws.setTime(QTime(9, 0, 0))
                self.t_lag_we.setTime(QTime(18, 0, 0))
                self.t_lag_ws.setEnabled(False)
                self.t_lag_we.setEnabled(False)

            init_idx = self._mode_to_idx[self._default_mode]
            init_btn = self.mode_group.button(init_idx)
            if init_btn is not None:
                init_btn.setChecked(True)
            self.mode_stack.setCurrentIndex(init_idx)
        finally:
            for w, was in prev_blocked:
                w.blockSignals(was)

        if TrackMode.PARTIAL_REPLACE in built:
            self._sync_target_day_range()
            self._update_replace_precision_ui()
        self._update_jitter_visibility()
        self.updateGeometry()
        if emit_signal:
            self.changed.emit()


class DualTrackRuleEditor(QWidget):
    """Tabbed Created/Modified dual-track rule editor with persistent live summary card."""

    ruleChanged = Signal()

    def __init__(
        self,
        default_created_mode: TrackMode = TrackMode.PARTIAL_REPLACE,
        default_modified_mode: TrackMode = TrackMode.FOLLOW_CREATED,
        default_rand_sort_asc: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # ---- Top Track Switcher ----
        top_track = QFrame()
        top_track.setObjectName("SegTrack")
        tt_lay = QHBoxLayout(top_track)
        tt_lay.setContentsMargins(3, 3, 3, 3)
        tt_lay.setSpacing(3)

        self.track_tab_group = QButtonGroup(self)
        self.track_tab_group.setExclusive(True)
        self.btn_tab_created = QPushButton("创建时间")
        self.btn_tab_created.setObjectName("SegBtn")
        self.btn_tab_created.setCheckable(True)
        self.btn_tab_created.setChecked(True)
        self.btn_tab_created.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_tab_modified = QPushButton("修改时间")
        self.btn_tab_modified.setObjectName("SegBtn")
        self.btn_tab_modified.setCheckable(True)
        self.btn_tab_modified.setCursor(Qt.CursorShape.PointingHandCursor)

        self.track_tab_group.addButton(self.btn_tab_created, 0)
        self.track_tab_group.addButton(self.btn_tab_modified, 1)
        tt_lay.addWidget(self.btn_tab_created, 1)
        tt_lay.addWidget(self.btn_tab_modified, 1)
        root.addWidget(top_track)

        # ---- Persistent Dual-Track Summary Card ----
        summary_card = QFrame()
        summary_card.setObjectName("DualSummaryCard")
        sc_lay = QVBoxLayout(summary_card)
        sc_lay.setContentsMargins(4, 4, 4, 4)
        sc_lay.setSpacing(3)

        self.summary_btn_group = QButtonGroup(self)
        self.summary_btn_group.setExclusive(True)

        self.btn_summary_created = QPushButton("")
        self.btn_summary_created.setObjectName("SummaryRowBtn")
        self.btn_summary_created.setCheckable(True)
        self.btn_summary_created.setChecked(True)
        self.btn_summary_created.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_summary_created.setToolTip("点击切换到创建时间规则配置")

        self.btn_summary_modified = QPushButton("")
        self.btn_summary_modified.setObjectName("SummaryRowBtn")
        self.btn_summary_modified.setCheckable(True)
        self.btn_summary_modified.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_summary_modified.setToolTip("点击切换到修改时间规则配置")

        self.summary_btn_group.addButton(self.btn_summary_created, 0)
        self.summary_btn_group.addButton(self.btn_summary_modified, 1)
        sc_lay.addWidget(self.btn_summary_created)
        sc_lay.addWidget(self.btn_summary_modified)
        root.addWidget(summary_card)

        # ---- Track Stack ----
        self.track_stack = AutoHeightStackedWidget()
        self.created_editor = SingleTrackEditor(
            is_modified=False,
            default_mode=default_created_mode,
            default_rand_sort_asc=default_rand_sort_asc,
        )
        self.modified_editor = SingleTrackEditor(
            is_modified=True,
            default_mode=default_modified_mode,
            default_rand_sort_asc=default_rand_sort_asc,
        )
        self.track_stack.addWidget(self.created_editor)
        self.track_stack.addWidget(self.modified_editor)
        root.addWidget(self.track_stack)

        self.refresh_summary()

        # Wire track tab switches (never emits ruleChanged)
        self.track_tab_group.idClicked.connect(self.set_active_track)
        self.summary_btn_group.idClicked.connect(self.set_active_track)

        # Wire rule content edits
        self.created_editor.changed.connect(self._on_track_rule_edited)
        self.modified_editor.changed.connect(self._on_track_rule_edited)

    def active_track(self) -> int:
        return self.track_stack.currentIndex()

    def set_active_track(self, idx: int) -> None:
        if idx not in (0, 1):
            return
        b1 = self.track_tab_group.button(idx)
        if b1 is not None:
            b1.setChecked(True)
        b2 = self.summary_btn_group.button(idx)
        if b2 is not None:
            b2.setChecked(True)
        self.track_stack.setCurrentIndex(idx)
        self.updateGeometry()

    def _on_track_rule_edited(self) -> None:
        self.refresh_summary()
        self.ruleChanged.emit()

    def refresh_summary(self) -> None:
        c_rule = self.created_editor.build_track_rule()
        m_rule = self.modified_editor.build_track_rule()
        self.btn_summary_created.setText(f"创 · {c_rule.format_summary()}")
        if m_rule.mode == TrackMode.FOLLOW_CREATED:
            m_txt = (
                "保持原样 (同创建)"
                if c_rule.mode == TrackMode.KEEP_ORIGINAL
                else "跟随创建 (同规则)"
            )
        else:
            m_txt = m_rule.format_summary()
        self.btn_summary_modified.setText(f"改 · {m_txt}")

    def build_rules(self) -> tuple[TrackRule, TrackRule]:
        return (
            self.created_editor.build_track_rule(),
            self.modified_editor.build_track_rule(),
        )

    def has_randomness(self) -> bool:
        c_rule, m_rule = self.build_rules()
        return c_rule.has_randomness() or m_rule.has_randomness()

    def apply_rules(
        self,
        created_rule: TrackRule,
        modified_rule: TrackRule,
        emit_signal: bool = True,
    ) -> None:
        """Apply both TrackRules (e.g., from a PresetItem), switch to Created tab, and refresh summary."""
        self.created_editor.apply_track_rule(created_rule, emit_signal=False)
        self.modified_editor.apply_track_rule(modified_rule, emit_signal=False)
        self.set_active_track(0)
        self.refresh_summary()
        if emit_signal:
            self.ruleChanged.emit()

    def reset_to_defaults(self, emit_signal: bool = True) -> None:
        """Reset both tracks to defaults, switch back to Created tab, and refresh summary."""
        self.created_editor.reset_to_defaults(emit_signal=False)
        self.modified_editor.reset_to_defaults(emit_signal=False)
        self.set_active_track(0)
        self.refresh_summary()
        if emit_signal:
            self.ruleChanged.emit()
