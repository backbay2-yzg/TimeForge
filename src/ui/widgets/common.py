"""Reusable lightweight UI primitives for TimeForge's clean desktop layout."""

from __future__ import annotations

import html
import os
from datetime import datetime
from typing import Callable, Optional

from PySide6.QtCore import QDateTime, QEvent, QObject, QPointF, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.core.models import ensure_local_dt


def is_test_or_offscreen_env() -> bool:
    """Return True when running under pytest or Qt offscreen mode."""
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
    )


def h_divider() -> QFrame:
    """Create a 1px horizontal divider frame styled by theme.py."""
    line = QFrame()
    line.setObjectName("HDivider")
    line.setFrameShape(QFrame.Shape.NoFrame)
    line.setFixedHeight(1)
    return line


def dt_to_qdt(dt: datetime) -> QDateTime:
    """Convert a Python datetime to a local QDateTime."""
    local = ensure_local_dt(dt)
    return QDateTime(
        local.year,
        local.month,
        local.day,
        local.hour,
        local.minute,
        local.second,
    )


def qdt_to_local_dt(qdt_or_widget) -> datetime:
    """Convert a QDateTime or QDateTimeEdit widget to a timezone-aware local datetime."""
    qd = qdt_or_widget.dateTime() if hasattr(qdt_or_widget, "dateTime") else qdt_or_widget
    d, t = qd.date(), qd.time()
    return ensure_local_dt(
        datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
    )


def format_bytes(size: int) -> str:
    """Format a byte count into a human-readable string (B/KB/MB/GB)."""
    val = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{size} B"


class AutoHeightStackedWidget(QWidget):
    """Stacked container that collapses hidden pages so its size tightly tracks the active page."""

    currentChanged = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._pages: list[Optional[QWidget]] = []
        self._factories: list[Optional[Callable[[], QWidget]]] = []
        self._current_index = -1
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def addWidget(self, widget: QWidget) -> int:
        idx = len(self._pages)
        self._pages.append(widget)
        self._factories.append(None)
        self._layout.addWidget(widget)
        if self._current_index == -1:
            self._current_index = 0
            widget.setVisible(True)
        else:
            widget.setVisible(False)
        self.updateGeometry()
        return idx

    def addLazyWidget(self, factory: Callable[[], QWidget]) -> int:
        """Register a deferred page factory materialized on first access or activation."""
        idx = len(self._pages)
        self._pages.append(None)
        self._factories.append(factory)
        if self._current_index == -1:
            self._current_index = 0
            self._materialize(0)
        return idx

    def _materialize(self, index: int) -> Optional[QWidget]:
        if index < 0 or index >= len(self._pages):
            return None
        page = self._pages[index]
        if page is None:
            factory = self._factories[index]
            if factory is not None:
                self._factories[index] = None
                page = factory()
                self._pages[index] = page
                self._layout.addWidget(page)
                page.setVisible(index == self._current_index)
                self.updateGeometry()
        return page

    def count(self) -> int:
        return len(self._pages)

    def currentIndex(self) -> int:
        return self._current_index

    def currentWidget(self) -> Optional[QWidget]:
        if 0 <= self._current_index < len(self._pages):
            return self._materialize(self._current_index)
        return None

    def widget(self, index: int) -> Optional[QWidget]:
        if 0 <= index < len(self._pages):
            return self._materialize(index)
        return None

    def setCurrentIndex(self, index: int) -> None:
        if index < 0 or index >= len(self._pages) or index == self._current_index:
            return
        self._current_index = index
        self._materialize(index)
        for idx, page in enumerate(self._pages):
            if page is not None:
                page.setVisible(idx == index)
        self.updateGeometry()
        self.currentChanged.emit(index)

    def sizeHint(self) -> QSize:
        cw = self.currentWidget()
        if cw is not None:
            hint = cw.sizeHint()
            if hint.isValid():
                return hint
        return super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        cw = self.currentWidget()
        if cw is not None:
            hint = cw.minimumSizeHint()
            if hint.isValid():
                return hint
        return super().minimumSizeHint()


