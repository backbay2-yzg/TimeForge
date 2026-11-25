"""Drag-and-drop file queue table with compact 5-column layout and live preview."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
)

from src.core.models import FileInspection, FilePlanItem, ProcessResult, TimestampSet
from src.ui.widgets.common import CheckableHeaderView, EmptyStateOverlay


def _short_format_label(fmt: str) -> str:
    mapping = {
        "Office OOXML (新版)": "Office",
        "Office OLE2 (旧版)": "Office 旧版",
        "PDF 文档": "PDF",
        "普通文件 / 通用容器": "普通文件",
    }
    return mapping.get(fmt, fmt)


def _format_internal_summary(insp: FileInspection) -> str:
    if insp.internal_created or insp.internal_modified:
        ic_s = insp.internal_created.strftime("%Y-%m-%d %H:%M:%S") if insp.internal_created else "-"
        im_s = insp.internal_modified.strftime("%Y-%m-%d %H:%M:%S") if insp.internal_modified else "-"
        return f"内部元数据：创 {ic_s} / 改 {im_s}"
    return "内部元数据：无内部时间字段"


class _CheckboxDelegate(QStyledItemDelegate):
    """Paints centered blue rounded checkboxes matching CheckableHeaderView."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""

        widget = opt.widget
        style = widget.style() if widget else None
        if style is not None:
            style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, opt, painter, widget)

        state = index.data(Qt.ItemDataRole.CheckStateRole)
        checked = state == Qt.CheckState.Checked or state == Qt.CheckState.Checked.value

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        size = 15
        x = opt.rect.x() + (opt.rect.width() - size) // 2
        y = opt.rect.y() + (opt.rect.height() - size) // 2
        box = QRect(x, y, size, size)

        if checked:
            painter.setBrush(QColor("#2563EB"))
            painter.setPen(QPen(QColor("#2563EB"), 1.2))
            painter.drawRoundedRect(box, 3.0, 3.0)

            pen = QPen(QColor("#FFFFFF"), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath()
            path.moveTo(QPointF(x + 3.4, y + 7.7))
            path.lineTo(QPointF(x + 6.4, y + 10.7))
            path.lineTo(QPointF(x + 11.6, y + 4.4))
            painter.drawPath(path)
        else:
            painter.setBrush(QColor("#FFFFFF"))
            painter.setPen(QPen(QColor("#94A3B8"), 1.2))
            painter.drawRoundedRect(box, 3.0, 3.0)
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        flags = model.flags(index)
        if not (flags & Qt.ItemFlag.ItemIsUserCheckable) or not (flags & Qt.ItemFlag.ItemIsEnabled):
            return False
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if option.rect.contains(event.pos()):
                cur = index.data(Qt.ItemDataRole.CheckStateRole)
                nxt = (
                    Qt.CheckState.Unchecked
                    if (cur == Qt.CheckState.Checked or cur == Qt.CheckState.Checked.value)
                    else Qt.CheckState.Checked
                )
                return model.setData(index, nxt, Qt.ItemDataRole.CheckStateRole)
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select):
            cur = index.data(Qt.ItemDataRole.CheckStateRole)
            nxt = (
                Qt.CheckState.Unchecked
                if (cur == Qt.CheckState.Checked or cur == Qt.CheckState.Checked.value)
                else Qt.CheckState.Checked
            )
            return model.setData(index, nxt, Qt.ItemDataRole.CheckStateRole)
        return False


