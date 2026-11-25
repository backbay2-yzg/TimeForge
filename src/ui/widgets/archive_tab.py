"""Timestamp-preserving ZIP (NTFS 0x000a + 0x5455) and optional 7z pack/extract tab."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDateTime, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.models import TimestampSet, ensure_local_dt
from src.core.zip_ntfs import detect_7z_executable
from src.ui.widgets.common import EmptyStateOverlay
from src.ui.widgets.copy_tab import PathDropList
from src.ui.workers import ArchiveCreateWorker, ArchiveExtractWorker


def _h_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("HDivider")
    line.setFrameShape(QFrame.Shape.NoFrame)
    line.setFixedHeight(1)
    return line


class ArchiveLineEdit(QLineEdit):
    """LineEdit accepting drag-and-drop of a .zip or .7z archive file."""

    fileDropped = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile() and u.toLocalFile():
                    local_p = u.toLocalFile()
                    self.setText(local_p)
                    self.fileDropped.emit(local_p)
                    break
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


class ArchiveTab(QWidget):
    """Built-in timestamp-preserving ZIP/7z packing & extraction workspace."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._seven_zip_exe: Optional[Path] = detect_7z_executable()
        self._pack_worker: Optional[ArchiveCreateWorker] = None
        self._extract_worker: Optional[ArchiveExtractWorker] = None
        self._last_auto_ext_dst: str = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Top Sub-Navigation Bar (Pack | Extract + 7z status button) ----
        top_bar = QFrame()
        top_bar.setObjectName("SubHeader")
        top_bar.setFixedHeight(46)
        tb_lay = QHBoxLayout(top_bar)
        tb_lay.setContentsMargins(14, 0, 14, 0)
        tb_lay.setSpacing(10)

        seg_track = QFrame()
        seg_track.setObjectName("SegTrack")
        seg_lay = QHBoxLayout(seg_track)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(2)

        self.sub_nav_group = QButtonGroup(self)
        for idx, text in ((0, "压缩打包"), (1, "解压还原")):
            btn = QPushButton(text)
            btn.setObjectName("SegBtn")
            btn.setCheckable(True)
            btn.setMinimumWidth(86)
            if idx == 0:
                btn.setChecked(True)
            self.sub_nav_group.addButton(btn, idx)
            seg_lay.addWidget(btn)
        tb_lay.addWidget(seg_track, 0, Qt.AlignmentFlag.AlignVCenter)
        tb_lay.addStretch(1)

        self.btn_pick_7z = QPushButton()
        self.btn_pick_7z.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pick_7z.clicked.connect(self._pick_7z)
        tb_lay.addWidget(self.btn_pick_7z, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(top_bar)

        # ---- Sub-Pages Stack ----
        self.sub_stack = QStackedWidget()
        self.sub_stack.addWidget(self._build_pack_page())
        self.sub_stack.addWidget(self._build_extract_page())
        root.addWidget(self.sub_stack, 1)

        self.sub_nav_group.idClicked.connect(self.sub_stack.setCurrentIndex)
        self._refresh_7z_ui()

    def _build_pack_page(self) -> QWidget:
        page = QWidget()
        lay = QHBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Left Pane: Toolbar + File List + Status
        left_pane = QFrame()
        left_pane.setObjectName("LeftPane")
        lp_lay = QVBoxLayout(left_pane)
        lp_lay.setContentsMargins(0, 0, 0, 0)
        lp_lay.setSpacing(0)

        tool_bar = QFrame()
        tool_bar.setObjectName("SourceStrip")
        tool_bar.setFixedHeight(42)
        tl_lay = QHBoxLayout(tool_bar)
        tl_lay.setContentsMargins(14, 0, 14, 0)
        tl_lay.setSpacing(8)

        b_add_f = QPushButton("添加文件")
        b_add_f.clicked.connect(self._pack_pick_files)
        b_add_d = QPushButton("添加文件夹")
        b_add_d.clicked.connect(self._pack_pick_dir)
        self.btn_pack_clear = QPushButton("清空")
        self.btn_pack_clear.setEnabled(False)
        self.btn_pack_clear.clicked.connect(self._pack_clear)
        self.lbl_pack_count = QLabel("0 项待打包")
        self.lbl_pack_count.setObjectName("BadgeInfo")

        tl_lay.addWidget(b_add_f)
        tl_lay.addWidget(b_add_d)
        tl_lay.addWidget(self.btn_pack_clear)
        tl_lay.addStretch(1)
        tl_lay.addWidget(self.lbl_pack_count, 0, Qt.AlignmentFlag.AlignVCenter)
        lp_lay.addWidget(tool_bar)

        self.pack_list = PathDropList(
            placeholder="将要压缩打包的文件或文件夹拖放到此处",
            empty_title="将文件或文件夹拖放到此处",
            empty_subtitle="原生写入 NTFS 0x000a 时间扩展头，跨设备传输也能完整保留创建时间",
        )
        self.pack_list.pathsAdded.connect(self._on_pack_paths_added)
        lp_lay.addWidget(self.pack_list, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QVBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(4)
        self.pack_progress = QProgressBar()
        self.pack_progress.setTextVisible(False)
        self.pack_progress.setVisible(False)
        self.lbl_pack_result = QLabel("就绪：添加文件或文件夹并设置输出路径。")
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.setWordWrap(True)
        sb_lay.addWidget(self.pack_progress)
        sb_lay.addWidget(self.lbl_pack_result)
        lp_lay.addWidget(status_bar)

        lay.addWidget(left_pane, 1)

        # Right Pane: Pack Options + Pinned Generate Button
        right_pane = QFrame()
        right_pane.setObjectName("RightPane")
        right_pane.setFixedWidth(348)
        rp_lay = QVBoxLayout(right_pane)
        rp_lay.setContentsMargins(0, 0, 0, 0)
        rp_lay.setSpacing(0)

        cfg = QWidget()
        cfg.setObjectName("TransparentBox")
        cfg_lay = QVBoxLayout(cfg)
        cfg_lay.setContentsMargins(14, 14, 14, 14)
        cfg_lay.setSpacing(12)

        lbl_fmt = QLabel("压缩格式")
        lbl_fmt.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_fmt)

        self.combo_fmt = QComboBox()
        self.combo_fmt.addItem("ZIP（原生保时间）", "zip")
        self.combo_fmt.setToolTip(
            "原生写入 NTFS 0x000a + 0x5455 时间头，7-Zip / WinRAR / 本软件均可完整还原"
        )
        self.combo_fmt.currentIndexChanged.connect(self._on_fmt_changed)
        cfg_lay.addWidget(self.combo_fmt)

        cfg_lay.addWidget(_h_divider())

        lbl_time = QLabel("压缩包自身时间")
        lbl_time.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_time)

        self.chk_sync_arc_time = QCheckBox("同步为内部最新文件时间")
        self.chk_sync_arc_time.setChecked(True)
        self.chk_sync_arc_time.toggled.connect(self._toggle_custom_arc_time)
        cfg_lay.addWidget(self.chk_sync_arc_time)

        self.dt_arc_custom = QDateTimeEdit(QDateTime(2024, 5, 20, 12, 0, 0))
        self.dt_arc_custom.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.dt_arc_custom.setCalendarPopup(True)
        self.dt_arc_custom.setEnabled(False)
        self.dt_arc_custom.setVisible(False)
        cfg_lay.addWidget(self.dt_arc_custom)

        cfg_lay.addWidget(_h_divider())

        lbl_out = QLabel("输出路径")
        lbl_out.setObjectName("SectionTitle")
        cfg_lay.addWidget(lbl_out)

        out_row = QHBoxLayout()
        out_row.setSpacing(6)
        self.edit_pack_out = QLineEdit()
        self.edit_pack_out.setPlaceholderText("默认生成在首个项目同级目录...")
        b_out = QPushButton("浏览")
        b_out.clicked.connect(self._pick_pack_out)
        out_row.addWidget(self.edit_pack_out, 1)
        out_row.addWidget(b_out)
        cfg_lay.addLayout(out_row)

        cfg_lay.addStretch(1)
        rp_lay.addWidget(cfg, 1)

        footer = QFrame()
        footer.setObjectName("ActionFooter")
        ft_lay = QVBoxLayout(footer)
        ft_lay.setContentsMargins(14, 10, 14, 12)
        self.btn_pack = QPushButton("生成保时间压缩包")
        self.btn_pack.setObjectName("PrimaryBtn")
        self.btn_pack.setMinimumHeight(36)
        self.btn_pack.clicked.connect(self._start_pack)
        ft_lay.addWidget(self.btn_pack)
        rp_lay.addWidget(footer)

        lay.addWidget(right_pane)
        return page

    def _build_extract_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Compact Top Form
        form_bar = QFrame()
        form_bar.setObjectName("SourceStrip")
        fb_lay = QGridLayout(form_bar)
        fb_lay.setContentsMargins(14, 10, 14, 10)
        fb_lay.setHorizontalSpacing(8)
        fb_lay.setVerticalSpacing(8)

        self.edit_ext_src = ArchiveLineEdit()
        self.edit_ext_src.setPlaceholderText("拖入或选择 .zip / .7z 压缩包...")
        self.edit_ext_src.fileDropped.connect(
            lambda p: self._update_extract_src(Path(p), force_dst_reset=False)
        )
        b_ext_src = QPushButton("选择压缩包")
        b_ext_src.clicked.connect(self._pick_extract_src)

        self.edit_ext_dst = QLineEdit()
        self.edit_ext_dst.setPlaceholderText("默认解压到压缩包同目录同名文件夹")
        b_ext_dst = QPushButton("浏览")
        b_ext_dst.clicked.connect(self._pick_extract_dst)
        self.btn_extract = QPushButton("解压并还原时间")
        self.btn_extract.setObjectName("PrimaryBtn")
        self.btn_extract.clicked.connect(self._start_extract)

        fb_lay.addWidget(QLabel("压缩包"), 0, 0)
        fb_lay.addWidget(self.edit_ext_src, 0, 1, 1, 2)
        fb_lay.addWidget(b_ext_src, 0, 3)

        fb_lay.addWidget(QLabel("解压到"), 1, 0)
        fb_lay.addWidget(self.edit_ext_dst, 1, 1)
        fb_lay.addWidget(b_ext_dst, 1, 2)
        fb_lay.addWidget(self.btn_extract, 1, 3)
        fb_lay.setColumnStretch(1, 1)
        lay.addWidget(form_bar)

        self.ext_progress = QProgressBar()
        self.ext_progress.setTextVisible(False)
        self.ext_progress.setVisible(False)
        lay.addWidget(self.ext_progress)

        self.ext_table = QTableWidget(0, 4)
        self.ext_table.setHorizontalHeaderLabels(["类型", "解压条目", "还原后时间", "校验"])
        self.ext_table.verticalHeader().setVisible(False)
        self.ext_table.verticalHeader().setDefaultSectionSize(44)
        self.ext_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.ext_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.ext_table.setAlternatingRowColors(True)

        hdr = self.ext_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

        self.ext_empty_overlay = EmptyStateOverlay(
            self.ext_table.viewport(),
            "选择或拖入压缩包开始解压",
            "自动读取 NTFS 0x000a 扩展头并还原所有文件与文件夹的创建/修改时间",
        )
        self.ext_empty_overlay.set_empty(True)
        lay.addWidget(self.ext_table, 1)

        status_bar = QFrame()
        status_bar.setObjectName("StatusFooter")
        sb_lay = QHBoxLayout(status_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        self.lbl_ext_status = QLabel("就绪：选择压缩包后点击“解压并还原时间”。")
        self.lbl_ext_status.setObjectName("MutedLabel")
        sb_lay.addWidget(self.lbl_ext_status)
        lay.addWidget(status_bar)

        return page

    def _refresh_7z_ui(self) -> None:
        has_7z_opt = any(
            self.combo_fmt.itemData(i) == "7z" for i in range(self.combo_fmt.count())
        )
        if self._seven_zip_exe and self._seven_zip_exe.is_file():
            self.btn_pick_7z.setText("7-Zip: 已就绪")
            self.btn_pick_7z.setObjectName("ToolStatusReady")
            self.btn_pick_7z.setToolTip(
                f"已检测到 7z.exe：{self._seven_zip_exe}\n已支持 .7z 格式打包与解压，点击可重新指定"
            )
            if not has_7z_opt:
                self.combo_fmt.addItem("7z（调用本机 7z.exe）", "7z")
        else:
            self.btn_pick_7z.setText("配置 7z.exe")
            self.btn_pick_7z.setObjectName("ToolStatusMuted")
            self.btn_pick_7z.setToolTip(
                "未检测到 7z.exe；内置原生 ZIP 已支持写入 NTFS 0x000a 完整时间，如需 .7z 格式请点击指定 7z.exe"
            )
        self.btn_pick_7z.style().unpolish(self.btn_pick_7z)
        self.btn_pick_7z.style().polish(self.btn_pick_7z)

    def _pick_7z(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "选择 7z.exe", "", "7z.exe (7z.exe);;所有文件 (*.*)"
        )
        if f:
            self._seven_zip_exe = Path(f)
            self._refresh_7z_ui()

    def _sync_pack_count(self) -> None:
        cnt = len(self.pack_list.get_paths())
        self.lbl_pack_count.setText(f"{cnt} 项待打包")
        self.btn_pack_clear.setEnabled(cnt > 0)

    def _on_pack_paths_added(self, paths: list[Path]) -> None:
        self._sync_pack_count()
        if paths and not self.edit_pack_out.text().strip():
            first = paths[0]
            name = f"{first.name}_保时间.zip" if first.is_dir() else "保时间压缩包.zip"
            self.edit_pack_out.setText(str(first.parent / name))

    def load_files_for_zip(
        self, paths: list[Path], suggested_out: Optional[Path] = None
    ) -> None:
        self.sub_nav_group.button(0).setChecked(True)
        self.sub_stack.setCurrentIndex(0)
        self.pack_list.clear_paths()
        self.pack_list.add_paths(paths)
        self._sync_pack_count()
        if suggested_out:
            self.edit_pack_out.setText(str(suggested_out))
        elif paths:
            base_parent = paths[0].parent
            self.edit_pack_out.setText(str(base_parent / "已修改时间_保时间压缩包.zip"))

    def _pack_pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "选择要打包的文件")
        if files:
            ps = [Path(f) for f in files]
            self.pack_list.add_paths(ps)
            self._on_pack_paths_added(ps)

    def _pack_pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要打包的文件夹")
        if d:
            p = Path(d)
            self.pack_list.add_paths([p])
            self._on_pack_paths_added([p])

    def _pack_clear(self) -> None:
        self.pack_list.clear_paths()
        self._sync_pack_count()
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText("列表已清空。")

    def _toggle_custom_arc_time(self, checked: bool) -> None:
        self.dt_arc_custom.setEnabled(not checked)
        self.dt_arc_custom.setVisible(not checked)

    def _on_fmt_changed(self) -> None:
        fmt = self.combo_fmt.currentData()
        txt = self.edit_pack_out.text().strip()
        if txt:
            p = Path(txt)
            self.edit_pack_out.setText(str(p.with_suffix(f".{fmt}")))

    def _pick_pack_out(self) -> None:
        fmt = self.combo_fmt.currentData()
        filt = "ZIP 压缩包 (*.zip)" if fmt == "zip" else "7z 压缩包 (*.7z)"
        f, _ = QFileDialog.getSaveFileName(
            self, "保存保时间压缩包", self.edit_pack_out.text(), filt
        )
        if f:
            self.edit_pack_out.setText(f)

    def _start_pack(self) -> None:
        paths = self.pack_list.get_paths()
        if not paths:
            QMessageBox.information(self, "提示", "请先添加或拖入要压缩的文件或文件夹。")
            return
        out_txt = self.edit_pack_out.text().strip()
        if not out_txt:
            out_txt = str(paths[0].parent / f"保时间压缩包.{self.combo_fmt.currentData()}")
            self.edit_pack_out.setText(out_txt)

        fmt = self.combo_fmt.currentData()
        arc_times: Optional[TimestampSet] = None
        if not self.chk_sync_arc_time.isChecked():
            qd = self.dt_arc_custom.dateTime()
            d, t = qd.date(), qd.time()
            dt = ensure_local_dt(
                datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
            )
            arc_times = TimestampSet(created=dt, modified=dt, accessed=dt)

        self.btn_pack.setEnabled(False)
        self.pack_progress.setVisible(True)
        self.pack_progress.setValue(0)
        self.lbl_pack_result.setObjectName("MutedLabel")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText("正在生成保时间压缩包...")

        self._pack_worker = ArchiveCreateWorker(
            src_paths=paths,
            dst_archive=Path(out_txt),
            fmt=fmt,
            archive_times=arc_times,
            preserve_structure=True,
            seven_zip_exe=self._seven_zip_exe,
        )
        self._pack_worker.progress.connect(self._on_pack_progress)
        self._pack_worker.finished.connect(self._on_pack_finished)
        self._pack_worker.error.connect(self._on_pack_error)
        self._pack_worker.start()

    def _on_pack_progress(self, c: int, t: int, _m: str) -> None:
        self.pack_progress.setMaximum(max(t, 1))
        self.pack_progress.setValue(c)

    def _on_pack_error(self, msg: str) -> None:
        self.btn_pack.setEnabled(True)
        self.pack_progress.setVisible(False)
        self.lbl_pack_result.setText(f"打包失败：{msg}")
        QMessageBox.critical(self, "打包失败", msg)

    def _update_extract_src(self, arc_path: Path, force_dst_reset: bool = False) -> None:
        self.edit_ext_src.setText(str(arc_path))
        suggested_dst = str(arc_path.parent / f"{arc_path.stem}_已还原时间")
        cur_dst = self.edit_ext_dst.text().strip()
        if force_dst_reset or not cur_dst or cur_dst == self._last_auto_ext_dst:
            self.edit_ext_dst.setText(suggested_dst)
            self._last_auto_ext_dst = suggested_dst

    def _on_pack_finished(self, info: dict) -> None:
        self.btn_pack.setEnabled(True)
        self.pack_progress.setVisible(False)
        arc_ts = info["archive_times"]
        self.lbl_pack_result.setObjectName("BadgeSuccess")
        self.lbl_pack_result.style().unpolish(self.lbl_pack_result)
        self.lbl_pack_result.style().polish(self.lbl_pack_result)
        self.lbl_pack_result.setText(
            f"已生成：{info['archive_path']}（{info['file_count']} 文件 / {info['dir_count']} 目录，压缩包时间 {arc_ts.format_compact()}）"
        )
        self._update_extract_src(Path(info["archive_path"]), force_dst_reset=True)

    def _pick_extract_src(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "选择压缩包", "", "支持的压缩包 (*.zip *.7z);;所有文件 (*.*)"
        )
        if f:
            self._update_extract_src(Path(f), force_dst_reset=False)

    def _pick_extract_dst(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "选择解压目标目录", self.edit_ext_dst.text()
        )
        if d:
            self.edit_ext_dst.setText(d)

    def _start_extract(self) -> None:
        src_txt = self.edit_ext_src.text().strip()
        if not src_txt or not Path(src_txt).is_file():
            QMessageBox.information(self, "提示", "请先选择有效的 .zip 或 .7z 压缩包。")
            return
        src_p = Path(src_txt)
        dst_txt = self.edit_ext_dst.text().strip()
        if not dst_txt:
            dst_txt = str(src_p.parent / f"{src_p.stem}_已还原时间")
            self.edit_ext_dst.setText(dst_txt)

        self.btn_extract.setEnabled(False)
        self.ext_progress.setVisible(True)
        self.ext_progress.setValue(0)
        self.ext_table.setRowCount(0)
        self.ext_empty_overlay.set_empty(True)
        self.lbl_ext_status.setText("正在解压并还原 NTFS 时间戳...")

        self._extract_worker = ArchiveExtractWorker(
            archive_path=src_p,
            dst_dir=Path(dst_txt),
            seven_zip_exe=self._seven_zip_exe,
        )
        self._extract_worker.progress.connect(self._on_ext_progress)
        self._extract_worker.finished.connect(self._on_ext_finished)
        self._extract_worker.error.connect(self._on_ext_error)
        self._extract_worker.start()

    def _on_ext_progress(self, c: int, t: int, _m: str) -> None:
        self.ext_progress.setMaximum(max(t, 1))
        self.ext_progress.setValue(c)

    def _on_ext_error(self, msg: str) -> None:
        self.btn_extract.setEnabled(True)
        self.ext_progress.setVisible(False)
        self.lbl_ext_status.setText(f"解压失败：{msg}")
        QMessageBox.critical(self, "解压失败", msg)

    def _on_ext_finished(self, results: list[dict]) -> None:
        self.btn_extract.setEnabled(True)
        self.ext_progress.setVisible(False)
        self.ext_table.setRowCount(len(results))
        matched_cnt = 0
        dos_only_cnt = 0
        for row, r in enumerate(results):
            ts = r["restored_times"]
            kind = QTableWidgetItem("目录" if r["is_dir"] else "文件")
            kind.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.ext_table.setItem(row, 0, kind)
            self.ext_table.setItem(row, 1, QTableWidgetItem(r["name"]))
            self.ext_table.setItem(row, 2, QTableWidgetItem(ts.format_pair()))
            has_ext = r.get("has_extended_time", True)
            if r["matched"] and has_ext:
                matched_cnt += 1
                ok = QTableWidgetItem("已还原")
                ok.setForeground(QColor("#15803D"))
            elif not has_ext:
                dos_only_cnt += 1
                ok = QTableWidgetItem("仅 DOS 精度")
                ok.setForeground(QColor("#B45309"))
            else:
                ok = QTableWidgetItem("存在偏差")
                ok.setForeground(QColor("#B45309"))
            ok.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.ext_table.setItem(row, 3, ok)

        self.ext_empty_overlay.set_empty(len(results) == 0)
        msg = f"解压完成：共 {len(results)} 项，{matched_cnt} 项已完整还原创建时间"
        if dos_only_cnt > 0:
            msg += f"，{dos_only_cnt} 项仅含 DOS 精度（无 NTFS 扩展头）"
        self.lbl_ext_status.setText(msg + "。")
