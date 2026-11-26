"""Modal dialog for overriding target created/modified/accessed timestamps on a single file."""

from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import (
    QDateTimeEdit,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from src.core.models import TimestampSet
from src.ui.widgets.common import dt_to_qdt, qdt_to_local_dt

# Backward-compatible aliases
_dt_to_qdt = dt_to_qdt
_qdt_to_dt = qdt_to_local_dt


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
        self.resize(430, 260)
        self.result_override: Optional[TimestampSet] = None
        self.reset_requested = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        info = QLabel(f"文件：{filename}（单独指定后将优先于全局规则）")
        info.setWordWrap(True)
        info.setObjectName("MutedLabel")
        layout.addWidget(info)

        form = QFormLayout()
        form.setSpacing(8)

        self.dt_created = QDateTimeEdit(dt_to_qdt(current_target.created))
        self.dt_created.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_created.setCalendarPopup(True)

        self.dt_modified = QDateTimeEdit(dt_to_qdt(current_target.modified))
        self.dt_modified.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_modified.setCalendarPopup(True)

        self.dt_accessed = QDateTimeEdit(dt_to_qdt(current_target.accessed))
        self.dt_accessed.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_accessed.setCalendarPopup(True)

        form.addRow("创建时间", self.dt_created)
        form.addRow("修改时间", self.dt_modified)
        form.addRow("访问时间", self.dt_accessed)
        layout.addLayout(form)

        # Inline order-inversion warning banner
        self.lbl_order_warn = QLabel("")
        self.lbl_order_warn.setObjectName("BadgeWarn")
        self.lbl_order_warn.setWordWrap(True)
        self.lbl_order_warn.setVisible(False)
        layout.addWidget(self.lbl_order_warn)

        helper_row = QHBoxLayout()
        helper_row.setSpacing(8)
        sync_btn = QPushButton("修改/访问对齐创建时间")
        sync_btn.clicked.connect(self._sync_to_created)
        self.btn_auto_align = QPushButton("自动对齐顺序")
        self.btn_auto_align.setToolTip("确保 创建时间 ≤ 修改时间 ≤ 访问时间")
        self.btn_auto_align.setVisible(False)
        self.btn_auto_align.clicked.connect(self._auto_align_order)
        helper_row.addWidget(sync_btn)
        helper_row.addWidget(self.btn_auto_align)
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

        for w in (self.dt_created, self.dt_modified, self.dt_accessed):
            w.dateTimeChanged.connect(lambda *_: self._check_order_warning())
        self._check_order_warning()

    def _check_order_warning(self) -> None:
        c = qdt_to_local_dt(self.dt_created)
        m = qdt_to_local_dt(self.dt_modified)
        a = qdt_to_local_dt(self.dt_accessed)
        issues: list[str] = []
        if c > m:
            issues.append("创建时间晚于修改时间")
        if m > a:
            issues.append("修改时间晚于访问时间")
        if issues:
            self.lbl_order_warn.setText(
                f"时间顺序提示：{'，'.join(issues)}。可点击「自动对齐顺序」修正，或直接应用。"
            )
            self.lbl_order_warn.setVisible(True)
            self.btn_auto_align.setVisible(True)
        else:
            self.lbl_order_warn.setVisible(False)
            self.btn_auto_align.setVisible(False)

    def _auto_align_order(self) -> None:
        c_q = self.dt_created.dateTime()
        m_q = self.dt_modified.dateTime()
        a_q = self.dt_accessed.dateTime()
        if m_q < c_q:
            m_q = c_q
            self.dt_modified.setDateTime(m_q)
        if a_q < m_q:
            self.dt_accessed.setDateTime(m_q)
        self._check_order_warning()

    def _sync_to_created(self) -> None:
        val = self.dt_created.dateTime()
        self.dt_modified.setDateTime(val)
        self.dt_accessed.setDateTime(val)
        self._check_order_warning()

    def _on_reset(self) -> None:
        self.reset_requested = True
        self.result_override = None
        self.accept()

    def _on_accept(self) -> None:
        ts = TimestampSet(
            created=qdt_to_local_dt(self.dt_created),
            modified=qdt_to_local_dt(self.dt_modified),
            accessed=qdt_to_local_dt(self.dt_accessed),
        )
        self.result_override = ts
        self.accept()
