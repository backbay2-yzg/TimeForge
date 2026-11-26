"""Compact dual-track rule configuration, output strategy, and collapsible advanced options panel."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from src.core.models import (
    AccessedPolicy,
    ProcessOptions,
    SpreadConfig,
    SpreadMode,
    TimeRule,
    TrackMode,
)
from src.ui.widgets.common import CollapsibleSection, h_divider
from src.ui.widgets.dual_rule_editor import DualTrackRuleEditor

_h_divider = h_divider


class RulePanel(QScrollArea):
    """Right-hand configuration panel with dual-track rules and collapsible advanced options."""

    ruleChanged = Signal()
    rerollRequested = Signal()
    rulesReset = Signal()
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

        # ---- Section 0: Rule Presets Bar ----
        preset_row = QHBoxLayout()
        preset_row.setContentsMargins(0, 0, 0, 0)
        preset_row.setSpacing(6)
        self._presets: list = []
        self.combo_preset = QComboBox()
        self.combo_preset.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.combo_preset.setMinimumContentsLength(10)
        self.combo_preset.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.combo_preset.setToolTip("选择内置或已保存的规则预设")
        self.btn_save_preset = QPushButton("保存预设")
        self.btn_save_preset.setObjectName("GhostBtn")
        self.btn_save_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save_preset.setToolTip("将当前双轨时间规则保存为自定义预设")
        self.btn_save_preset.clicked.connect(self._save_current_preset)
        self.btn_delete_preset = QPushButton("删除")
        self.btn_delete_preset.setObjectName("GhostMutedBtn")
        self.btn_delete_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_delete_preset.setToolTip("删除当前选中的自定义预设")
        self.btn_delete_preset.setEnabled(False)
        self.btn_delete_preset.clicked.connect(self._delete_selected_preset)
        preset_row.addWidget(self.combo_preset, 1)
        preset_row.addWidget(self.btn_save_preset)
        preset_row.addWidget(self.btn_delete_preset)
        root.addLayout(preset_row)

        # ---- Section 1: Dual-Track Timestamp Rule ----
        rule_hdr = QHBoxLayout()
        rule_hdr.setContentsMargins(0, 0, 0, 0)
        rule_hdr.setSpacing(4)
        title1 = QLabel("时间规则")
        title1.setObjectName("SectionTitle")
        self.btn_reroll = QPushButton("重新随机")
        self.btn_reroll.setObjectName("GhostBtn")
        self.btn_reroll.setToolTip("按当前随机或顺延区间规则重新生成目标时间")
        self.btn_reroll.setVisible(False)
        self.btn_reroll.clicked.connect(self.rerollRequested.emit)
        self.btn_reset_rules = QPushButton("重置")
        self.btn_reset_rules.setObjectName("GhostMutedBtn")
        self.btn_reset_rules.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_rules.setToolTip("将创建时间与修改时间规则及所有模式参数恢复默认")
        self.btn_reset_rules.clicked.connect(self.reset_rules)
        rule_hdr.addWidget(title1)
        rule_hdr.addStretch(1)
        rule_hdr.addWidget(self.btn_reroll)
        rule_hdr.addWidget(self.btn_reset_rules)
        root.addLayout(rule_hdr)

        self.dual_editor = DualTrackRuleEditor(
            default_created_mode=TrackMode.PARTIAL_REPLACE,
            default_modified_mode=TrackMode.FOLLOW_CREATED,
            default_rand_sort_asc=False,
        )
        root.addWidget(self.dual_editor)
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

        # Subgroup A: Anti-Collision & Duration
        lbl_sub_spread = QLabel("防雷同与耗时")
        lbl_sub_spread.setObjectName("SubSectionTitle")
        adv_lay.addWidget(lbl_sub_spread)

        self.chk_auto_edit_gap = QCheckBox("跟随时创=改自动生成耗时")
        self.chk_auto_edit_gap.setToolTip(
            "修改时间设为「跟随创建」且创建时间=修改时间时，自动添加合理的编辑时长差"
        )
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
        eg_row.addWidget(self.spin_edit_gap_min, 1)
        eg_row.addWidget(QLabel("~"))
        eg_row.addWidget(self.spin_edit_gap_max, 1)
        eg_row.addWidget(QLabel("分"))
        adv_lay.addLayout(eg_row)

        self.chk_realistic_folder = QCheckBox("文件夹自然错开")
        self.chk_realistic_folder.setToolTip("目录创建时间比内部最早文件早 5~60 秒，修改时间晚 0~30 秒")
        self.chk_realistic_folder.setChecked(True)
        self.chk_avoid_dup = QCheckBox("自动去重防撞秒")
        self.chk_avoid_dup.setToolTip("确保同批随机/顺延/抖动文件的时间戳精确到秒互不重复")
        self.chk_avoid_dup.setChecked(True)
        adv_lay.addWidget(self.chk_realistic_folder)
        adv_lay.addWidget(self.chk_avoid_dup)

        adv_lay.addWidget(_h_divider())

        # Subgroup B: Baseline, Constraint & Detection
        lbl_sub_base = QLabel("基准、约束与检测")
        lbl_sub_base.setObjectName("SubSectionTitle")
        adv_lay.addWidget(lbl_sub_base)

        self.chk_smart_baseline = QCheckBox("智能对齐时间基准")
        self.chk_smart_baseline.setChecked(True)
        self.chk_smart_baseline.setToolTip(
            "当文件因复制或下载导致文件系统创建时间晚于修改时间时，自动以内部元时间或修改时间为基准进行局部替换/平移。"
        )
        self.chk_enforce_order = QCheckBox("智能顺位约束 (创建 ≤ 修改 ≤ 访问)")
        self.chk_enforce_order.setChecked(True)
        self.chk_enforce_order.setToolTip(
            "修改时间随机范围与创建重叠时自动在创建之后采样，并防止修改早于创建；取消勾选则严格独立执行。"
        )
        adv_lay.addWidget(self.chk_smart_baseline)
        adv_lay.addWidget(self.chk_enforce_order)

        acc_row = QHBoxLayout()
        acc_row.setSpacing(8)
        acc_row.addWidget(QLabel("访问时间"))
        self.combo_accessed_policy = QComboBox()
        self.combo_accessed_policy.addItem("跟随修改时间", AccessedPolicy.FOLLOW_MODIFIED.value)
        self.combo_accessed_policy.addItem("保持原样", AccessedPolicy.KEEP_ORIGINAL.value)
        acc_row.addWidget(self.combo_accessed_policy, 1)
        adv_lay.addLayout(acc_row)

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

        self._reload_presets()
        self.combo_preset.currentIndexChanged.connect(self._on_preset_selected)
        self._sync_ui_from_rules()

        # Wire signals
        self.dual_editor.ruleChanged.connect(self._emit_rule_changed)
        self.radio_out_dir.toggled.connect(self._sync_output_controls)
        self.radio_in_place.toggled.connect(self._sync_output_controls)

        for widget in (self.spin_edit_gap_min, self.spin_edit_gap_max):
            widget.valueChanged.connect(lambda *_: self._emit_rule_changed())
        self.combo_accessed_policy.currentIndexChanged.connect(
            lambda *_: self._emit_rule_changed()
        )
        for chk in (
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

    def _reload_presets(self, select_name: Optional[str] = None) -> None:
        was = self.combo_preset.blockSignals(True)
        try:
            self.combo_preset.clear()
            self.combo_preset.addItem("选择预设...", None)
            try:
                from src.core.presets import load_all_presets

                self._presets = list(load_all_presets())
            except Exception:
                self._presets = []
            selected_idx = 0
            for idx, item in enumerate(self._presets, start=1):
                tag = "[内置] " if getattr(item, "builtin", False) else "[自定义] "
                self.combo_preset.addItem(f"{tag}{item.name}", item.name)
                if getattr(item, "description", ""):
                    self.combo_preset.setItemData(
                        idx, item.description, Qt.ItemDataRole.ToolTipRole
                    )
                if select_name and item.name == select_name:
                    selected_idx = idx
            self.combo_preset.setCurrentIndex(selected_idx)
        finally:
            self.combo_preset.blockSignals(was)
        self._sync_preset_delete_btn()

    def _current_preset_item(self):
        name = self.combo_preset.currentData()
        if not name:
            return None
        for item in self._presets:
            if item.name == name:
                return item
        return None

    def _sync_preset_delete_btn(self) -> None:
        item = self._current_preset_item()
        self.btn_delete_preset.setEnabled(item is not None and not getattr(item, "builtin", True))

    def _on_preset_selected(self, _idx: int) -> None:
        self._sync_preset_delete_btn()
        item = self._current_preset_item()
        if item is not None:
            self.apply_preset(item)

    def apply_preset(self, preset) -> None:
        """Apply a PresetItem cleanly into dual_editor and auto_edit_gap."""
        self.dual_editor.apply_rules(
            preset.created_rule,
            preset.modified_rule,
            emit_signal=False,
        )
        was = self.chk_auto_edit_gap.blockSignals(True)
        try:
            self.chk_auto_edit_gap.setChecked(bool(getattr(preset, "auto_edit_gap", False)))
        finally:
            self.chk_auto_edit_gap.blockSignals(was)
        self._sync_ui_from_rules()
        self.ruleChanged.emit()

    def _save_current_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "保存规则预设", "请输入预设名称：")
        if not ok:
            return
        name = name.strip()
        if not name:
            QMessageBox.information(self, "提示", "预设名称不能为空。")
            return
        try:
            from src.core.presets import save_user_preset

            c_rule, m_rule = self.dual_editor.build_rules()
            save_user_preset(
                name=name,
                created_rule=c_rule,
                modified_rule=m_rule,
                description=f"创: {c_rule.format_summary()} | 改: {m_rule.format_summary()}",
                auto_edit_gap=self.chk_auto_edit_gap.isChecked(),
            )
            self._reload_presets(select_name=name)
        except Exception as exc:
            QMessageBox.warning(self, "保存预设失败", str(exc))

    def _delete_selected_preset(self) -> None:
        item = self._current_preset_item()
        if item is None or getattr(item, "builtin", True):
            return
        ans = QMessageBox.question(
            self,
            "删除预设",
            f"确定删除自定义预设“{item.name}”吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            from src.core.presets import delete_user_preset

            delete_user_preset(item.name)
            self._reload_presets()
        except Exception as exc:
            QMessageBox.warning(self, "删除预设失败", str(exc))

    def _on_watch_year_changed(self, text: str) -> None:
        self._update_advanced_summary()
        self.watchYearChanged.emit(text.strip())

    def _sync_ui_from_rules(self) -> None:
        c_rule, m_rule = self.dual_editor.build_rules()
        self._sync_auto_gap_controls(c_rule, m_rule)
        self._update_reroll_visibility(c_rule, m_rule)
        self._update_advanced_summary(c_rule, m_rule)

    def _emit_rule_changed(self) -> None:
        self._sync_ui_from_rules()
        self.ruleChanged.emit()

    def _sync_auto_gap_controls(self, c_rule=None, m_rule=None) -> None:
        if c_rule is None or m_rule is None:
            c_rule, m_rule = self.dual_editor.build_rules()
        follow_active = (
            m_rule.mode == TrackMode.FOLLOW_CREATED
            and c_rule.mode != TrackMode.KEEP_ORIGINAL
        )
        self.chk_auto_edit_gap.setEnabled(follow_active)
        gap_spins_on = follow_active and self.chk_auto_edit_gap.isChecked()
        self.spin_edit_gap_min.setEnabled(gap_spins_on)
        self.spin_edit_gap_max.setEnabled(gap_spins_on)

    def _update_reroll_visibility(self, c_rule=None, m_rule=None) -> None:
        if c_rule is None or m_rule is None:
            c_rule, m_rule = self.dual_editor.build_rules()
        auto_gap_rand = (
            m_rule.mode == TrackMode.FOLLOW_CREATED
            and c_rule.mode != TrackMode.KEEP_ORIGINAL
            and self.chk_auto_edit_gap.isChecked()
        )
        can_reroll = c_rule.has_randomness() or m_rule.has_randomness() or auto_gap_rand
        self.btn_reroll.setVisible(can_reroll)

    def _update_advanced_summary(self, c_rule=None, m_rule=None) -> None:
        parts: list[str] = []
        if c_rule is None or m_rule is None:
            c_rule, m_rule = self.dual_editor.build_rules()
        if (
            m_rule.mode == TrackMode.FOLLOW_CREATED
            and c_rule.mode != TrackMode.KEEP_ORIGINAL
            and self.chk_auto_edit_gap.isChecked()
        ):
            parts.append("创=改耗时")
        if self.combo_accessed_policy.currentData() == AccessedPolicy.KEEP_ORIGINAL.value:
            parts.append("访问原样")
        if not self.chk_enforce_order.isChecked():
            parts.append("未约束先后")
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
        c_rule, m_rule = self.dual_editor.build_rules()

        gap_min = self.spin_edit_gap_min.value() * 60
        gap_max = max(gap_min, self.spin_edit_gap_max.value() * 60)

        spread = SpreadConfig(
            spread_mode=SpreadMode.NONE,
            avoid_duplicate_seconds=self.chk_avoid_dup.isChecked(),
            auto_edit_gap=self.chk_auto_edit_gap.isChecked(),
            edit_gap_min_seconds=gap_min,
            edit_gap_max_seconds=gap_max,
            realistic_folder_times=self.chk_realistic_folder.isChecked(),
        )

        acc_val = str(
            self.combo_accessed_policy.currentData()
            or AccessedPolicy.FOLLOW_MODIFIED.value
        )

        return TimeRule(
            smart_baseline=self.chk_smart_baseline.isChecked(),
            enforce_order=self.chk_enforce_order.isChecked(),
            old_year_watch=self.edit_watch_year.text().strip(),
            spread=spread,
            created_rule=c_rule,
            modified_rule=m_rule,
            accessed_policy=AccessedPolicy(acc_val),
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

    def reset_rules(self) -> None:
        """Reset dual-track timestamp rules back to initial defaults without touching output/advanced options."""
        self.dual_editor.reset_to_defaults(emit_signal=False)
        was = self.combo_preset.blockSignals(True)
        try:
            self.combo_preset.setCurrentIndex(0)
        finally:
            self.combo_preset.blockSignals(was)
        self._sync_preset_delete_btn()
        self._sync_ui_from_rules()
        self.ruleChanged.emit()
        self.rulesReset.emit()

    def reset_all(self, suggested_out_dir: Optional[Path] = None) -> None:
        """Reset rules, output policy, and advanced options to initial defaults."""
        self.dual_editor.reset_to_defaults(emit_signal=False)
        widgets: list[object] = [
            self.radio_out_dir,
            self.radio_in_place,
            self.edit_out_dir,
            self.chk_preserve_tree,
            self.chk_backup,
            self.chk_auto_edit_gap,
            self.spin_edit_gap_min,
            self.spin_edit_gap_max,
            self.chk_realistic_folder,
            self.chk_avoid_dup,
            self.chk_smart_baseline,
            self.chk_enforce_order,
            self.combo_accessed_policy,
            self.edit_watch_year,
            self.chk_ooxml_zip,
            self.chk_pdf_clean,
            self.chk_sync_dirs,
            self.chk_shift_revisions,
        ]
        prev_blocked = [(w, w.blockSignals(True)) for w in widgets]
        try:
            self.radio_out_dir.setChecked(True)
            self.edit_out_dir.setText(str(suggested_out_dir) if suggested_out_dir else "")
            self.chk_preserve_tree.setChecked(True)
            self.chk_backup.setChecked(True)
            self.chk_auto_edit_gap.setChecked(False)
            self.spin_edit_gap_min.setValue(1)
            self.spin_edit_gap_max.setValue(30)
            self.chk_realistic_folder.setChecked(True)
            self.chk_avoid_dup.setChecked(True)
            self.chk_smart_baseline.setChecked(True)
            self.chk_enforce_order.setChecked(True)
            self.combo_accessed_policy.setCurrentIndex(0)
            self.edit_watch_year.setText("2023")
            self.chk_ooxml_zip.setChecked(True)
            self.chk_pdf_clean.setChecked(True)
            self.chk_sync_dirs.setChecked(True)
            self.chk_shift_revisions.setChecked(False)
        finally:
            for w, was in prev_blocked:
                w.blockSignals(was)

        self.advanced_section.set_expanded(False)
        self._sync_output_controls()
        was = self.combo_preset.blockSignals(True)
        try:
            self.combo_preset.setCurrentIndex(0)
        finally:
            self.combo_preset.blockSignals(was)
        self._sync_preset_delete_btn()
        self._sync_ui_from_rules()
        self.watchYearChanged.emit("2023")
        self.ruleChanged.emit()
