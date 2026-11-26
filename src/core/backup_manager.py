"""Backup and one-click rollback manager for in-place timestamp modifications."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet
from src.core.win_fs import (
    _win_path,
    atomic_replace,
    clear_protected_attributes,
    datetime_to_filetime,
    filetime_to_datetime,
    get_file_attributes,
    get_file_times,
    is_reparse_or_link,
    restore_file_attributes,
    set_file_attributes,
    set_file_times,
)

logger = logging.getLogger(__name__)
_COPY_CHUNK_SIZE = 1024 * 1024


def _copy_file_with_sha256(src: Path, dst: Path) -> tuple[int, str]:
    """Copy src -> dst in 1 MiB chunks while computing (byte_size, sha256_hex) in one pass."""
    hasher = hashlib.sha256()
    copied = 0
    with open(_win_path(src), "rb") as sf, open(_win_path(dst), "wb") as df:
        while True:
            chunk = sf.read(_COPY_CHUNK_SIZE)
            if not chunk:
                break
            df.write(chunk)
            hasher.update(chunk)
            copied += len(chunk)
    return copied, hasher.hexdigest()


def default_backup_root() -> Path:
    """Return the default persistent backup directory under LOCALAPPDATA."""
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return base / "TimeForge" / "backups"


@dataclass
class BackupBatch:
    """Metadata describing a saved backup batch."""

    batch_id: str
    created_at: str
    description: str
    file_count: int
    dir_count: int
    batch_dir: Path
    total_bytes: int = 0
    file_entries: list[dict] = field(default_factory=list)


class BackupManager:
    """Manages pre-edit backups of file contents, attributes, and NTFS timestamps."""

    def __init__(self, backup_root: Optional[Path] = None) -> None:
        self.backup_root = Path(backup_root) if backup_root else default_backup_root()
        self.backup_root.mkdir(parents=True, exist_ok=True)

    def _validate_batch_id(self, batch_id: str) -> Path:
        """Validate batch_id against path traversal and return the resolved batch directory."""
        if (
            not batch_id
            or batch_id in (".", "..")
            or "/" in batch_id
            or "\\" in batch_id
            or ":" in batch_id
            or ".." in batch_id
        ):
            raise ValueError(f"非法的备份批次标识: {batch_id!r}")
        root_resolved = self.backup_root.resolve()
        batch_dir = (self.backup_root / batch_id).resolve()
        if not batch_dir.is_relative_to(root_resolved) or batch_dir == root_resolved:
            raise ValueError(f"备份批次路径越界: {batch_id!r}")
        return batch_dir

    def create_backup(
        self,
        files: list[Path],
        dirs: Optional[list[Path]] = None,
        description: str = "",
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> BackupBatch:
        """Back up original files, attributes, and Win32 timestamps before in-place editing."""
        unique_files: list[Path] = []
        seen_files: set[str] = set()
        total_bytes = 0
        for fpath in files:
            abs_p = Path(os.path.abspath(os.fspath(fpath)))
            key = os.path.normcase(str(abs_p))
            if key in seen_files:
                continue
            if is_reparse_or_link(abs_p):
                logger.warning("Skipping symlink/junction during backup: %s", abs_p)
                continue
            if not abs_p.is_file():
                continue
            seen_files.add(key)
            unique_files.append(abs_p)
            try:
                total_bytes += os.stat(_win_path(abs_p)).st_size
            except OSError as exc:
                logger.warning("Failed to stat %s before backup: %s", abs_p, exc)

        # Pre-flight disk space check on backup volume
        try:
            free_bytes = shutil.disk_usage(self.backup_root).free
            required_bytes = total_bytes + max(1024 * 1024, total_bytes // 20)
            if total_bytes > 0 and free_bytes < required_bytes:
                need_mb = required_bytes / (1024 * 1024)
                free_mb = free_bytes / (1024 * 1024)
                raise OSError(
                    f"备份目录所在磁盘空间不足：需要约 {need_mb:.1f} MB，当前可用 {free_mb:.1f} MB ({self.backup_root})"
                )
        except OSError as exc:
            if "磁盘空间不足" in str(exc):
                raise
            logger.warning("Failed to query disk usage for %s: %s", self.backup_root, exc)

        now = datetime.now()
        batch_id = f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        batch_dir = self.backup_root / batch_id
        files_dir = batch_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        file_records: list[dict] = []
        dir_records: list[dict] = []
        total_items = len(unique_files)
        total_backed_bytes = 0
        cancelled = False

        try:
            for idx, abs_p in enumerate(unique_files):
                if cancel_flag and cancel_flag():
                    cancelled = True
                    break
                if progress_cb:
                    progress_cb(
                        idx + 1,
                        max(total_items, 1),
                        f"正在备份 ({idx + 1}/{total_items}): {abs_p.name}",
                    )
                # Use short flat backup filename to avoid exceeding Windows MAX_PATH (260)
                rel_name = f"{idx:05d}.bak"
                dst_bak = files_dir / rel_name
                times = get_file_times(abs_p)
                attrs = get_file_attributes(abs_p)
                copied_size, sha256_hex = _copy_file_with_sha256(abs_p, dst_bak)
                total_backed_bytes += copied_size

                file_records.append(
                    {
                        "orig_path": str(abs_p),
                        "backup_rel": rel_name,
                        "size": copied_size,
                        "sha256": sha256_hex,
                        "ctime_ft": datetime_to_filetime(times.created),
                        "mtime_ft": datetime_to_filetime(times.modified),
                        "atime_ft": datetime_to_filetime(times.accessed),
                        "attrs": attrs,
                    }
                )

            if cancelled:
                shutil.rmtree(batch_dir, ignore_errors=True)
                raise InterruptedError("备份已取消")

            seen_dirs: set[str] = set()
            for dpath in dirs or []:
                abs_d = Path(os.path.abspath(os.fspath(dpath)))
                key = os.path.normcase(str(abs_d))
                if key in seen_dirs or is_reparse_or_link(abs_d) or not abs_d.is_dir():
                    continue
                seen_dirs.add(key)
                try:
                    times = get_file_times(abs_d)
                    dir_records.append(
                        {
                            "orig_path": str(abs_d),
                            "ctime_ft": datetime_to_filetime(times.created),
                            "mtime_ft": datetime_to_filetime(times.modified),
                            "atime_ft": datetime_to_filetime(times.accessed),
                        }
                    )
                except OSError as exc:
                    logger.warning("Failed to record dir backup times for %s: %s", abs_d, exc)
                    continue

            created_iso = now.strftime("%Y-%m-%d %H:%M:%S")
            manifest = {
                "batch_id": batch_id,
                "created_at": created_iso,
                "description": description or f"原地修改备份 ({len(file_records)} 个文件)",
                "total_bytes": total_backed_bytes,
                "files": file_records,
                "dirs": dir_records,
            }
            manifest_path = batch_dir / "manifest.json"
            tmp_manifest = batch_dir / f".manifest.{uuid.uuid4().hex[:8]}.tmp"
            tmp_manifest.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            atomic_replace(tmp_manifest, manifest_path)
        except Exception:
            shutil.rmtree(batch_dir, ignore_errors=True)
            raise

        file_entries = [
            {
                "original": rec["orig_path"],
                "size": rec["size"],
                "sha256": rec["sha256"],
            }
            for rec in file_records
        ]
        return BackupBatch(
            batch_id=batch_id,
            created_at=created_iso,
            description=manifest["description"],
            file_count=len(file_records),
            dir_count=len(dir_records),
            batch_dir=batch_dir,
            total_bytes=total_backed_bytes,
            file_entries=file_entries,
        )

    def list_backups(self) -> list[BackupBatch]:
        """List all saved backup batches newest first."""
        batches: list[BackupBatch] = []
        if not self.backup_root.exists():
            return batches
        for child in sorted(self.backup_root.iterdir(), reverse=True):
            if not child.is_dir():
                continue
            manifest_path = child / "manifest.json"
            if not manifest_path.is_file():
                continue
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                raw_files = data.get("files", [])
                file_entries: list[dict] = []
                computed_bytes = 0
                for rec in raw_files:
                    if not isinstance(rec, dict):
                        continue
                    size_val = rec.get("size")
                    if size_val is None:
                        bak_rel = rec.get("backup_rel", "")
                        bak_p = child / "files" / bak_rel if bak_rel else None
                        if bak_p is not None and bak_p.is_file():
                            try:
                                size_val = os.stat(_win_path(bak_p)).st_size
                            except OSError:
                                size_val = 0
                        else:
                            size_val = 0
                    size_int = max(0, int(size_val))
                    computed_bytes += size_int
                    file_entries.append(
                        {
                            "original": str(rec.get("orig_path", "")),
                            "size": size_int,
                            "sha256": str(rec.get("sha256", "")),
                        }
                    )
                total_bytes = int(data.get("total_bytes", computed_bytes))
                batches.append(
                    BackupBatch(
                        batch_id=data.get("batch_id", child.name),
                        created_at=data.get("created_at", ""),
                        description=data.get("description", ""),
                        file_count=len(raw_files),
                        dir_count=len(data.get("dirs", [])),
                        batch_dir=child,
                        total_bytes=total_bytes,
                        file_entries=file_entries,
                    )
                )
            except Exception as exc:
                logger.warning("Skipping corrupt backup manifest %s: %s", manifest_path, exc)
                continue
        return batches

    def get_total_backup_bytes(self) -> int:
        """Return the total disk footprint (in bytes) across all valid backup batches."""
        return sum(b.total_bytes for b in self.list_backups())

    def prune_old_backups(self, keep_latest: int = 10) -> int:
        """Delete oldest backup batches keeping only the newest keep_latest batches."""
        keep = max(0, int(keep_latest))
        batches = self.list_backups()
        to_delete = batches[keep:]
        removed = 0
        for batch in to_delete:
            try:
                self.delete_backup(batch.batch_id)
                removed += 1
            except Exception as exc:
                logger.warning("Failed to prune old backup %s: %s", batch.batch_id, exc)
        return removed

    def cleanup_orphans(self, min_age_seconds: float = 60.0) -> int:
        """Remove incomplete backup directories missing manifest.json (empty or older than min_age_seconds)."""
        if not self.backup_root.exists():
            return 0
        now_ts = time.time()
        removed = 0
        for child in list(self.backup_root.iterdir()):
            if not child.is_dir():
                continue
            if (child / "manifest.json").is_file():
                continue
            try:
                is_empty = not any(child.iterdir())
                age = max(0.0, now_ts - child.stat().st_mtime)
                if is_empty or age >= min_age_seconds:
                    shutil.rmtree(child, ignore_errors=True)
                    if not child.exists():
                        removed += 1
            except OSError as exc:
                logger.warning("Failed to inspect/remove orphan backup dir %s: %s", child, exc)
        return removed

    def restore_backup(
        self,
        batch_id: str,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> list[dict]:
        """Restore file bytes, attributes, and Win32 timestamps from a backup batch."""
        batch_dir = self._validate_batch_id(batch_id)
        manifest_path = batch_dir / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"找不到备份清单: {manifest_path}")

        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        file_records = data.get("files", [])
        dir_records = data.get("dirs", [])
        total = len(file_records) + len(dir_records)
        done = 0
        results: list[dict] = []

        for rec in file_records:
            if cancel_flag and cancel_flag():
                break
            done += 1
            orig = Path(rec["orig_path"])
            bak = batch_dir / "files" / rec["backup_rel"]
            if progress_cb:
                progress_cb(done, max(total, 1), f"还原文件: {orig.name}")
            if not bak.is_file():
                results.append({"path": orig, "success": False, "message": "备份文件缺失"})
                continue

            tmp_restore: Optional[Path] = None
            try:
                orig.parent.mkdir(parents=True, exist_ok=True)
                tmp_restore = orig.parent / f".tf_restore_{uuid.uuid4().hex[:8]}_{orig.name}"
                _copied_size, actual_sha256 = _copy_file_with_sha256(bak, tmp_restore)
                expected_sha256 = str(rec.get("sha256", "")).strip().lower()
                if expected_sha256 and actual_sha256.lower() != expected_sha256:
                    logger.warning(
                        "Backup SHA-256 mismatch for %s (expected %s, got %s); refusing corrupt overwrite.",
                        orig,
                        expected_sha256,
                        actual_sha256,
                    )
                    if tmp_restore.exists():
                        clear_protected_attributes(tmp_restore)
                        tmp_restore.unlink()
                    tmp_restore = None
                    results.append(
                        {
                            "path": orig,
                            "success": False,
                            "message": "备份文件完整性校验失败（SHA-256 不匹配，已跳过以防覆盖损坏数据）",
                        }
                    )
                    continue

                orig_times = TimestampSet(
                    created=filetime_to_datetime(rec["ctime_ft"]),
                    modified=filetime_to_datetime(rec["mtime_ft"]),
                    accessed=filetime_to_datetime(rec["atime_ft"]),
                )
                set_file_times(tmp_restore, orig_times)
                atomic_replace(tmp_restore, orig)
                tmp_restore = None
                set_file_times(orig, orig_times)
                if "attrs" in rec:
                    try:
                        set_file_attributes(orig, int(rec["attrs"]))
                    except OSError as attr_exc:
                        logger.warning("Failed to restore attributes for %s: %s", orig, attr_exc)
                results.append({"path": orig, "success": True, "message": "已还原"})
            except Exception as exc:
                logger.error("Failed to restore backup file %s: %s", orig, exc)
                if tmp_restore is not None and tmp_restore.exists():
                    try:
                        clear_protected_attributes(tmp_restore)
                        tmp_restore.unlink()
                    except OSError:
                        pass
                results.append({"path": orig, "success": False, "message": f"还原失败: {exc}"})

        # Restore directories bottom-up
        for rec in sorted(dir_records, key=lambda r: len(Path(r["orig_path"]).parts), reverse=True):
            if cancel_flag and cancel_flag():
                break
            done += 1
            dpath = Path(rec["orig_path"])
            if progress_cb:
                progress_cb(done, max(total, 1), f"还原目录时间: {dpath.name}")
            if not dpath.is_dir():
                continue
            try:
                orig_times = TimestampSet(
                    created=filetime_to_datetime(rec["ctime_ft"]),
                    modified=filetime_to_datetime(rec["mtime_ft"]),
                    accessed=filetime_to_datetime(rec["atime_ft"]),
                )
                set_file_times(dpath, orig_times)
                results.append({"path": dpath, "success": True, "message": "目录时间已还原"})
            except Exception as exc:
                logger.error("Failed to restore directory times for %s: %s", dpath, exc)
                results.append({"path": dpath, "success": False, "message": f"目录还原失败: {exc}"})

        return results

    def delete_backup(self, batch_id: str) -> None:
        """Delete a stored backup batch permanently."""
        batch_dir = self._validate_batch_id(batch_id)
        if batch_dir.exists() and batch_dir.is_dir():
            shutil.rmtree(batch_dir)