class DropTableWidget(QTableWidget):
    """Drag-and-drop 5-column file inspection and batch plan table."""

    pathsDropped = Signal(list)
    inspectRequested = Signal(int)
    overrideRequested = Signal(int)
    clearOverrideRequested = Signal(int)
    selectionChangedCustom = Signal()

    COL_CHECK = 0
    COL_NAME = 1
    COL_ORIG = 2
    COL_TARGET = 3
    COL_STATUS = 4

    def __init__(self, parent=None) -> None:
        super().__init__(0, 5, parent)
        self.plan_items: list[FilePlanItem] = []
        self.row_results: dict[str, ProcessResult] = {}
        self._suppress_item_changed = False
        self._last_watch_year = "2023"

        self.check_header = CheckableHeaderView(Qt.Orientation.Horizontal, self)
        self.check_header.checkToggled.connect(self.select_all)
        self.setHorizontalHeader(self.check_header)
        self.setItemDelegateForColumn(self.COL_CHECK, _CheckboxDelegate(self))

        self.setHorizontalHeaderLabels(
            [
                "",
                "文件",
                "原时间",
                "目标时间",
                "检测 / 状态",
            ]
        )
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setShowGrid(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(44)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        self.check_header.setMinimumSectionSize(36)
        self.check_header.setSectionResizeMode(self.COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(self.COL_CHECK, 36)
        self.check_header.setSectionResizeMode(self.COL_NAME, QHeaderView.ResizeMode.Stretch)
        self.check_header.setSectionResizeMode(self.COL_ORIG, QHeaderView.ResizeMode.ResizeToContents)
        self.check_header.setSectionResizeMode(self.COL_TARGET, QHeaderView.ResizeMode.ResizeToContents)
        self.check_header.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeMode.ResizeToContents)

        self.empty_overlay = EmptyStateOverlay(
            self.viewport(),
            "将文件或文件夹拖放到此处",
            "支持 Office、PDF、图片、音视频及普通文件 · 双击行微调 · 右键查详情",
        )
        self.empty_overlay.set_empty(True)

        self.itemChanged.connect(self._on_item_changed)
        self.cellDoubleClicked.connect(self._on_double_click)
        self.customContextMenuRequested.connect(self._on_context_menu)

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

    def add_or_update_inspections(
        self, inspections: list[FileInspection], watch_year: str = "2023"
    ) -> None:
        self._last_watch_year = watch_year
        existing_map = {
            os.path.normcase(str(it.inspection.path)): idx
            for idx, it in enumerate(self.plan_items)
        }
        for insp in inspections:
            key = os.path.normcase(str(insp.path))
            if key in existing_map:
                idx = existing_map[key]
                self.plan_items[idx].inspection = insp
                self.row_results.pop(key, None)
            else:
                self.plan_items.append(FilePlanItem(inspection=insp, selected=True))
                existing_map[key] = len(self.plan_items) - 1
        self.refresh_rows(watch_year=watch_year)

    def _sync_header_check_state(self) -> None:
        total = len(self.plan_items)
        if total == 0:
            self.check_header.set_check_state(Qt.CheckState.Unchecked)
            return
        sel = sum(1 for it in self.plan_items if it.selected)
        if sel == 0:
            self.check_header.set_check_state(Qt.CheckState.Unchecked)
        elif sel == total:
            self.check_header.set_check_state(Qt.CheckState.Checked)
        else:
            self.check_header.set_check_state(Qt.CheckState.PartiallyChecked)

    def refresh_rows(self, watch_year: Optional[str] = None) -> None:
        if watch_year is not None:
            self._last_watch_year = watch_year
        wy = self._last_watch_year

        self._suppress_item_changed = True
        try:
            self.setRowCount(len(self.plan_items))
            for row, item in enumerate(self.plan_items):
                insp = item.inspection

                chk = QTableWidgetItem()
                chk.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                chk.setCheckState(Qt.CheckState.Checked if item.selected else Qt.CheckState.Unchecked)
                self.setItem(row, self.COL_CHECK, chk)

                short_fmt = _short_format_label(insp.detected_format)
                internal_summary = _format_internal_summary(insp)
                name_item = QTableWidgetItem(f"{insp.path.name}\n{insp.path.parent}  ·  {short_fmt}")
                name_item.setToolTip(
                    f"路径：{insp.path}\n识别格式：{insp.detected_format}\n{internal_summary}"
                )
                self.setItem(row, self.COL_NAME, name_item)

                orig_item = QTableWidgetItem(insp.fs_times.format_pair())
                orig_item.setToolTip(
                    f"文件系统时间：\n{insp.fs_times.format_pair()}\n{internal_summary}"
                )
                self.setItem(row, self.COL_ORIG, orig_item)

                eff: Optional[TimestampSet] = item.effective_target
                if eff is not None:
                    t_str = eff.format_pair()
                    if item.manual_override is not None:
                        t_str = "[手动] " + t_str
                    tgt_item = QTableWidgetItem(t_str)
                    if item.manual_override is not None:
                        tgt_item.setForeground(QColor("#1D4ED8"))
                        tgt_item.setToolTip("已手动指定目标时间（双击行微调，右键可清除覆盖）")
                    else:
                        tgt_item.setToolTip("按当前规则计算的目标时间（双击行可单独微调）")
                else:
                    tgt_item = QTableWidgetItem("-")
                self.setItem(row, self.COL_TARGET, tgt_item)

                res = self.row_results.get(os.path.normcase(str(insp.path)))
                if res is None:
                    if insp.error:
                        st_item = QTableWidgetItem("解析异常")
                        st_item.setToolTip(insp.error)
                        st_item.setForeground(QColor("#DC2626"))
                    elif insp.has_warnings:
                        msg = f"含 {wy} ({insp.warning_count})"
                        if insp.revision_dates_count > 0:
                            msg += f"\n批注 {insp.revision_dates_count} 处"
                        st_item = QTableWidgetItem(msg)
                        st_item.setForeground(QColor("#B45309"))
                        st_item.setBackground(QColor("#FEF3C7"))
                        st_item.setToolTip("检测到旧年份痕迹，双击状态列或右键查看全链路详情")
                    else:
                        msg = "正常"
                        if insp.revision_dates_count > 0:
                            msg += f"\n批注 {insp.revision_dates_count} 处"
                        st_item = QTableWidgetItem(msg)
                        st_item.setForeground(QColor("#15803D"))
                        st_item.setToolTip("未发现旧年份残留，双击状态列或右键查看详情")
                elif res.success:
                    if res.post_inspection and res.post_inspection.has_warnings:
                        st_item = QTableWidgetItem(
                            f"已完成\n余 {res.post_inspection.warning_count} 处提示"
                        )
                        st_item.setForeground(QColor("#B45309"))
                    else:
                        st_item = QTableWidgetItem("已完成")
                        st_item.setForeground(QColor("#15803D"))
                    st_item.setToolTip(
                        f"输出路径：{res.dst_path}\n已更新层：{', '.join(res.updated_layers)}"
                    )
                else:
                    st_item = QTableWidgetItem("失败")
                    st_item.setForeground(QColor("#DC2626"))
                    st_item.setToolTip(res.message)
                st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.setItem(row, self.COL_STATUS, st_item)
        finally:
            self._suppress_item_changed = False

        self._sync_header_check_state()
        self.empty_overlay.set_empty(len(self.plan_items) == 0)

    def _on_item_changed(self, table_item: QTableWidgetItem) -> None:
        if self._suppress_item_changed:
            return
        if table_item.column() == self.COL_CHECK:
            row = table_item.row()
            if 0 <= row < len(self.plan_items):
                self.plan_items[row].selected = (
                    table_item.checkState() == Qt.CheckState.Checked
                )
                self._sync_header_check_state()
                self.selectionChangedCustom.emit()

    def _on_double_click(self, row: int, col: int) -> None:
        if 0 <= row < len(self.plan_items):
            if col == self.COL_STATUS:
                self.inspectRequested.emit(row)
            else:
                self.overrideRequested.emit(row)

    def _on_context_menu(self, pos) -> None:
        row = self.rowAt(pos.y())
        if row < 0 or row >= len(self.plan_items):
            return
        item = self.plan_items[row]
        menu = QMenu(self)
        act_inspect = menu.addAction("查看全链路时间详情")
        act_override = menu.addAction("手动微调此文件时间")
        act_clear_ov = None
        if item.manual_override is not None:
            act_clear_ov = menu.addAction("清除手动覆盖（恢复规则计算）")
        menu.addSeparator()
        act_reveal = menu.addAction("在资源管理器中定位")
        act_remove = menu.addAction("从列表移除")

        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_inspect:
            self.inspectRequested.emit(row)
        elif chosen == act_override:
            self.overrideRequested.emit(row)
        elif act_clear_ov is not None and chosen == act_clear_ov:
            self.clearOverrideRequested.emit(row)
        elif chosen == act_reveal:
            try:
                subprocess.Popen(["explorer", "/select,", str(item.inspection.path)])
            except Exception:
                pass
        elif chosen == act_remove:
            self.plan_items.pop(row)
            self.refresh_rows()
            self.selectionChangedCustom.emit()

    def select_all(self, checked: bool) -> None:
        for it in self.plan_items:
            it.selected = checked
        self.refresh_rows()
        self.selectionChangedCustom.emit()

    def clear_all(self) -> None:
        self.plan_items.clear()
        self.row_results.clear()
        self.setRowCount(0)
        self._sync_header_check_state()
        self.empty_overlay.set_empty(True)
        self.selectionChangedCustom.emit()
