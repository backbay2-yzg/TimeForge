"""Background QThread workers for non-blocking file inspection, processing, copy, archive, and restore."""

from __future__ import annotations

import inspect
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from PySide6.QtCore import QThread, Signal

if TYPE_CHECKING:
    from src.core.backup_manager import BackupManager
    from src.core.models import (
        CopyOptions,
        CopyPlanEntry,
        FileInspection,
        FilePlanItem,
        ProcessOptions,
        TimeRule,
        TimestampSet,
    )


class _ProgressThrottler:
    """Rate-limits cross-thread progress emissions while always emitting start & completion."""

    def __init__(self, emit_fn: Callable[[int, int, str], None], min_interval_sec: float = 0.05) -> None:
        self._emit = emit_fn
        self._min_interval = min_interval_sec
        self._last_ts = 0.0

    def __call__(self, cur: int, tot: int, msg: str) -> None:
        now = time.monotonic()
        if cur <= 1 or cur >= tot or (now - self._last_ts) >= self._min_interval:
            self._last_ts = now
            self._emit(cur, tot, msg)


def _supports_kwarg(fn: Callable, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def stop_worker(worker: Optional[QThread], timeout_ms: int = 5000) -> bool:
    """Safely block/disconnect signals and cooperatively stop a running QThread worker."""
    if worker is None:
        return True
    try:
        worker.blockSignals(True)
    except RuntimeError:
        return True
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for sig_name in ("progress", "completed", "finished", "error"):
            sig = getattr(worker, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
    try:
        if worker.isRunning():
            worker.requestInterruption()
            return bool(worker.wait(timeout_ms))
        return True
    except RuntimeError:
        return True


class ScanWorker(QThread):
    """Expands dropped paths and inspects NTFS + internal metadata timestamps."""

    progress = Signal(int, int, str)
    completed = Signal(list)
    error = Signal(str)

    def __init__(self, raw_paths: list[Path], old_year_watch: str = "2023") -> None:
        super().__init__()
        self.raw_paths = list(raw_paths)
        self.old_year_watch = old_year_watch
        self.was_cancelled = False

    def run(self) -> None:
        try:
            from src.core.processor import expand_input_paths, inspect_file

            files = expand_input_paths(self.raw_paths)
            total = len(files)
            emit_progress = _ProgressThrottler(self.progress.emit)
            inspections: list[FileInspection] = []
            for idx, fp in enumerate(files, start=1):
                if self.isInterruptionRequested():
                    self.was_cancelled = True
                    break
                emit_progress(idx, max(total, 1), f"检测文件 ({idx}/{total}): {fp.name}")
                inspections.append(inspect_file(fp, old_year_watch=self.old_year_watch))
            self.completed.emit(inspections)
        except Exception as exc:
            self.error.emit(str(exc))


class ProcessWorker(QThread):
    """Executes full-chain batch timestamp modification."""

    progress = Signal(int, int, str)
    completed = Signal(list)
    error = Signal(str)

    def __init__(
        self,
        items: list[FilePlanItem],
        rule: TimeRule,
        options: ProcessOptions,
        backup_mgr: BackupManager,
    ) -> None:
        super().__init__()
        self.items = list(items)
        self.rule = rule
        self.options = options
        self.backup_mgr = backup_mgr
        self.was_cancelled = False

    def run(self) -> None:
        try:
            from src.core.processor import process_batch

            emit_progress = _ProgressThrottler(self.progress.emit)
            results = process_batch(
                self.items,
                self.rule,
                self.options,
                backup_mgr=self.backup_mgr,
                progress_cb=emit_progress,
                cancel_flag=self.isInterruptionRequested,
            )
            self.was_cancelled = self.isInterruptionRequested()
            self.completed.emit(results)
        except Exception as exc:
            self.error.emit(str(exc))


class CopyPlanWorker(QThread):
    """Executes a previewed CopyPlanEntry list with optional metadata sync."""

    progress = Signal(int, int, str)
    completed = Signal(list)
    error = Signal(str)

    def __init__(self, plan: list[CopyPlanEntry], options: CopyOptions) -> None:
        super().__init__()
        self.plan = list(plan)
        self.options = options
        self.was_cancelled = False

    def run(self) -> None:
        try:
            from src.core.copy_engine import execute_copy_plan

            emit_progress = _ProgressThrottler(self.progress.emit)
            res = execute_copy_plan(
                self.plan,
                self.options,
                progress_cb=emit_progress,
                cancel_flag=self.isInterruptionRequested,
            )
            self.was_cancelled = self.isInterruptionRequested()
            self.completed.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class ArchiveCreateWorker(QThread):
    """Creates a timestamp-preserving ZIP (0x000a) or 7z archive."""

    progress = Signal(int, int, str)
    completed = Signal(dict)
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
        self.src_paths = list(src_paths)
        self.dst_archive = dst_archive
        self.fmt = fmt
        self.archive_times = archive_times
        self.preserve_structure = preserve_structure
        self.seven_zip_exe = seven_zip_exe
        self.was_cancelled = False

    def run(self) -> None:
        try:
            from src.core.zip_ntfs import create_preserving_7z, create_preserving_zip

            emit_progress = _ProgressThrottler(self.progress.emit)
            if self.fmt == "7z":
                if not self.seven_zip_exe:
                    raise RuntimeError("未找到可用的 7z.exe")
                kwargs: dict = {
                    "seven_zip_exe": self.seven_zip_exe,
                    "archive_times": self.archive_times,
                }
                if _supports_kwarg(create_preserving_7z, "cancel_flag"):
                    kwargs["cancel_flag"] = self.isInterruptionRequested
                res = create_preserving_7z(self.src_paths, self.dst_archive, **kwargs)
            else:
                res = create_preserving_zip(
                    self.src_paths,
                    self.dst_archive,
                    archive_times=self.archive_times,
                    preserve_structure=self.preserve_structure,
                    progress_cb=emit_progress,
                    cancel_flag=self.isInterruptionRequested,
                )
            self.was_cancelled = bool(res.get("cancelled")) or self.isInterruptionRequested()
            self.completed.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class ArchiveExtractWorker(QThread):
    """Extracts a ZIP or 7z archive restoring full NTFS timestamps."""

    progress = Signal(int, int, str)
    completed = Signal(list)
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
        self.was_cancelled = False

    def run(self) -> None:
        try:
            from src.core.zip_ntfs import extract_preserving_7z, extract_preserving_zip

            emit_progress = _ProgressThrottler(self.progress.emit)
            if self.archive_path.suffix.lower() == ".7z":
                if not self.seven_zip_exe:
                    raise RuntimeError("解压 .7z 需要本机 7z.exe，请先选择 7z.exe 路径")
                kwargs: dict = {"seven_zip_exe": self.seven_zip_exe}
                if _supports_kwarg(extract_preserving_7z, "cancel_flag"):
                    kwargs["cancel_flag"] = self.isInterruptionRequested
                res = extract_preserving_7z(self.archive_path, self.dst_dir, **kwargs)
            else:
                res = extract_preserving_zip(
                    self.archive_path,
                    self.dst_dir,
                    progress_cb=emit_progress,
                    cancel_flag=self.isInterruptionRequested,
                )
            self.was_cancelled = self.isInterruptionRequested()
            self.completed.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))


class RestoreWorker(QThread):
    """Restores a saved backup batch."""

    progress = Signal(int, int, str)
    completed = Signal(list)
    error = Signal(str)

    def __init__(self, backup_mgr: BackupManager, batch_id: str) -> None:
        super().__init__()
        self.backup_mgr = backup_mgr
        self.batch_id = batch_id
        self.was_cancelled = False

    def run(self) -> None:
        try:
            emit_progress = _ProgressThrottler(self.progress.emit)
            res = self.backup_mgr.restore_backup(
                self.batch_id,
                progress_cb=emit_progress,
                cancel_flag=self.isInterruptionRequested,
            )
            self.was_cancelled = self.isInterruptionRequested()
            self.completed.emit(res)
        except Exception as exc:
            self.error.emit(str(exc))
