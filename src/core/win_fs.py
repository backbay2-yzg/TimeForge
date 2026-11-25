"""Windows NTFS filesystem timestamp engine using direct Win32 API calls."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet, get_local_tz

EPOCH_DIFF_SECONDS = 11644473600
HUNDRED_NS_PER_SEC = 10_000_000
_WIN32_EPOCH_UTC = datetime(1601, 1, 1, tzinfo=timezone.utc)

FILE_READ_ATTRIBUTES = 0x0080
FILE_WRITE_ATTRIBUTES = 0x0100
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_READONLY = 0x00000001
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE

_kernel32.GetFileTime.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME),
]
_kernel32.GetFileTime.restype = wintypes.BOOL

_kernel32.SetFileTime.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME),
]
_kernel32.SetFileTime.restype = wintypes.BOOL

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetFileAttributesW.restype = wintypes.DWORD

_kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
_kernel32.SetFileAttributesW.restype = wintypes.BOOL


def _win_path(path: Path) -> str:
    """Convert path to extended-length Windows path string if needed."""
    resolved = os.path.abspath(os.fspath(path))
    if len(resolved) >= 240 and not resolved.startswith("\\\\?\\"):
        if resolved.startswith("\\\\"):
            return "\\\\?\\UNC\\" + resolved[2:]
        return "\\\\?\\" + resolved
    return resolved


def datetime_to_filetime(dt: datetime) -> int:
    """Convert a datetime (naive assumed local) to a 64-bit Win32 FILETIME integer."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_local_tz())
    dt_utc = dt.astimezone(timezone.utc)
    delta = dt_utc - _WIN32_EPOCH_UTC
    total_seconds = delta.days * 86400 + delta.seconds
    ft = total_seconds * HUNDRED_NS_PER_SEC + delta.microseconds * 10
    if ft < 0:
        raise ValueError(f"Datetime {dt!r} precedes Win32 FILETIME epoch 1601-01-01.")
    return ft


def filetime_to_datetime(ft: int) -> datetime:
    """Convert a 64-bit Win32 FILETIME integer to a local timezone-aware datetime."""
    if ft <= 0:
        return datetime(1980, 1, 1, tzinfo=get_local_tz())
    total_seconds, rem_100ns = divmod(ft, HUNDRED_NS_PER_SEC)
    microseconds = rem_100ns // 10
    dt_utc = _WIN32_EPOCH_UTC + timedelta(seconds=total_seconds, microseconds=microseconds)
    return dt_utc.astimezone(get_local_tz())


def _ft_to_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _int_to_ft(val: int) -> _FILETIME:
    return _FILETIME(val & 0xFFFFFFFF, (val >> 32) & 0xFFFFFFFF)


def get_file_attributes(path: Path) -> int:
    """Return Win32 file attributes bitmask."""
    wpath = _win_path(path)
    attrs = _kernel32.GetFileAttributesW(wpath)
    if attrs == INVALID_FILE_ATTRIBUTES:
        err = ctypes.get_last_error()
        raise OSError(err, ctypes.FormatError(err), str(path))
    return int(attrs)


def set_file_attributes(path: Path, attrs: int) -> None:
    """Set Win32 file attributes bitmask."""
    wpath = _win_path(path)
    if not _kernel32.SetFileAttributesW(wpath, attrs):
        err = ctypes.get_last_error()
        raise OSError(err, ctypes.FormatError(err), str(path))


def get_file_times(path: Path) -> TimestampSet:
    """Read exact NTFS created, modified, and accessed timestamps for a file or directory."""
    wpath = _win_path(path)
    share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    handle = _kernel32.CreateFileW(
        wpath,
        FILE_READ_ATTRIBUTES,
        share,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        raise OSError(err, ctypes.FormatError(err), str(path))
    try:
        ctime = _FILETIME()
        atime = _FILETIME()
        mtime = _FILETIME()
        if not _kernel32.GetFileTime(handle, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime)):
            err = ctypes.get_last_error()
            raise OSError(err, ctypes.FormatError(err), str(path))
        return TimestampSet(
            created=filetime_to_datetime(_ft_to_int(ctime)),
            modified=filetime_to_datetime(_ft_to_int(mtime)),
            accessed=filetime_to_datetime(_ft_to_int(atime)),
        )
    finally:
        _kernel32.CloseHandle(handle)


