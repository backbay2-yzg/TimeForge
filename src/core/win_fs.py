"""Windows NTFS filesystem timestamp engine using direct Win32 API calls."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import re
import shutil
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet, ensure_local_dt, get_local_tz

logger = logging.getLogger(__name__)

EPOCH_DIFF_SECONDS = 11644473600
HUNDRED_NS_PER_SEC = 10_000_000
_WIN32_EPOCH_UTC = datetime(1601, 1, 1, tzinfo=timezone.utc)
_MAX_SAFE_UTC = datetime(9999, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
_MAX_FILETIME = (
    (_MAX_SAFE_UTC - _WIN32_EPOCH_UTC).days * 86400
    + (_MAX_SAFE_UTC - _WIN32_EPOCH_UTC).seconds
) * HUNDRED_NS_PER_SEC

FILE_READ_ATTRIBUTES = 0x0080
FILE_WRITE_ATTRIBUTES = 0x0100
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_ATTRIBUTE_READONLY = 0x00000001
FILE_ATTRIBUTE_HIDDEN = 0x00000002
FILE_ATTRIBUTE_SYSTEM = 0x00000004
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_ARCHIVE = 0x00000020
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

_PROTECTED_WRITE_ATTRS = (
    FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM
)
_PRESERVABLE_ATTRS = (
    FILE_ATTRIBUTE_READONLY
    | FILE_ATTRIBUTE_HIDDEN
    | FILE_ATTRIBUTE_SYSTEM
    | FILE_ATTRIBUTE_ARCHIVE
)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_UNC_SANITIZE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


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
    raw = os.fspath(path)
    if raw.startswith("\\\\?\\"):
        return raw
    resolved = os.path.abspath(raw)
    if len(resolved) >= 240:
        if resolved.startswith("\\\\"):
            return "\\\\?\\UNC\\" + resolved[2:]
        return "\\\\?\\" + resolved
    return resolved


def is_reparse_or_link(path: Path) -> bool:
    """Return True if path is a symbolic link, NTFS junction, or directory mount point."""
    try:
        wpath = _win_path(path)
        if os.path.islink(wpath):
            return True
        isjunction_fn = getattr(os.path, "isjunction", None)
        if isjunction_fn is not None and isjunction_fn(wpath):
            return True
        st = os.lstat(wpath)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            tag = getattr(st, "st_reparse_tag", 0)
            if tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT, 0):
                return True
        return False
    except OSError:
        return False


def datetime_to_filetime(dt: datetime) -> int:
    """Convert a datetime (naive assumed local) to a 64-bit Win32 FILETIME integer."""
    if dt.tzinfo is None:
        dt = ensure_local_dt(dt)
    dt_utc = dt.astimezone(timezone.utc)
    delta = dt_utc - _WIN32_EPOCH_UTC
    total_seconds = delta.days * 86400 + delta.seconds
    ft = total_seconds * HUNDRED_NS_PER_SEC + delta.microseconds * 10
    if ft < 0:
        raise ValueError(f"Datetime {dt!r} precedes Win32 FILETIME epoch 1601-01-01.")
    return ft


def filetime_to_datetime(ft: int) -> datetime:
    """Convert a 64-bit Win32 FILETIME integer to a local timezone-aware datetime (DST-aware)."""
    if ft <= 0:
        return ensure_local_dt(datetime(1980, 1, 1))
    if ft > _MAX_FILETIME:
        logger.warning("Clamping out-of-range Win32 FILETIME value: %s", ft)
        ft = _MAX_FILETIME
    total_seconds, rem_100ns = divmod(ft, HUNDRED_NS_PER_SEC)
    microseconds = rem_100ns // 10
    try:
        dt_utc = _WIN32_EPOCH_UTC + timedelta(seconds=total_seconds, microseconds=microseconds)
    except OverflowError:
        logger.warning("Overflow converting Win32 FILETIME %s; clamping to 9999-12-30.", ft)
        dt_utc = _MAX_SAFE_UTC
    try:
        return dt_utc.astimezone()
    except (OSError, ValueError, OverflowError):
        try:
            return dt_utc.astimezone(get_local_tz())
        except OverflowError:
            return datetime(9999, 12, 30, 0, 0, 0, tzinfo=get_local_tz())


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


def clear_protected_attributes(path: Path) -> Optional[int]:
    """Clear READONLY|HIDDEN|SYSTEM if set; return original attributes bitmask if modified."""
    try:
        orig_attrs = get_file_attributes(path)
    except OSError:
        return None
    if orig_attrs & _PROTECTED_WRITE_ATTRS:
        try:
            set_file_attributes(path, orig_attrs & ~_PROTECTED_WRITE_ATTRS)
            return orig_attrs
        except OSError as exc:
            logger.warning("Failed to clear protected attributes on %s: %s", path, exc)
    return None


def restore_file_attributes(path: Path, orig_attrs: Optional[int]) -> None:
    """Restore previously saved Win32 file attributes."""
    if orig_attrs is None:
        return
    try:
        set_file_attributes(path, orig_attrs)
    except OSError as exc:
        logger.warning("Failed to restore attributes on %s: %s", path, exc)


def preserve_file_attributes(src_attrs: Optional[int], dst_path: Path) -> None:
    """Copy preservable Win32 attributes (READONLY|HIDDEN|SYSTEM) from src_attrs onto dst_path."""
    if src_attrs is None:
        return
    extra = src_attrs & _PROTECTED_WRITE_ATTRS
    if not extra:
        return
    try:
        cur = get_file_attributes(dst_path)
        set_file_attributes(dst_path, cur | extra)
    except OSError as exc:
        logger.warning("Failed to preserve attributes on %s: %s", dst_path, exc)


def atomic_replace(tmp_path: Path, dst_path: Path) -> None:
    """Atomically replace dst_path with tmp_path, clearing protected attributes on dst if needed."""
    cleared_dst = clear_protected_attributes(dst_path) if dst_path.exists() else None
    try:
        os.replace(_win_path(tmp_path), _win_path(dst_path))
    except OSError:
        if cleared_dst is not None and dst_path.exists():
            restore_file_attributes(dst_path, cleared_dst)
        raise


def validate_path_within_root(dst: Path, root: Path) -> Path:
    """Ensure dst stays strictly inside (or equal to) root; raise ValueError on escape."""
    abs_root = Path(os.path.abspath(os.fspath(root)))
    abs_dst = Path(os.path.abspath(os.fspath(dst)))
    if not abs_dst.is_relative_to(abs_root):
        raise ValueError(f"目标路径越界逃逸输出目录: {abs_dst} (根目录: {abs_root})")
    return abs_dst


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
    orig_attrs = clear_protected_attributes(path)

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
        restore_file_attributes(path, orig_attrs)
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
        restore_file_attributes(path, orig_attrs)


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


def _sanitize_drive_prefix(drive_key: str) -> Optional[Path]:
    """Convert a drive letter or UNC share root into a safe relative folder segment."""
    if not drive_key:
        return None
    if drive_key.startswith("\\\\"):
        parts = [seg for seg in drive_key.lstrip("\\").split("\\") if seg]
        cleaned = "_".join(_UNC_SANITIZE_RE.sub("_", seg).strip(". ") for seg in parts)
        cleaned = cleaned or "SHARE"
        return Path(f"UNC_{cleaned}")
    letter = _UNC_SANITIZE_RE.sub("", drive_key.rstrip(":")).strip(". ")
    return Path(letter) if letter else None


def compute_relative_mappings(paths: list[Path], preserve_structure: bool = True) -> list[tuple[Path, Path]]:
    """Compute (source_path, relative_target_path) mappings preserving exact input order."""
    resolved = [Path(os.path.abspath(os.fspath(p))) for p in paths]
    if not resolved:
        return []
    if not preserve_structure:
        used: set[str] = set()
        return [(p, Path(make_unique_name(p.name, p.is_dir(), used))) for p in resolved]

    if len(resolved) == 1:
        p = resolved[0]
        return [(p, Path(p.name))]

    # Group (orig_index, path) by drive while preserving exact input ordering in output.
    drives: dict[str, list[tuple[int, Path]]] = {}
    for idx, p in enumerate(resolved):
        drives.setdefault(p.drive.upper(), []).append((idx, p))

    ordered_out: list[Optional[tuple[Path, Path]]] = [None] * len(resolved)
    multi_drive = len(drives) > 1
    for drive_key, group in drives.items():
        prefix = _sanitize_drive_prefix(drive_key) if multi_drive else None
        if len(group) == 1:
            idx, p = group[0]
            rel = Path(p.name)
            if prefix is not None:
                rel = prefix / rel
            ordered_out[idx] = (p, rel)
            continue

        parent_strs = [os.path.dirname(os.fspath(p)) for _idx, p in group]
        common = Path(os.path.commonpath(parent_strs))
        for idx, p in group:
            rel = p.relative_to(common)
            if prefix is not None:
                rel = prefix / rel
            ordered_out[idx] = (p, rel)

    return [item for item in ordered_out if item is not None]


def copy_preserving_timestamps(
    src_paths: list[Path],
    dst_root: Path,
    preserve_structure: bool = True,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> list[dict]:
    """Copy files and folders to dst_root while preserving NTFS creation, modification, and access times."""
    dst_root = Path(os.path.abspath(os.fspath(dst_root)))
    dst_root.mkdir(parents=True, exist_ok=True)

    # Expand directories and collect work items (skipping symlinks/junctions).
    work_files: list[tuple[Path, Path]] = []
    dir_records: dict[Path, tuple[Path, TimestampSet]] = {}  # dst_dir -> (src_dir, times)
    seen_srcs: set[str] = set()

    base_mappings = compute_relative_mappings(src_paths, preserve_structure=preserve_structure)
    for src_item, rel_base in base_mappings:
        if not src_item.exists() or is_reparse_or_link(src_item):
            if is_reparse_or_link(src_item):
                logger.warning("Skipping symlink/junction during copy: %s", src_item)
            continue
        if src_item.is_file():
            skey = os.path.normcase(str(src_item))
            if skey in seen_srcs:
                continue
            seen_srcs.add(skey)
            dst_file = validate_path_within_root(dst_root / rel_base, dst_root)
            work_files.append((src_item, dst_file))
            # Record parent directories if preserving structure and src parent exists
            if preserve_structure:
                cur_src = src_item.parent
                cur_dst = dst_file.parent
                while cur_dst != dst_root and cur_src != cur_src.parent:
                    if cur_dst not in dir_records and cur_src.exists():
                        try:
                            dir_records[cur_dst] = (cur_src, get_file_times(cur_src))
                        except OSError as exc:
                            logger.warning("Failed to read dir times for %s: %s", cur_src, exc)
                    cur_src = cur_src.parent
                    cur_dst = cur_dst.parent
        elif src_item.is_dir():
            dst_base_dir = validate_path_within_root(dst_root / rel_base, dst_root)
            if dst_root == src_item or dst_root.is_relative_to(src_item):
                raise ValueError(f"目标目录不能位于源目录内部: {dst_root}")
            try:
                dir_records[dst_base_dir] = (src_item, get_file_times(src_item))
            except OSError as exc:
                logger.warning("Failed to read dir times for %s: %s", src_item, exc)
            for root_str, dirnames, filenames in os.walk(src_item, followlinks=False):
                root_p = Path(root_str)
                # Prune symlink/junction subdirectories so os.walk never recurses outside
                kept_dirs: list[str] = []
                for dname in dirnames:
                    sd = root_p / dname
                    if is_reparse_or_link(sd):
                        logger.warning("Skipping symlink/junction directory: %s", sd)
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                rel_sub = root_p.relative_to(src_item)
                target_dir = dst_base_dir if str(rel_sub) == "." else dst_base_dir / rel_sub
                if target_dir not in dir_records:
                    try:
                        dir_records[target_dir] = (root_p, get_file_times(root_p))
                    except OSError as exc:
                        logger.warning("Failed to read dir times for %s: %s", root_p, exc)
                for dname in dirnames:
                    sd = root_p / dname
                    dd = target_dir / dname
                    if dd not in dir_records:
                        try:
                            dir_records[dd] = (sd, get_file_times(sd))
                        except OSError as exc:
                            logger.warning("Failed to read dir times for %s: %s", sd, exc)
                for fname in filenames:
                    sf = root_p / fname
                    if is_reparse_or_link(sf):
                        logger.warning("Skipping symlink file: %s", sf)
                        continue
                    skey = os.path.normcase(str(sf))
                    if skey in seen_srcs:
                        continue
                    seen_srcs.add(skey)
                    work_files.append((sf, target_dir / fname))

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
        try:
            src_attrs = get_file_attributes(src_file)
        except OSError:
            src_attrs = None
        tmp_file = dst_file.parent / f".tf_cp_{uuid.uuid4().hex[:8]}_{dst_file.name}"
        try:
            shutil.copyfile(_win_path(src_file), _win_path(tmp_file))
            set_file_times(tmp_file, orig_times)
            atomic_replace(tmp_file, dst_file)
            set_file_times(dst_file, orig_times)
            preserve_file_attributes(src_attrs, dst_file)
        except Exception:
            if tmp_file.exists():
                try:
                    clear_protected_attributes(tmp_file)
                    tmp_file.unlink()
                except OSError:
                    pass
            raise
        verified_times = get_file_times(dst_file)
        results.append(
            {
                "src": src_file,
                "dst": dst_file,
                "is_dir": False,
                "orig_times": orig_times,
                "dst_times": verified_times,
                "matched": (
                    abs((orig_times.created - verified_times.created).total_seconds()) < 2.0
                    and abs((orig_times.modified - verified_times.modified).total_seconds()) < 2.0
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
                    abs((orig_times.created - verified_times.created).total_seconds()) < 2.0
                    and abs((orig_times.modified - verified_times.modified).total_seconds()) < 2.0
                ),
            }
        )

    return results
