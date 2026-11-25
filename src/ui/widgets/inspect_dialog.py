"""Modal dialog showing full multi-layer timestamp inspection and residual old-year traces."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from src.core.models import FileInspection


class InspectDialog(QDialog):
    """Detailed full-chain timestamp inspection modal."""

    def __init__(self, inspection: FileInspection, watch_year: str = "2023", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"全链路时间检测详情 - {inspection.path.name}")
        self.resize(840, 500)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        header = QLabel(f"路径：{inspection.path}")
        header.setWordWrap(True)
        header.setObjectName("SectionTitle")
        layout.addWidget(header)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        fmt_lbl = QLabel(f"识别格式：{inspection.detected_format}")
        fmt_lbl.setObjectName("BadgeInfo")
        meta_row.addWidget(fmt_lbl)

        if inspection.has_warnings:
            warn_lbl = QLabel(f"含旧年份（{watch_year}）{inspection.warning_count} 处")
            warn_lbl.setObjectName("BadgeWarn")
            meta_row.addWidget(warn_lbl)
        else:
            ok_lbl = QLabel("无旧年份残留")
            ok_lbl.setObjectName("BadgeSuccess")
            meta_row.addWidget(ok_lbl)

        if inspection.revision_dates_count > 0:
            rev_lbl = QLabel(f"正文批注/修订 {inspection.revision_dates_count} 处")
            rev_lbl.setObjectName("BadgeNeutral")
            meta_row.addWidget(rev_lbl)

        meta_row.addStretch(1)
        layout.addLayout(meta_row)

        if inspection.error:
            err_lbl = QLabel(f"解析提示：{inspection.error}")
            err_lbl.setStyleSheet("color: #DC2626;")
            layout.addWidget(err_lbl)

        table = QTableWidget(len(inspection.findings), 5)
        table.setHorizontalHeaderLabels(["层级", "字段名称", "原始值", "本地解析时间", "检测状态"])
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(32)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.setStyleSheet("QTableWidget { border: 1px solid #E2E8F0; border-radius: 6px; }")

        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)

        for row, f in enumerate(inspection.findings):
            table.setItem(row, 0, QTableWidgetItem(f.layer))
            table.setItem(row, 1, QTableWidgetItem(f.field))
            table.setItem(row, 2, QTableWidgetItem(f.raw_value))
            dt_str = f.parsed_dt.strftime("%Y-%m-%d %H:%M:%S") if f.parsed_dt else "-"
            table.setItem(row, 3, QTableWidgetItem(dt_str))

            if f.severity == "warning":
                st_item = QTableWidgetItem(f"含 {watch_year}")
                st_item.setForeground(QColor("#B45309"))
                st_item.setBackground(QColor("#FEF3C7"))
            elif f.severity == "ok":
                st_item = QTableWidgetItem("正常")
                st_item.setForeground(QColor("#15803D"))
            else:
                st_item = QTableWidgetItem("信息")
                st_item.setForeground(QColor("#64748B"))
            st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            table.setItem(row, 4, st_item)

        layout.addWidget(table, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("PrimaryBtn")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
