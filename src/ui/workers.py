"""Background QThread workers for non-blocking file inspection, processing, copy, archive, and restore."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QThread, Signal

from src.core.backup_manager import BackupManager
from src.core.copy_engine import execute_copy_plan
from src.core.models import (
    CopyOptions,
    CopyPlanEntry,
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    TimeRule,
    TimestampSet,
)
from src.core.processor import expand_input_paths, inspect_file, process_batch
from src.core.win_fs import copy_preserving_timestamps
from src.core.zip_ntfs import (
    create_preserving_7z,
    create_preserving_zip,
    extract_preserving_7z,
    extract_preserving_zip,
)


class ScanWorker(QThread):
    """Expands dropped paths and inspects NTFS + internal metadata timestamps."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(self, raw_paths: list[Path], old_year_watch: str = "2023") -> None:
        super().__init__()
        self.raw_paths = raw_paths
        self.old_year_watch = old_year_watch

    def run(self) -> None:
        try:
            files = expand_input_paths(self.raw_paths)
            total = len(files)
            inspections: list[FileInspection] = []
            for idx, fp in enumerate(files, start=1):
                if self.isInterruptionRequested():
                    break
                self.progress.emit(idx, max(total, 1), f"检测文件 ({idx}/{total}): {fp.name}")
                inspections.append(inspect_file(fp, old_year_watch=self.old_year_watch))
            self.finished.emit(inspections)
        except Exception as exc:
            self.error.emit(str(exc))


class ProcessWorker(QThread):
    """Executes full-chain batch timestamp modification."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(
        self,
        items: list[FilePlanItem],
        rule: TimeRule,
        options: ProcessOptions,
        backup_mgr: BackupManager,
    ) -> None:
        super().__init__()
        self.items = items
        self.rule = rule
        self.options = options
        self.backup_mgr = backup_mgr

    def run(self) -> None:
        try:
            results = process_batch(
                self.items,
                self.rule,
                self.options,
                backup_mgr=self.backup_mgr,
                progress_cb=lambda cur, tot, msg: self.progress.emit(cur, tot, msg),
                cancel_flag=self.isInterruptionRequested,
            )
            self.finished.emit(results)
        except Exception as exc:
            self.error.emit(str(exc))


class CopyWorker(QThread):
    """Executes timestamp-preserving copy for files and folder trees."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(
        self, src_paths: list[Path], dst_root: Path, preserve_structure: bool = True
    ) -> None:
        super().__init__()
        self.src_paths = src_paths
        self.dst_root = dst_root
        self.preserve_structure = preserve_structure

    def run(self) -> None:
        try:
            res = copy_preserving_timestamps(
                self.src_paths,
                self.dst_root,
                preserve_structure=self.preserve_structure,
                progress_cb=lambda c, t, m: self.progress.emit(c, t, m),
            )
            self.finished.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class CopyPlanWorker(QThread):
    """Executes a previewed CopyPlanEntry list with optional metadata sync."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(self, plan: list[CopyPlanEntry], options: CopyOptions) -> None:
        super().__init__()
        self.plan = plan
        self.options = options

    def run(self) -> None:
        try:
            res = execute_copy_plan(
                self.plan,
                self.options,
                progress_cb=lambda c, t, m: self.progress.emit(c, t, m),
                cancel_flag=self.isInterruptionRequested,
            )
            self.finished.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class ArchiveCreateWorker(QThread):
    """Creates a timestamp-preserving ZIP (0x000a) or 7z archive."""

    progress = Signal(int, int, str)
    finished = Signal(dict)
    error = Signal(str)

    def __init__(
        self,
        src_paths: list[Path],
        dst_archive: Path,
        fmt: str = "zip",
        archive_times: Optional[TimestampSet] = None,
        preserve_structure: bool = True,
        seven_zip_exe: Optional[Path] = None,
    ) -> None:
        super().__init__()
        self.src_paths = src_paths
        self.dst_archive = dst_archive
        self.fmt = fmt
        self.archive_times = archive_times
        self.preserve_structure = preserve_structure
        self.seven_zip_exe = seven_zip_exe

    def run(self) -> None:
        try:
            if self.fmt == "7z":
                if not self.seven_zip_exe:
                    raise RuntimeError("未找到可用的 7z.exe")
                res = create_preserving_7z(
                    self.src_paths,
                    self.dst_archive,
                    seven_zip_exe=self.seven_zip_exe,
                    archive_times=self.archive_times,
                )
            else:
                res = create_preserving_zip(
                    self.src_paths,
                    self.dst_archive,
                    archive_times=self.archive_times,
                    preserve_structure=self.preserve_structure,
                    progress_cb=lambda c, t, m: self.progress.emit(c, t, m),
                )
            self.finished.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class ArchiveExtractWorker(QThread):
    """Extracts a ZIP or 7z archive restoring full NTFS timestamps."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(
        self,
        archive_path: Path,
        dst_dir: Path,
        seven_zip_exe: Optional[Path] = None,
    ) -> None:
        super().__init__()
        self.archive_path = archive_path
        self.dst_dir = dst_dir
        self.seven_zip_exe = seven_zip_exe

    def run(self) -> None:
        try:
            if self.archive_path.suffix.lower() == ".7z":
                if not self.seven_zip_exe:
                    raise RuntimeError("解压 .7z 需要本机 7z.exe，请先选择 7z.exe 路径")
                res = extract_preserving_7z(
                    self.archive_path, self.dst_dir, seven_zip_exe=self.seven_zip_exe
                )
            else:
                res = extract_preserving_zip(
                    self.archive_path,
                    self.dst_dir,
                    progress_cb=lambda c, t, m: self.progress.emit(c, t, m),
                )
            self.finished.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class RestoreWorker(QThread):
    """Restores a saved backup batch."""

    progress = Signal(int, int, str)
    finished = Signal(list)
    error = Signal(str)

    def __init__(self, backup_mgr: BackupManager, batch_id: str) -> None:
        super().__init__()
        self.backup_mgr = backup_mgr
        self.batch_id = batch_id

    def run(self) -> None:
        try:
            res = self.backup_mgr.restore_backup(
                self.batch_id,
                progress_cb=lambda c, t, m: self.progress.emit(c, t, m),
            )
            self.finished.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))
