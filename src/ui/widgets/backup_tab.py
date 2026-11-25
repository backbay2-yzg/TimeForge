"""Backup listing and one-click rollback tab."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.backup_manager import BackupBatch, BackupManager
from src.ui.widgets.common import EmptyStateOverlay
from src.ui.workers import RestoreWorker


class BackupTab(QWidget):
    """Manage pre-edit backups and perform one-click rollback."""

    def __init__(self, backup_mgr: BackupManager, parent=None) -> None:
        super().__init__(parent)
        self.backup_mgr = backup_mgr
        self._batches: list[BackupBatch] = []
        self._worker: Optional[RestoreWorker] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Top Toolbar ----
        sub_hdr = QFrame()
        sub_hdr.setObjectName("SubHeader")
        sub_hdr.setFixedHeight(44)
        top = QHBoxLayout(sub_hdr)
        top.setContentsMargins(14, 0, 14, 0)
        top.setSpacing(8)

        self.lbl_count = QLabel("0 条备份记录")
        self.lbl_count.setObjectName("BadgeNeutral")
        self.lbl_count.setToolTip("仅在「原地修改」模式下勾选“修改前自动备份”时生成")
        top.addWidget(self.lbl_count, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)

        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self.refresh_batches)
        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("DangerBtn")
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self._delete_selected)
        self.btn_restore = QPushButton("一键还原")
        self.btn_restore.setObjectName("PrimaryBtn")
        self.btn_restore.setEnabled(False)
        self.btn_restore.clicked.connect(self._restore_selected)

        top.addWidget(b_refresh)
        top.addWidget(self.btn_delete)
        top.addWidget(self.btn_restore)
        root.addWidget(sub_hdr)

        # ---- Backup Table ----
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["备份时间", "说明", "文件数", "目录数", "备份路径"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        self.empty_overlay = EmptyStateOverlay(
            self.table.viewport(),
            "暂无备份记录",
            "仅在「原地修改」模式下勾选“修改前自动备份”时自动保存快照",
        )
        self.table.itemSelectionChanged.connect(self._sync_selection_buttons)
        root.addWidget(self.table, 1)

        # ---- Bottom Status ----
        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QVBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(4)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        self.lbl_status = QLabel("选中一条备份记录后可一键恢复原文件内容与原创建/修改时间。")
        self.lbl_status.setObjectName("MutedLabel")
        sb_lay.addWidget(self.progress)
        sb_lay.addWidget(self.lbl_status)
        root.addWidget(status_bar)

        self.refresh_batches()

    def _sync_selection_buttons(self) -> None:
        has_sel = self._selected_batch() is not None
        is_busy = self._worker is not None and self._worker.isRunning()
        self.btn_restore.setEnabled(has_sel and not is_busy)
        self.btn_delete.setEnabled(has_sel and not is_busy)

    def refresh_batches(self) -> None:
        self._batches = self.backup_mgr.list_backups()
        self.table.setRowCount(len(self._batches))
        for row, b in enumerate(self._batches):
            self.table.setItem(row, 0, QTableWidgetItem(b.created_at))
            self.table.setItem(row, 1, QTableWidgetItem(b.description))
            self.table.setItem(row, 2, QTableWidgetItem(str(b.file_count)))
            self.table.setItem(row, 3, QTableWidgetItem(str(b.dir_count)))
            path_item = QTableWidgetItem(str(b.batch_dir))
            path_item.setToolTip(str(b.batch_dir))
            self.table.setItem(row, 4, path_item)
        self.lbl_count.setText(f"{len(self._batches)} 条备份记录")
        self.empty_overlay.set_empty(len(self._batches) == 0)
        self._sync_selection_buttons()

    def _selected_batch(self) -> Optional[BackupBatch]:
        row = self.table.currentRow()
        if 0 <= row < len(self._batches):
            return self._batches[row]
        return None

    def _restore_selected(self) -> None:
        b = self._selected_batch()
        if not b:
            QMessageBox.information(self, "提示", "请先选中一条备份记录。")
            return
        reply = QMessageBox.question(
            self,
            "确认还原",
            f"确定将 {b.file_count} 个文件及目录时间还原到修改前状态吗？\n当前原路径下的对应文件将被覆盖。",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.btn_restore.setEnabled(False)
        self.btn_delete.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.lbl_status.setText("正在还原备份...")
        self._worker = RestoreWorker(self.backup_mgr, b.batch_id)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_restored)
        self._worker.error.connect(self._on_error)
        self._worker.start()

    def _on_progress(self, c: int, t: int, _m: str) -> None:
        self.progress.setMaximum(max(t, 1))
        self.progress.setValue(c)

    def _on_error(self, msg: str) -> None:
        self.progress.setVisible(False)
        self._sync_selection_buttons()
        self.lbl_status.setText(f"还原失败：{msg}")
        QMessageBox.critical(self, "还原失败", msg)

    def _on_restored(self, results: list[dict]) -> None:
        self.progress.setVisible(False)
        self._sync_selection_buttons()
        ok_cnt = sum(1 for r in results if r.get("success"))
        self.lbl_status.setText(f"还原完成：已恢复 {ok_cnt}/{len(results)} 项文件及时间戳。")
        QMessageBox.information(
            self, "还原完成", f"已成功还原 {ok_cnt}/{len(results)} 项文件及时间戳。"
        )

    def _delete_selected(self) -> None:
        b = self._selected_batch()
        if not b:
            QMessageBox.information(self, "提示", "请先选中一条备份记录。")
            return
        reply = QMessageBox.question(self, "删除备份", f"确定永久删除备份“{b.description}”吗？")
        if reply == QMessageBox.StandardButton.Yes:
            self.backup_mgr.delete_backup(b.batch_id)
            self.refresh_batches()