def set_file_times(path: Path, times: TimestampSet) -> None:
    """Set exact NTFS created, modified, and accessed timestamps on a file or directory."""
    wpath = _win_path(path)
    orig_attrs: Optional[int] = None
    cleared_readonly = False
    try:
        orig_attrs = get_file_attributes(path)
        if orig_attrs & FILE_ATTRIBUTE_READONLY:
            set_file_attributes(path, orig_attrs & ~FILE_ATTRIBUTE_READONLY)
            cleared_readonly = True
    except OSError:
        orig_attrs = None

    share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    handle = _kernel32.CreateFileW(
        wpath,
        FILE_WRITE_ATTRIBUTES,
        share,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if cleared_readonly and orig_attrs is not None:
            try:
                set_file_attributes(path, orig_attrs)
            except OSError:
                pass
        raise OSError(err, ctypes.FormatError(err), str(path))
    try:
        ctime = _int_to_ft(datetime_to_filetime(times.created))
        atime = _int_to_ft(datetime_to_filetime(times.accessed))
        mtime = _int_to_ft(datetime_to_filetime(times.modified))
        if not _kernel32.SetFileTime(handle, ctypes.byref(ctime), ctypes.byref(atime), ctypes.byref(mtime)):
            err = ctypes.get_last_error()
            raise OSError(err, ctypes.FormatError(err), str(path))
    finally:
        _kernel32.CloseHandle(handle)
        if cleared_readonly and orig_attrs is not None:
            try:
                set_file_attributes(path, orig_attrs)
            except OSError:
                pass


def make_unique_name(name: str, is_dir: bool, used_keys: set[str]) -> str:
    """Return a case-insensitive unique filename or directory name within used_keys."""
    cand = name
    key = os.path.normcase(cand)
    if key not in used_keys:
        used_keys.add(key)
        return cand

    stem, suffix = (name, "") if is_dir else os.path.splitext(name)
    idx = 2
    while True:
        cand = f"{stem} ({idx}){suffix}"
        key = os.path.normcase(cand)
        if key not in used_keys:
            used_keys.add(key)
            return cand
        idx += 1


def compute_relative_mappings(paths: list[Path], preserve_structure: bool = True) -> list[tuple[Path, Path]]:
    """Compute (source_path, relative_target_path) mappings handling single/multi drives cleanly."""
    resolved = [Path(os.path.abspath(os.fspath(p))) for p in paths]
    if not resolved:
        return []
    if not preserve_structure:
        used: set[str] = set()
        return [(p, Path(make_unique_name(p.name, p.is_dir(), used))) for p in resolved]

    if len(resolved) == 1:
        p = resolved[0]
        return [(p, Path(p.name))]

    # Group by drive (e.g. 'D:' or UNC share) to safely compute os.path.commonpath per drive.
    drives: dict[str, list[Path]] = {}
    for p in resolved:
        drives.setdefault(p.drive.upper(), []).append(p)

    mappings: list[tuple[Path, Path]] = []
    multi_drive = len(drives) > 1
    for drive_key, group in drives.items():
        if len(group) == 1:
            p = group[0]
            rel = Path(p.name)
            if multi_drive and drive_key:
                rel = Path(drive_key.rstrip(":")) / rel
            mappings.append((p, rel))
            continue

        parent_strs = [os.path.dirname(os.fspath(p)) for p in group]
        common = Path(os.path.commonpath(parent_strs))
        for p in group:
            rel = p.relative_to(common)
            if multi_drive and drive_key:
                rel = Path(drive_key.rstrip(":")) / rel
            mappings.append((p, rel))
    return mappings


def copy_preserving_timestamps(
    src_paths: list[Path],
    dst_root: Path,
    preserve_structure: bool = True,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> list[dict]:
    """Copy files and folders to dst_root while preserving NTFS creation, modification, and access times."""
    dst_root = Path(os.path.abspath(os.fspath(dst_root)))
    dst_root.mkdir(parents=True, exist_ok=True)

    # Expand directories and collect work items.
    work_files: list[tuple[Path, Path]] = []
    dir_records: dict[Path, tuple[Path, TimestampSet]] = {}  # dst_dir -> (src_dir, times)

    base_mappings = compute_relative_mappings(src_paths, preserve_structure=preserve_structure)
    for src_item, rel_base in base_mappings:
        if not src_item.exists():
            continue
        if src_item.is_file():
            dst_file = dst_root / rel_base
            work_files.append((src_item, dst_file))
            # Record parent directories if preserving structure and src parent exists
            if preserve_structure:
                cur_src = src_item.parent
                cur_dst = dst_file.parent
                while cur_dst != dst_root and cur_src != cur_src.parent:
                    if cur_dst not in dir_records and cur_src.exists():
                        try:
                            dir_records[cur_dst] = (cur_src, get_file_times(cur_src))
                        except OSError:
                            pass
                    cur_src = cur_src.parent
                    cur_dst = cur_dst.parent
        elif src_item.is_dir():
            dst_base_dir = dst_root / rel_base
            try:
                dir_records[dst_base_dir] = (src_item, get_file_times(src_item))
            except OSError:
                pass
            for root_str, dirnames, filenames in os.walk(src_item):
                root_p = Path(root_str)
                rel_sub = root_p.relative_to(src_item)
                target_dir = dst_base_dir if str(rel_sub) == "." else dst_base_dir / rel_sub
                if target_dir not in dir_records:
                    try:
                        dir_records[target_dir] = (root_p, get_file_times(root_p))
                    except OSError:
                        pass
                for dname in dirnames:
                    sd = root_p / dname
                    dd = target_dir / dname
                    try:
                        dir_records[dd] = (sd, get_file_times(sd))
                    except OSError:
                        pass
                for fname in filenames:
                    work_files.append((root_p / fname, target_dir / fname))

    # Create all destination directories first.
    for dst_dir in sorted(dir_records.keys(), key=lambda p: len(p.parts)):
        dst_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    total = len(work_files) + len(dir_records)
    done = 0

    for src_file, dst_file in work_files:
        done += 1
        if progress_cb:
            progress_cb(done, max(total, 1), f"复制文件: {src_file.name}")
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        orig_times = get_file_times(src_file)
        shutil.copyfile(src_file, dst_file)
        set_file_times(dst_file, orig_times)
        verified_times = get_file_times(dst_file)
        results.append(
            {
                "src": src_file,
                "dst": dst_file,
                "is_dir": False,
                "orig_times": orig_times,
                "dst_times": verified_times,
                "matched": (
                    abs((orig_times.created - verified_times.created).total_seconds()) < 1.0
                    and abs((orig_times.modified - verified_times.modified).total_seconds()) < 1.0
                ),
            }
        )

    # Apply directory timestamps bottom-up (deepest paths first) so parent LastWriteTime isn't clobbered.
    for dst_dir in sorted(dir_records.keys(), key=lambda p: len(p.parts), reverse=True):
        done += 1
        src_dir, orig_times = dir_records[dst_dir]
        if progress_cb:
            progress_cb(done, max(total, 1), f"同步目录时间: {dst_dir.name}")
        set_file_times(dst_dir, orig_times)
        verified_times = get_file_times(dst_dir)
        results.append(
            {
                "src": src_dir,
                "dst": dst_dir,
                "is_dir": True,
                "orig_times": orig_times,
                "dst_times": verified_times,
                "matched": (
                    abs((orig_times.created - verified_times.created).total_seconds()) < 1.0
                    and abs((orig_times.modified - verified_times.modified).total_seconds()) < 1.0
                ),
            }
        )

    return results
