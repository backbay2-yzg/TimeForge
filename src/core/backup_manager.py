"""Backup and one-click rollback manager for in-place timestamp modifications."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet
from src.core.win_fs import (
    datetime_to_filetime,
    filetime_to_datetime,
    get_file_attributes,
    get_file_times,
    set_file_attributes,
    set_file_times,
)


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


class BackupManager:
    """Manages pre-edit backups of file contents, attributes, and NTFS timestamps."""

    def __init__(self, backup_root: Optional[Path] = None) -> None:
        self.backup_root = Path(backup_root) if backup_root else default_backup_root()
        self.backup_root.mkdir(parents=True, exist_ok=True)

    def create_backup(
        self,
        files: list[Path],
        dirs: Optional[list[Path]] = None,
        description: str = "",
    ) -> BackupBatch:
        """Back up original files, attributes, and Win32 timestamps before in-place editing."""
        now = datetime.now()
        batch_id = f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        batch_dir = self.backup_root / batch_id
        files_dir = batch_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        file_records: list[dict] = []
        seen_files: set[str] = set()
        for idx, fpath in enumerate(files):
            abs_p = Path(os.path.abspath(os.fspath(fpath)))
            key = os.path.normcase(str(abs_p))
            if key in seen_files or not abs_p.is_file():
                continue
            seen_files.add(key)

            rel_name = f"{idx:05d}_{abs_p.name}"
            dst_bak = files_dir / rel_name
            times = get_file_times(abs_p)
            attrs = get_file_attributes(abs_p)
            shutil.copyfile(abs_p, dst_bak)

            file_records.append(
                {
                    "orig_path": str(abs_p),
                    "backup_rel": rel_name,
                    "ctime_ft": datetime_to_filetime(times.created),
                    "mtime_ft": datetime_to_filetime(times.modified),
                    "atime_ft": datetime_to_filetime(times.accessed),
                    "attrs": attrs,
                }
            )

        dir_records: list[dict] = []
        seen_dirs: set[str] = set()
        for dpath in dirs or []:
            abs_d = Path(os.path.abspath(os.fspath(dpath)))
            key = os.path.normcase(str(abs_d))
            if key in seen_dirs or not abs_d.is_dir():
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
            except OSError:
                continue

        created_iso = now.strftime("%Y-%m-%d %H:%M:%S")
        manifest = {
            "batch_id": batch_id,
            "created_at": created_iso,
            "description": description or f"原地修改备份 ({len(file_records)} 个文件)",
            "files": file_records,
            "dirs": dir_records,
        }
        (batch_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return BackupBatch(
            batch_id=batch_id,
            created_at=created_iso,
            description=manifest["description"],
            file_count=len(file_records),
            dir_count=len(dir_records),
            batch_dir=batch_dir,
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
                batches.append(
                    BackupBatch(
                        batch_id=data.get("batch_id", child.name),
                        created_at=data.get("created_at", ""),
                        description=data.get("description", ""),
                        file_count=len(data.get("files", [])),
                        dir_count=len(data.get("dirs", [])),
                        batch_dir=child,
                    )
                )
            except Exception:
                continue
        return batches

    def restore_backup(
        self,
        batch_id: str,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
    ) -> list[dict]:
        """Restore file bytes, attributes, and Win32 timestamps from a backup batch."""
        batch_dir = self.backup_root / batch_id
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
            done += 1
            orig = Path(rec["orig_path"])
            bak = batch_dir / "files" / rec["backup_rel"]
            if progress_cb:
                progress_cb(done, max(total, 1), f"还原文件: {orig.name}")
            if not bak.is_file():
                results.append({"path": orig, "success": False, "message": "备份文件缺失"})
                continue
            orig.parent.mkdir(parents=True, exist_ok=True)
            # Clear readonly if destination is currently readonly
            try:
                cur_attrs = get_file_attributes(orig)
                if cur_attrs & 0x1:
                    set_file_attributes(orig, cur_attrs & ~0x1)
            except OSError:
                pass
            shutil.copyfile(bak, orig)
            orig_times = TimestampSet(
                created=filetime_to_datetime(rec["ctime_ft"]),
                modified=filetime_to_datetime(rec["mtime_ft"]),
                accessed=filetime_to_datetime(rec["atime_ft"]),
            )
            set_file_times(orig, orig_times)
            if "attrs" in rec:
                try:
                    set_file_attributes(orig, int(rec["attrs"]))
                except OSError:
                    pass
            results.append({"path": orig, "success": True, "message": "已还原"})

        # Restore directories bottom-up
        for rec in sorted(dir_records, key=lambda r: len(Path(r["orig_path"]).parts), reverse=True):
            done += 1
            dpath = Path(rec["orig_path"])
            if progress_cb:
                progress_cb(done, max(total, 1), f"还原目录时间: {dpath.name}")
            if not dpath.is_dir():
                continue
            orig_times = TimestampSet(
                created=filetime_to_datetime(rec["ctime_ft"]),
                modified=filetime_to_datetime(rec["mtime_ft"]),
                accessed=filetime_to_datetime(rec["atime_ft"]),
            )
            set_file_times(dpath, orig_times)
            results.append({"path": dpath, "success": True, "message": "目录时间已还原"})

        return results

    def delete_backup(self, batch_id: str) -> None:
        """Delete a stored backup batch permanently."""
        batch_dir = self.backup_root / batch_id
        if batch_dir.exists() and batch_dir.is_dir():
            shutil.rmtree(batch_dir)
