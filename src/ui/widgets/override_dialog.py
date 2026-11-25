"""Modal dialog for overriding target created/modified/accessed timestamps on a single file."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from PySide6.QtCore import QDateTime
from PySide6.QtWidgets import (
    QDateTimeEdit,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from src.core.models import TimestampSet, ensure_local_dt


def _dt_to_qdt(dt: datetime) -> QDateTime:
    local = ensure_local_dt(dt)
    return QDateTime(
        local.year,
        local.month,
        local.day,
        local.hour,
        local.minute,
        local.second,
    )


def _qdt_to_dt(qdt: QDateTime) -> datetime:
    d = qdt.date()
    t = qdt.time()
    return ensure_local_dt(
        datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
    )


class OverrideDialog(QDialog):
    """Allows manual timestamp editing or resetting back to rule-computed timestamps."""

    def __init__(
        self,
        filename: str,
        current_target: TimestampSet,
        has_override: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"微调目标时间 - {filename}")
        self.resize(400, 220)
        self.result_override: Optional[TimestampSet] = None
        self.reset_requested = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)

        info = QLabel(f"文件：{filename}（单独指定后将优先于全局规则）")
        info.setWordWrap(True)
        info.setObjectName("MutedLabel")
        layout.addWidget(info)

        form = QFormLayout()
        form.setSpacing(8)

        self.dt_created = QDateTimeEdit(_dt_to_qdt(current_target.created))
        self.dt_created.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_created.setCalendarPopup(True)

        self.dt_modified = QDateTimeEdit(_dt_to_qdt(current_target.modified))
        self.dt_modified.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_modified.setCalendarPopup(True)

        self.dt_accessed = QDateTimeEdit(_dt_to_qdt(current_target.accessed))
        self.dt_accessed.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_accessed.setCalendarPopup(True)

        form.addRow("创建时间", self.dt_created)
        form.addRow("修改时间", self.dt_modified)
        form.addRow("访问时间", self.dt_accessed)
        layout.addLayout(form)

        helper_row = QHBoxLayout()
        sync_btn = QPushButton("修改/访问对齐创建时间")
        sync_btn.clicked.connect(self._sync_to_created)
        helper_row.addWidget(sync_btn)
        helper_row.addStretch(1)
        layout.addLayout(helper_row)

        btn_row = QHBoxLayout()
        if has_override:
            reset_btn = QPushButton("恢复规则计算")
            reset_btn.clicked.connect(self._on_reset)
            btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("应用")
        ok_btn.setObjectName("PrimaryBtn")
        ok_btn.clicked.connect(self._on_accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)

    def _sync_to_created(self) -> None:
        val = self.dt_created.dateTime()
        self.dt_modified.setDateTime(val)
        self.dt_accessed.setDateTime(val)

    def _on_reset(self) -> None:
        self.reset_requested = True
        self.result_override = None
        self.accept()

    def _on_accept(self) -> None:
        ts = TimestampSet(
            created=_qdt_to_dt(self.dt_created.dateTime()),
            modified=_qdt_to_dt(self.dt_modified.dateTime()),
            accessed=_qdt_to_dt(self.dt_accessed.dateTime()),
        )
        self.result_override = ts
        self.accept()
