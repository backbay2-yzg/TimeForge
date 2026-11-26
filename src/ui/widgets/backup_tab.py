"""Backup listing, storage management, file inspection, and one-click rollback tab."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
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
from src.ui.widgets.common import (
    EmptyStateOverlay,
    format_bytes,
    is_test_or_offscreen_env,
)
from src.ui.workers import RestoreWorker, stop_worker


class BackupTab(QWidget):
    """Manage pre-edit backups, inspect contents, prune old batches, and perform one-click rollback."""

    restored_paths = Signal(list)
    backupDirChanged = Signal(object)

    def __init__(self, backup_mgr: BackupManager, parent=None) -> None:
        super().__init__(parent)
        self._is_closing = False
        self._is_busy = False
        self._loaded_once = False
        self.backup_mgr = backup_mgr
        self._batches: list[BackupBatch] = []
        self._worker: Optional[RestoreWorker] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Top Toolbar ----
        sub_hdr = QFrame()
        sub_hdr.setObjectName("SubHeader")
        sub_hdr.setMinimumHeight(44)
        top = QHBoxLayout(sub_hdr)
        top.setContentsMargins(14, 6, 14, 6)
        top.setSpacing(6)

        self.lbl_count = QLabel("共 0 批 · 占用 0 B")
        self.lbl_count.setObjectName("BadgeNeutral")
        self.lbl_count.setToolTip("仅在「原地修改」模式下勾选“修改前自动备份”时生成")
        top.addWidget(self.lbl_count, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)

        self.btn_custom_dir = QPushButton("自定义备份目录")
        self.btn_custom_dir.setToolTip("切换备份快照的存储位置")
        self.btn_custom_dir.clicked.connect(self._pick_backup_dir)

        self.btn_open_dir = QPushButton("打开备份目录")
        self.btn_open_dir.clicked.connect(self._open_backup_dir)

        self.btn_prune = QPushButton("清理旧备份")
        self.btn_prune.setEnabled(False)
        self.btn_prune.clicked.connect(self._prune_old_backups)

        self.btn_inspect_files = QPushButton("查看文件清单")
        self.btn_inspect_files.setEnabled(False)
        self.btn_inspect_files.clicked.connect(self._inspect_selected_files)

        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh_batches)

        self.btn_cancel = QPushButton("取消还原")
        self.btn_cancel.setObjectName("DangerBtn")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_restore)

        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("DangerBtn")
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self._delete_selected)

        self.btn_restore = QPushButton("一键还原")
        self.btn_restore.setObjectName("PrimaryBtn")
        self.btn_restore.setEnabled(False)
        self.btn_restore.clicked.connect(self._restore_selected)

        for btn in (
            self.btn_custom_dir,
            self.btn_open_dir,
            self.btn_prune,
            self.btn_inspect_files,
            self.btn_refresh,
            self.btn_cancel,
            self.btn_delete,
            self.btn_restore,
        ):
            top.addWidget(btn)
        root.addWidget(sub_hdr)

        # ---- Backup Table ----
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["备份时间", "说明", "文件数", "目录数", "占用大小", "备份路径"])
        self.table.verticalHeader().setVisible(False)
        row_h = max(34, self.table.fontMetrics().lineSpacing() + 14)
        self.table.verticalHeader().setDefaultSectionSize(row_h)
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
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)

        self.empty_overlay = EmptyStateOverlay(
            self.table.viewport(),
            "暂无备份记录",
            "仅在「原地修改」模式下勾选“修改前自动备份”时自动保存快照",
        )
        self.empty_overlay.set_empty(True)
        self.table.itemSelectionChanged.connect(self._sync_selection_buttons)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._inspect_selected_files())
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
        self.lbl_status = QLabel("选中一条备份记录后可查看文件清单或一键恢复原文件内容与原创建/修改时间。")
        self.lbl_status.setObjectName("MutedLabel")
        sb_lay.addWidget(self.progress)
        sb_lay.addWidget(self.lbl_status)
        root.addWidget(status_bar)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._loaded_once and not self._is_busy:
            self.refresh_batches()

    def is_busy(self) -> bool:
        return bool(self._is_busy or (self._worker is not None and self._worker.isRunning()))

    def _sync_selection_buttons(self) -> None:
        has_sel = self._selected_batch() is not None
        busy = self.is_busy()
        self.btn_restore.setEnabled(has_sel and not busy)
        self.btn_delete.setEnabled(has_sel and not busy)
        self.btn_inspect_files.setEnabled(has_sel and not busy)
        self.btn_prune.setEnabled(len(self._batches) > 0 and not busy)
        self.btn_custom_dir.setEnabled(not busy)
        self.btn_open_dir.setEnabled(not busy)
        self.btn_refresh.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self.btn_cancel.setVisible(busy)
        self.btn_cancel.setEnabled(busy)

    def _compute_total_bytes(self) -> int:
        if hasattr(self.backup_mgr, "get_total_backup_bytes"):
            try:
                return int(self.backup_mgr.get_total_backup_bytes())
            except Exception:
                pass
        return sum(int(getattr(b, "total_bytes", 0) or 0) for b in self._batches)

    def refresh_batches(self) -> None:
        if self.is_busy():
            return
        self._loaded_once = True
        self._batches = self.backup_mgr.list_backups()
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(self._batches))
            for row, b in enumerate(self._batches):
                self.table.setItem(row, 0, QTableWidgetItem(b.created_at))
                self.table.setItem(row, 1, QTableWidgetItem(b.description))
                self.table.setItem(row, 2, QTableWidgetItem(str(b.file_count)))
                self.table.setItem(row, 3, QTableWidgetItem(str(b.dir_count)))
                sz = int(getattr(b, "total_bytes", 0) or 0)
                sz_item = QTableWidgetItem(format_bytes(sz) if sz > 0 else "-")
                sz_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, 4, sz_item)
                path_item = QTableWidgetItem(str(b.batch_dir))
                path_item.setToolTip(str(b.batch_dir))
                self.table.setItem(row, 5, path_item)
        finally:
            self.table.setUpdatesEnabled(True)

        total_bytes = self._compute_total_bytes()
        self.lbl_count.setText(f"共 {len(self._batches)} 批 · 占用 {format_bytes(total_bytes)}")
        self.empty_overlay.set_empty(len(self._batches) == 0)
        self._sync_selection_buttons()

    def _selected_batch(self) -> Optional[BackupBatch]:
        row = self.table.currentRow()
        if 0 <= row < len(self._batches):
            return self._batches[row]
        return None

    def _inspect_selected_files(self) -> None:
        b = self._selected_batch()
        if not b:
            return
        entries = list(getattr(b, "file_entries", []) or [])
        dlg = QDialog(self)
        dlg.setWindowTitle(f"备份文件清单 - {b.created_at}")
        dlg.resize(780, 440)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        sz = int(getattr(b, "total_bytes", 0) or 0)
        hdr_lbl = QLabel(
            f"批次：{b.description}  ·  共 {b.file_count} 个文件 / {b.dir_count} 个目录"
            + (f"  ·  占用 {format_bytes(sz)}" if sz > 0 else "")
        )
        hdr_lbl.setObjectName("SectionTitle")
        hdr_lbl.setWordWrap(True)
        lay.addWidget(hdr_lbl)

        tbl = QTableWidget(len(entries), 3)
        tbl.setHorizontalHeaderLabels(["原始文件路径", "大小", "SHA-256 校验值"])
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(max(30, tbl.fontMetrics().lineSpacing() + 10))
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        tbl.setAlternatingRowColors(True)
        thdr = tbl.horizontalHeader()
        thdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        thdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        thdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

        for row, entry in enumerate(entries):
            orig = str(entry.get("original") or entry.get("src") or "-")
            esize = int(entry.get("size") or 0)
            sha = str(entry.get("sha256") or "-")
            p_item = QTableWidgetItem(orig)
            p_item.setToolTip(orig)
            tbl.setItem(row, 0, p_item)
            s_item = QTableWidgetItem(format_bytes(esize) if esize > 0 else "-")
            s_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            tbl.setItem(row, 1, s_item)
            h_item = QTableWidgetItem(sha[:16] + "..." if len(sha) > 16 else sha)
            h_item.setToolTip(sha)
            tbl.setItem(row, 2, h_item)

        lay.addWidget(tbl, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.setObjectName("PrimaryBtn")
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec()

    def _open_backup_dir(self) -> None:
        root_dir = Path(self.backup_mgr.root_dir)
        try:
            root_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(root_dir))  # type: ignore[attr-defined]
        except OSError as exc:
            QMessageBox.warning(self, "提示", f"无法打开备份目录：{exc}")

    def _pick_backup_dir(self) -> None:
        if self.is_busy():
            return
        cur_dir = str(self.backup_mgr.root_dir)
        chosen = QFileDialog.getExistingDirectory(self, "选择自定义备份存储目录", cur_dir)
        if not chosen:
            return
        new_root = Path(chosen)
        self.backup_mgr = BackupManager(new_root)
        if not is_test_or_offscreen_env():
            QSettings("TimeForge", "TimeForge").setValue("paths/backup_dir", str(new_root))
        self.backupDirChanged.emit(new_root)
        self.refresh_batches()
        self.lbl_status.setText(f"已切换备份目录至：{new_root}")

    def _prune_old_backups(self) -> None:
        if self.is_busy():
            return
        keep_n, ok = QInputDialog.getInt(
            self,
            "清理旧备份",
            "保留最近多少批备份？（更早的备份及孤立残留目录将被永久删除）",
            10,
            0,
            500,
            1,
        )
        if not ok:
            return
        ans = QMessageBox.warning(
            self,
            "确认清理旧备份",
            f"确定仅保留最近 {keep_n} 批备份并永久删除更早的历史备份吗？\n此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        removed = 0
        orphans = 0
        try:
            if hasattr(self.backup_mgr, "prune_old_backups"):
                removed = int(self.backup_mgr.prune_old_backups(keep_latest=keep_n))
            else:
                for b in self._batches[keep_n:]:
                    self.backup_mgr.delete_backup(b.batch_id)
                    removed += 1
            if hasattr(self.backup_mgr, "cleanup_orphans"):
                orphans = int(self.backup_mgr.cleanup_orphans())
        except Exception as exc:
            QMessageBox.warning(self, "清理失败", str(exc))
            return
        self.refresh_batches()
        msg = f"清理完成：已删除 {removed} 批旧备份"
        if orphans > 0:
            msg += f"及 {orphans} 个残缺目录"
        self.lbl_status.setText(msg + "。")

    def _restore_selected(self) -> None:
        if self.is_busy():
            return
        b = self._selected_batch()
        if not b:
            QMessageBox.information(self, "提示", "请先选中一条备份记录。")
            return
        reply = QMessageBox.question(
            self,
            "确认还原",
            f"确定将 {b.file_count} 个文件及目录时间还原到修改前状态吗？\n当前原路径下的对应文件将被覆盖。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._is_busy = True
        self._sync_selection_buttons()
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.lbl_status.setText("正在还原备份...")
        worker = RestoreWorker(self.backup_mgr, b.batch_id)
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_restored)
        worker.error.connect(self._on_error)
        worker.finished.connect(lambda w=worker: self._cleanup_worker(w))
        worker.start()

    def _cancel_restore(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText("正在取消还原，请稍候...")
            self._worker.requestInterruption()

    def _cleanup_worker(self, worker: RestoreWorker) -> None:
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()

    def shutdown_workers(self) -> None:
        self._is_closing = True
        self._is_busy = False
        stop_worker(self._worker)
        self._worker = None

    def _on_progress(self, c: int, t: int, msg: str) -> None:
        if self._is_closing:
            return
        self.progress.setMaximum(max(t, 1))
        self.progress.setValue(c)
        if msg:
            self.lbl_status.setText(msg)

    def _on_error(self, msg: str) -> None:
        if self._is_closing:
            return
        self._is_busy = False
        self.progress.setVisible(False)
        self._sync_selection_buttons()
        self.lbl_status.setText(f"还原失败：{msg}")
        QMessageBox.critical(self, "还原失败", msg)

    def _on_restored(self, results: list[dict]) -> None:
        if self._is_closing:
            return
        was_cancelled = bool(self._worker and self._worker.was_cancelled)
        self._is_busy = False
        self.progress.setVisible(False)
        self._sync_selection_buttons()
        ok_items = [r for r in results if r.get("success")]
        ok_cnt = len(ok_items)
        failed = [r for r in results if not r.get("success")]

        restored_ps: list[Path] = []
        for r in ok_items:
            raw_p = r.get("path") or r.get("original") or r.get("dst")
            if raw_p:
                p = Path(raw_p)
                if p.is_file():
                    restored_ps.append(p)
        if restored_ps:
            self.restored_paths.emit(restored_ps)

        if was_cancelled:
            self.lbl_status.setText(f"还原已取消：已恢复 {ok_cnt}/{len(results)} 项。")
            QMessageBox.information(
                self, "已取消还原", f"任务已中止，已恢复 {ok_cnt}/{len(results)} 项文件及时间戳。"
            )
            return

        if not failed:
            self.lbl_status.setText(f"还原完成：已恢复 {ok_cnt}/{len(results)} 项文件及时间戳。")
            QMessageBox.information(
                self, "还原完成", f"已成功还原 {ok_cnt}/{len(results)} 项文件及时间戳。"
            )
        else:
            lines = []
            for r in failed[:12]:
                p = r.get("path") or r.get("src_path") or r.get("dst") or "未知路径"
                err = r.get("message") or r.get("error") or "未知错误"
                lines.append(f"• {p}：{err}")
            if len(failed) > 12:
                lines.append(f"... 以及其余 {len(failed) - 12} 项失败")
            detail = "\n".join(lines)
            self.lbl_status.setText(
                f"还原部分失败：成功 {ok_cnt} 项，失败 {len(failed)} 项。"
            )
            QMessageBox.warning(
                self,
                "部分文件还原失败",
                f"已成功还原 {ok_cnt}/{len(results)} 项，以下 {len(failed)} 项未能恢复：\n\n{detail}",
            )

    def _delete_selected(self) -> None:
        if self.is_busy():
            return
        b = self._selected_batch()
        if not b:
            QMessageBox.information(self, "提示", "请先选中一条备份记录。")
            return
        reply = QMessageBox.question(
            self,
            "删除备份",
            f"确定永久删除备份“{b.description}”吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.backup_mgr.delete_backup(b.batch_id)
            self.refresh_batches()