class CollapsibleSection(QWidget):
    """Compact accordion section with right-aligned summary text."""

    toggled = Signal(bool)

    def __init__(self, title: str = "高级选项", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._title = title
        self._expanded = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.toggle_btn = QPushButton()
        self.toggle_btn.setObjectName("CollapseToggle")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(False)
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)

        btn_lay = QHBoxLayout(self.toggle_btn)
        btn_lay.setContentsMargins(8, 6, 8, 6)
        btn_lay.setSpacing(8)

        self._title_label = QLabel(f"▸  {self._title}")
        self._title_label.setObjectName("CollapseTitle")
        self._title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.summary_label = QLabel("")
        self.summary_label.setObjectName("MutedLabel")
        self.summary_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.summary_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        btn_lay.addWidget(self._title_label)
        btn_lay.addWidget(self.summary_label, 1)
        self.toggle_btn.toggled.connect(self.set_expanded)
        root.addWidget(self.toggle_btn)

        self.content_widget = QFrame()
        self.content_widget.setObjectName("CollapseBody")
        self._content_layout = QVBoxLayout(self.content_widget)
        self._content_layout.setContentsMargins(6, 4, 2, 4)
        self._content_layout.setSpacing(8)
        self.content_widget.setVisible(False)
        root.addWidget(self.content_widget)

    def content_layout(self) -> QVBoxLayout:
        return self._content_layout

    def is_expanded(self) -> bool:
        return self._expanded

    def set_summary(self, text: str) -> None:
        self.summary_label.setText(text)

    def set_expanded(self, expanded: bool) -> None:
        expanded = bool(expanded)
        if self._expanded == expanded and self.content_widget.isVisible() == expanded:
            return
        self._expanded = expanded
        was_blocked = self.toggle_btn.blockSignals(True)
        try:
            self.toggle_btn.setChecked(expanded)
        finally:
            self.toggle_btn.blockSignals(was_blocked)
        arrow = "▾" if expanded else "▸"
        self._title_label.setText(f"{arrow}  {self._title}")
        self.content_widget.setVisible(expanded)
        self.updateGeometry()
        self.toggled.emit(expanded)


class _ViewportResizeFilter(QObject):
    """Keeps an EmptyStateOverlay stretched over its host viewport."""

    def __init__(self, overlay: QWidget, viewport: QWidget) -> None:
        super().__init__(overlay)
        self._overlay = overlay
        self._viewport = viewport

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._viewport and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._overlay.setGeometry(self._viewport.rect())
        return False


class EmptyStateOverlay(QLabel):
    """Mouse-transparent centered empty-state prompt layered over a list or table viewport."""

    def __init__(
        self,
        viewport: QWidget,
        title: str,
        subtitle: str = "",
    ) -> None:
        super().__init__(viewport)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setStyleSheet("background: transparent; border: none; padding: 20px;")
        self.set_messages(title, subtitle)

        self._filter = _ViewportResizeFilter(self, viewport)
        viewport.installEventFilter(self._filter)
        self.setGeometry(viewport.rect())

    def set_messages(self, title: str, subtitle: str = "") -> None:
        safe_title = html.escape(title)
        if subtitle:
            safe_sub = html.escape(subtitle)
            self.setText(
                f"<div style='color:#475569; font-size:14px; font-weight:600;'>{safe_title}</div>"
                f"<div style='color:#94A3B8; font-size:12px; margin-top:6px;'>{safe_sub}</div>"
            )
        else:
            self.setText(
                f"<div style='color:#475569; font-size:14px; font-weight:600;'>{safe_title}</div>"
            )

    def set_empty(self, is_empty: bool) -> None:
        if is_empty and self.parentWidget() is not None:
            self.setGeometry(self.parentWidget().rect())
        self.setVisible(is_empty)


class CheckableHeaderView(QHeaderView):
    """Horizontal header rendering a tri-state select-all checkbox in column 0."""

    checkToggled = Signal(bool)

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Orientation.Horizontal,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(orientation, parent)
        self._check_state = Qt.CheckState.Unchecked
        self.setSectionsClickable(True)

    def check_state(self) -> Qt.CheckState:
        return self._check_state

    def set_check_state(self, state: Qt.CheckState) -> None:
        if self._check_state != state:
            self._check_state = state
            self.viewport().update()

    def paintSection(self, painter: QPainter, rect: QRect, logicalIndex: int) -> None:
        painter.save()
        super().paintSection(painter, rect, logicalIndex)
        painter.restore()

        if logicalIndex != 0:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        size = 15
        x = rect.x() + (rect.width() - size) // 2
        y = rect.y() + (rect.height() - size) // 2
        box = QRect(x, y, size, size)

        if self._check_state in (Qt.CheckState.Checked, Qt.CheckState.PartiallyChecked):
            painter.setBrush(QColor("#2563EB"))
            painter.setPen(QPen(QColor("#2563EB"), 1.2))
            painter.drawRoundedRect(box, 3.0, 3.0)

            pen = QPen(QColor("#FFFFFF"), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            if self._check_state == Qt.CheckState.Checked:
                path = QPainterPath()
                path.moveTo(QPointF(x + 3.4, y + 7.7))
                path.lineTo(QPointF(x + 6.4, y + 10.7))
                path.lineTo(QPointF(x + 11.6, y + 4.4))
                painter.drawPath(path)
            else:
                painter.drawLine(QPointF(x + 3.5, y + 7.5), QPointF(x + 11.5, y + 7.5))
        else:
            painter.setBrush(QColor("#FFFFFF"))
            painter.setPen(QPen(QColor("#94A3B8"), 1.2))
            painter.drawRoundedRect(box, 3.0, 3.0)

        painter.restore()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self.logicalIndexAt(event.pos())
            if idx == 0:
                next_checked = self._check_state != Qt.CheckState.Checked
                self.checkToggled.emit(next_checked)
                event.accept()
                return
        super().mousePressEvent(event)
