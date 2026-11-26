"""NTFS timestamp-preserving ZIP (0x000a + 0x5455) and optional 7-Zip integration."""

from __future__ import annotations

import logging
import os
import shutil
import struct
import subprocess
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet, ensure_local_dt, get_local_tz
from src.core.win_fs import (
    _win_path,
    atomic_replace,
    clear_protected_attributes,
    compute_relative_mappings,
    datetime_to_filetime,
    filetime_to_datetime,
    get_file_times,
    is_reparse_or_link,
    set_file_times,
)

logger = logging.getLogger(__name__)

ZIP64_EXTRA_ID = 0x0001
NTFS_EXTRA_ID = 0x000A
UNIX_EXTRA_ID = 0x000D
UT_EXTRA_ID = 0x5455
UX_EXTRA_ID = 0x5855
_STRIPPED_EXTRA_IDS = (
    ZIP64_EXTRA_ID,
    NTFS_EXTRA_ID,
    UNIX_EXTRA_ID,
    UT_EXTRA_ID,
    UX_EXTRA_ID,
)

_UNIX_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_INT32_MIN = -0x80000000
_INT32_MAX = 0x7FFFFFFF
_WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_CHUNK_SIZE = 1024 * 1024


def dt_to_dos_tuple(dt: datetime) -> tuple[int, int, int, int, int, int]:
    """Convert a datetime to a DOS ZIP date_time 6-tuple clamped to [1980, 2107]."""
    local_dt = ensure_local_dt(dt)
    if local_dt.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if local_dt.year > 2107:
        return (2107, 12, 31, 23, 59, 58)
    # DOS time has 2-second granularity; round down to even second cleanly.
    return (
        local_dt.year,
        local_dt.month,
        local_dt.day,
        local_dt.hour,
        local_dt.minute,
        local_dt.second & ~1,
    )


def dos_tuple_to_dt(date_time: tuple[int, int, int, int, int, int]) -> datetime:
    """Convert a ZIP DOS date_time tuple to a local timezone-aware datetime."""
    try:
        y, mo, d, h, mi, s = date_time
        return ensure_local_dt(datetime(y, mo, d, h, mi, s))
    except ValueError:
        return ensure_local_dt(datetime(1980, 1, 1, 0, 0, 0))


def build_ntfs_extra(times: TimestampSet) -> bytes:
    """Build compliant NTFS (0x000a) + Extended Timestamp (0x5455, when in int32 range) bytes."""
    mtime_ft = datetime_to_filetime(times.modified)
    atime_ft = datetime_to_filetime(times.accessed)
    ctime_ft = datetime_to_filetime(times.created)
    ntfs_block = struct.pack(
        "<HHIHHQQQ",
        NTFS_EXTRA_ID,
        32,
        0,
        0x0001,
        24,
        mtime_ft,
        atime_ft,
        ctime_ft,
    )
    unix_mtime = int((times.modified.astimezone(timezone.utc) - _UNIX_EPOCH_UTC).total_seconds())
    if _INT32_MIN <= unix_mtime <= _INT32_MAX:
        ut_block = struct.pack("<HHBi", UT_EXTRA_ID, 5, 0x01, unix_mtime)
        return ntfs_block + ut_block
    return ntfs_block


def strip_time_extras(extra: bytes) -> bytes:
    """Remove existing timestamp & stale ZIP64 extra blocks while preserving other extra fields."""
    if not extra:
        return b""
    out = bytearray()
    pos = 0
    n = len(extra)
    while pos + 4 <= n:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        end = pos + 4 + data_size
        if end > n:
            break
        if header_id not in _STRIPPED_EXTRA_IDS:
            out.extend(extra[pos:end])
        pos = end
    return bytes(out)


def _unix_seconds_to_local_dt(ts: int) -> datetime:
    """Convert signed Unix epoch seconds to local timezone-aware datetime safely on Windows."""
    dt_utc = _UNIX_EPOCH_UTC + timedelta(seconds=ts)
    try:
        return dt_utc.astimezone()
    except (OSError, ValueError, OverflowError):
        return dt_utc.astimezone(get_local_tz())


def parse_zip_extra_times(extra: bytes) -> Optional[TimestampSet]:
    """Parse timestamps from ZIP extra field bytes (preferring 0x000a, fallback 0x5455)."""
    if not extra:
        return None
    ut_mtime: Optional[datetime] = None
    ut_atime: Optional[datetime] = None
    ut_ctime: Optional[datetime] = None

    pos = 0
    n = len(extra)
    while pos + 4 <= n:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        data_start = pos + 4
        data_end = data_start + data_size
        if data_end > n:
            break
        block = extra[data_start:data_end]

        if header_id == NTFS_EXTRA_ID and len(block) >= 8:
            sub_pos = 4  # Skip 4-byte reserved field
            while sub_pos + 4 <= len(block):
                tag, tag_size = struct.unpack_from("<HH", block, sub_pos)
                sub_start = sub_pos + 4
                sub_end = sub_start + tag_size
                if sub_end > len(block):
                    break
                if tag == 0x0001 and tag_size >= 24:
                    mtime_ft, atime_ft, ctime_ft = struct.unpack_from("<QQQ", block, sub_start)
                    return TimestampSet(
                        created=filetime_to_datetime(ctime_ft),
                        modified=filetime_to_datetime(mtime_ft),
                        accessed=filetime_to_datetime(atime_ft),
                    )
                sub_pos = sub_end

        elif header_id == UT_EXTRA_ID and len(block) >= 1:
            flags = block[0]
            offset = 1
            if (flags & 0x01) and offset + 4 <= len(block):
                ts = struct.unpack_from("<i", block, offset)[0]
                ut_mtime = _unix_seconds_to_local_dt(ts)
                offset += 4
            if (flags & 0x02) and offset + 4 <= len(block):
                ts = struct.unpack_from("<i", block, offset)[0]
                ut_atime = _unix_seconds_to_local_dt(ts)
                offset += 4
            if (flags & 0x04) and offset + 4 <= len(block):
                ts = struct.unpack_from("<i", block, offset)[0]
                ut_ctime = _unix_seconds_to_local_dt(ts)

        pos = data_end

    if ut_mtime or ut_atime or ut_ctime:
        m = ut_mtime or ut_ctime or ut_atime
        assert m is not None
        c = ut_ctime or m
        a = ut_atime or m
        return TimestampSet(created=c, modified=m, accessed=a)
    return None


def _collect_archive_entries(
    src_paths: list[Path], preserve_structure: bool = True
) -> tuple[list[tuple[Path, str, TimestampSet]], list[tuple[Path, str, TimestampSet]]]:
    """Collect deduplicated (src_path, arcname_posix, TimestampSet) for directories and files."""
    dirs: dict[str, tuple[Path, TimestampSet]] = {}
    files: list[tuple[Path, str, TimestampSet]] = []
    seen_srcs: set[str] = set()
    seen_arcs: set[str] = set()

    mappings = compute_relative_mappings(src_paths, preserve_structure=preserve_structure)
    for src_item, rel_base in mappings:
        if is_reparse_or_link(src_item):
            logger.warning("Skipping symlink/junction during archive collection: %s", src_item)
            continue
        if not src_item.exists():
            continue
        if src_item.is_file():
            skey = os.path.normcase(str(src_item))
            arc_str = rel_base.as_posix()
            akey = arc_str.lower()
            if skey in seen_srcs or akey in seen_arcs:
                continue
            seen_srcs.add(skey)
            seen_arcs.add(akey)
            files.append((src_item, arc_str, get_file_times(src_item)))
            # Record intermediate directory timestamps when preserving structure
            if preserve_structure and len(rel_base.parts) > 1:
                cur_src = src_item.parent
                cur_rel = rel_base.parent
                while str(cur_rel) not in ("", "."):
                    dir_arc = cur_rel.as_posix().rstrip("/") + "/"
                    if dir_arc not in dirs and cur_src.exists():
                        try:
                            dirs[dir_arc] = (cur_src, get_file_times(cur_src))
                        except OSError as exc:
                            logger.warning("Failed to read dir times for %s: %s", cur_src, exc)
                    cur_src = cur_src.parent
                    cur_rel = cur_rel.parent
        elif src_item.is_dir():
            base_arc = rel_base.as_posix().rstrip("/") + "/"
            if base_arc not in dirs:
                dirs[base_arc] = (src_item, get_file_times(src_item))
            for root_str, dirnames, filenames in os.walk(src_item, followlinks=False):
                root_p = Path(root_str)
                kept_dirs: list[str] = []
                for dname in dirnames:
                    sd = root_p / dname
                    if is_reparse_or_link(sd):
                        logger.warning("Skipping symlink/junction directory in archive walk: %s", sd)
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                rel_sub = root_p.relative_to(src_item)
                cur_arc_dir = (
                    rel_base if str(rel_sub) == "." else (rel_base / rel_sub)
                ).as_posix().rstrip("/") + "/"
                if cur_arc_dir not in dirs:
                    dirs[cur_arc_dir] = (root_p, get_file_times(root_p))
                for dname in sorted(dirnames):
                    sd = root_p / dname
                    d_arc = (
                        (rel_base / dname)
                        if str(rel_sub) == "."
                        else (rel_base / rel_sub / dname)
                    ).as_posix().rstrip("/") + "/"
                    if d_arc not in dirs:
                        dirs[d_arc] = (sd, get_file_times(sd))
                for fname in sorted(filenames):
                    sf = root_p / fname
                    if is_reparse_or_link(sf):
                        logger.warning("Skipping symlink file in archive walk: %s", sf)
                        continue
                    skey = os.path.normcase(str(sf))
                    f_arc = (
                        (rel_base / fname)
                        if str(rel_sub) == "."
                        else (rel_base / rel_sub / fname)
                    ).as_posix()
                    akey = f_arc.lower()
                    if skey in seen_srcs or akey in seen_arcs:
                        continue
                    seen_srcs.add(skey)
                    seen_arcs.add(akey)
                    files.append((sf, f_arc, get_file_times(sf)))

    dir_list = [(p, arc, ts) for arc, (p, ts) in sorted(dirs.items(), key=lambda kv: kv[0])]
    return dir_list, files


def _copy_stream_cancellable(
    src_f,
    dst_f,
    cancel_flag: Optional[Callable[[], bool]] = None,
    chunk_size: int = _CHUNK_SIZE,
) -> bool:
    """Stream src_f -> dst_f in chunks; return False if cancelled mid-stream."""
    while True:
        if cancel_flag and cancel_flag():
            return False
        buf = src_f.read(chunk_size)
        if not buf:
            return True
        dst_f.write(buf)


def create_preserving_zip(
    src_paths: list[Path],
    dst_zip: Path,
    archive_times: Optional[TimestampSet] = None,
    preserve_structure: bool = True,
    compression: int = zipfile.ZIP_DEFLATED,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> dict:
    """Create a ZIP archive embedding NTFS 0x000a & 0x5455 timestamps on every file and folder."""
    dst_zip = Path(os.path.abspath(os.fspath(dst_zip)))
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dst_zip.with_name(f".{dst_zip.name}.tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}")

    dir_entries, file_entries = _collect_archive_entries(src_paths, preserve_structure=preserve_structure)
    total = len(dir_entries) + len(file_entries)
    done = 0

    latest_times: Optional[TimestampSet] = None
    for _, _, ts in file_entries + dir_entries:
        if latest_times is None or ts.modified > latest_times.modified:
            latest_times = ts

    cancelled = False
    cumulative_bytes = 0
    zip64_threshold = zipfile.ZIP64_LIMIT - 65536
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=compression, allowZip64=True) as zf:
            for _, arc_dir, ts in dir_entries:
                if cancel_flag and cancel_flag():
                    cancelled = True
                    break
                done += 1
                if progress_cb:
                    progress_cb(done, max(total, 1), f"打包目录: {arc_dir}")
                zi = zipfile.ZipInfo(arc_dir, date_time=dt_to_dos_tuple(ts.modified))
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = (0o40755 << 16) | 0x10
                zi.extra = build_ntfs_extra(ts)
                zf.writestr(zi, b"")

            if not cancelled:
                for src_file, arc_file, ts in file_entries:
                    if cancel_flag and cancel_flag():
                        cancelled = True
                        break
                    done += 1
                    if progress_cb:
                        progress_cb(done, max(total, 1), f"打包文件: {src_file.name}")
                    zi = zipfile.ZipInfo(arc_file, date_time=dt_to_dos_tuple(ts.modified))
                    zi.compress_type = compression
                    zi.external_attr = 0o100644 << 16
                    zi.extra = build_ntfs_extra(ts)
                    src_size = os.stat(_win_path(src_file)).st_size
                    need_zip64 = (
                        src_size >= zip64_threshold
                        or (cumulative_bytes + src_size) >= zip64_threshold
                    )
                    with zf.open(zi, "w", force_zip64=need_zip64) as dst_f:
                        with open(_win_path(src_file), "rb") as sf:
                            if not _copy_stream_cancellable(sf, dst_f, cancel_flag=cancel_flag):
                                cancelled = True
                                break
                    cumulative_bytes += src_size

        if not cancelled:
            atomic_replace(tmp_zip, dst_zip)
    finally:
        if tmp_zip.exists():
            try:
                clear_protected_attributes(tmp_zip)
                tmp_zip.unlink()
            except OSError as exc:
                logger.warning("Failed to remove temp ZIP %s: %s", tmp_zip, exc)

    if cancelled:
        return {
            "archive_path": dst_zip,
            "format": "zip",
            "dir_count": 0,
            "file_count": 0,
            "archive_times": None,
            "cancelled": True,
        }

    target_archive_times = archive_times or latest_times
    if target_archive_times is not None:
        set_file_times(dst_zip, target_archive_times)

    verified_archive_times = get_file_times(dst_zip)
    return {
        "archive_path": dst_zip,
        "format": "zip",
        "dir_count": len(dir_entries),
        "file_count": len(file_entries),
        "archive_times": verified_archive_times,
    }


def _decode_zip_filename(zi: zipfile.ZipInfo) -> str:
    """Decode ZIP member filename with CP437 -> GBK fallback for legacy Windows ZIP archives."""
    name = zi.filename
    if zi.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _is_zip_symlink(zi: zipfile.ZipInfo) -> bool:
    """Return True if a ZIP member represents a Unix symbolic link."""
    mode = (zi.external_attr >> 16) & 0o170000
    return mode == 0o120000


def _safe_zip_target(dst_root_resolved: Path, member_name: str) -> Path:
    """Validate ZIP member path against Zip-Slip, drive traversal, and Windows reserved names."""
    normalized = member_name.replace("\\", "/").lstrip("/")
    if not normalized or ":" in normalized:
        raise ValueError(f"Unsafe ZIP entry path: {member_name!r}")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts:
        return dst_root_resolved
    for part in parts:
        if part == "..":
            raise ValueError(f"Path traversal detected in ZIP entry: {member_name!r}")
        if part.endswith(" ") or part.endswith("."):
            raise ValueError(f"Invalid trailing dot/space in Windows path component: {member_name!r}")
        stem = part.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise ValueError(f"Windows reserved device name in ZIP entry: {member_name!r}")
    target = dst_root_resolved.joinpath(*parts)
    if not target.resolve().is_relative_to(dst_root_resolved):
        raise ValueError(f"ZIP entry escapes destination directory: {member_name!r}")
    return target


def extract_preserving_zip(
    zip_path: Path,
    dst_dir: Path,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> list[dict]:
    """Extract a ZIP archive while restoring full NTFS created/modified/accessed timestamps."""
    zip_path = Path(os.path.abspath(os.fspath(zip_path)))
    dst_dir = Path(os.path.abspath(os.fspath(dst_dir)))
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()

    results: list[dict] = []
    dir_records: dict[Path, tuple[TimestampSet, bool]] = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        total = len(infos)
        for idx, zi in enumerate(infos, start=1):
            if cancel_flag and cancel_flag():
                break
            display_name = _decode_zip_filename(zi)
            if progress_cb:
                progress_cb(idx, max(total, 1), f"解压: {display_name}")

            # Skip root-only empty entries if any
            clean_name = display_name.replace("\\", "/").strip("/")
            if not clean_name:
                continue

            if _is_zip_symlink(zi):
                logger.warning("Skipping symbolic link entry in ZIP: %s", display_name)
                now_dt = ensure_local_dt(datetime.now())
                fallback_ts = TimestampSet(now_dt, now_dt, now_dt)
                results.append(
                    {
                        "name": display_name,
                        "dst": dst_resolved,
                        "is_dir": False,
                        "expected_times": fallback_ts,
                        "restored_times": fallback_ts,
                        "has_extended_time": False,
                        "matched": False,
                        "error": "已跳过不安全的符号链接条目",
                    }
                )
                continue

            tmp_target: Optional[Path] = None
            try:
                target = _safe_zip_target(dst_resolved, display_name)
                expected_times = parse_zip_extra_times(zi.extra)
                has_extended_time = expected_times is not None
                if expected_times is None:
                    dt = dos_tuple_to_dt(zi.date_time)
                    expected_times = TimestampSet(created=dt, modified=dt, accessed=dt)

                if zi.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    dir_records[target] = (expected_times, has_extended_time)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp_target = target.parent / f".tf_ext_{uuid.uuid4().hex[:8]}_{target.name}"
                    with zf.open(zi, "r") as src_f, open(_win_path(tmp_target), "wb") as out_f:
                        completed = _copy_stream_cancellable(src_f, out_f, cancel_flag=cancel_flag)
                    if not completed:
                        if tmp_target.exists():
                            tmp_target.unlink()
                        break
                    set_file_times(tmp_target, expected_times)
                    atomic_replace(tmp_target, target)
                    tmp_target = None
                    set_file_times(target, expected_times)
                    restored_times = get_file_times(target)
                    results.append(
                        {
                            "name": display_name,
                            "dst": target,
                            "is_dir": False,
                            "expected_times": expected_times,
                            "restored_times": restored_times,
                            "has_extended_time": has_extended_time,
                            "matched": (
                                abs((expected_times.created - restored_times.created).total_seconds()) < 2.0
                                and abs((expected_times.modified - restored_times.modified).total_seconds()) < 2.0
                            ),
                        }
                    )
            except Exception as exc:
                logger.error("Failed to extract ZIP entry %s: %s", display_name, exc)
                if tmp_target is not None and tmp_target.exists():
                    try:
                        clear_protected_attributes(tmp_target)
                        tmp_target.unlink()
                    except OSError:
                        pass
                now_dt = ensure_local_dt(datetime.now())
                fallback_ts = TimestampSet(now_dt, now_dt, now_dt)
                results.append(
                    {
                        "name": display_name,
                        "dst": dst_resolved,
                        "is_dir": zi.is_dir(),
                        "expected_times": fallback_ts,
                        "restored_times": fallback_ts,
                        "has_extended_time": False,
                        "matched": False,
                        "error": str(exc),
                    }
                )

    # Restore directory timestamps bottom-up so child writes don't clobber parent LastWriteTime.
    for dpath in sorted(dir_records.keys(), key=lambda p: len(p.parts), reverse=True):
        expected_times, has_extended_time = dir_records[dpath]
        try:
            set_file_times(dpath, expected_times)
            restored_times = get_file_times(dpath)
            results.append(
                {
                    "name": str(dpath.relative_to(dst_resolved)),
                    "dst": dpath,
                    "is_dir": True,
                    "expected_times": expected_times,
                    "restored_times": restored_times,
                    "has_extended_time": has_extended_time,
                    "matched": (
                        abs((expected_times.created - restored_times.created).total_seconds()) < 2.0
                        and abs((expected_times.modified - restored_times.modified).total_seconds()) < 2.0
                    ),
                }
            )
        except Exception as exc:
            logger.error("Failed to restore directory times for %s: %s", dpath, exc)
            results.append(
                {
                    "name": str(dpath.relative_to(dst_resolved)),
                    "dst": dpath,
                    "is_dir": True,
                    "expected_times": expected_times,
                    "restored_times": expected_times,
                    "has_extended_time": has_extended_time,
                    "matched": False,
                    "error": str(exc),
                }
            )

    return results


def _detect_7z_from_registry() -> list[Path]:
    """Query Windows Registry (HKLM / WOW6432Node / HKCU) for installed 7-Zip paths."""
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []

    found: list[Path] = []
    reg_locations = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\7-Zip"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip"),
    )
    for hive, subkey in reg_locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for val_name in ("Path64", "Path"):
                    try:
                        raw_val, _reg_type = winreg.QueryValueEx(key, val_name)
                        if isinstance(raw_val, str) and raw_val.strip():
                            found.append(Path(raw_val.strip()) / "7z.exe")
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def detect_7z_executable(custom_path: Optional[str] = None) -> Optional[Path]:
    """Locate 7z.exe on the system via custom path, PATH, Windows Registry, or standard dirs."""
    candidates: list[Path] = []
    if custom_path:
        candidates.append(Path(custom_path))
    which_7z = shutil.which("7z")
    if which_7z:
        candidates.append(Path(which_7z))
    candidates.extend(_detect_7z_from_registry())
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        pf = os.environ.get(env_key)
        if pf:
            candidates.append(Path(pf) / "7-Zip" / "7z.exe")
    candidates.extend(
        [
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
            Path(r"D:\Program Files\7-Zip\7z.exe"),
        ]
    )
    seen: set[str] = set()
    for cand in candidates:
        key = os.path.normcase(str(cand))
        if key in seen:
            continue
        seen.add(key)
        if cand.is_file():
            return cand
    return None


def _run_7z_cancellable(
    cmd: list[str],
    *,
    cwd: Optional[str] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> tuple[int, str, str, bool]:
    """Run 7z.exe via Popen with UTF-8/replace decoding and cooperative cancellation."""
    popen_kwargs: dict = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        while proc.poll() is None:
            if cancel_flag and cancel_flag():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                return (-1, "", "", True)
            time.sleep(0.05)
        stdout, stderr = proc.communicate()
        return (proc.returncode, stdout or "", stderr or "", False)
    except Exception:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        raise


def create_preserving_7z(
    src_paths: list[Path],
    dst_7z: Path,
    seven_zip_exe: Path,
    archive_times: Optional[TimestampSet] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> dict:
    """Create a .7z archive storing NTFS creation, access, and modification timestamps."""
    resolved = [
        Path(os.path.abspath(os.fspath(p)))
        for p in src_paths
        if p.exists() and not is_reparse_or_link(Path(os.path.abspath(os.fspath(p))))
    ]
    if not resolved:
        raise ValueError("没有可打包的有效文件或文件夹。")

    dst_7z = Path(os.path.abspath(os.fspath(dst_7z)))
    dst_7z.parent.mkdir(parents=True, exist_ok=True)
    tmp_7z = dst_7z.with_name(f".{dst_7z.name}.tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}.7z")

    latest_times: Optional[TimestampSet] = None
    for p in resolved:
        ts = get_file_times(p)
        if latest_times is None or ts.modified > latest_times.modified:
            latest_times = ts

    # Find common parent if on same drive so archive stores relative paths cleanly
    drives = {p.drive.upper() for p in resolved}
    cwd: Optional[str] = None
    arg_paths: list[str]
    if len(drives) == 1:
        common_parent = Path(os.path.commonpath([str(p.parent) for p in resolved]))
        cwd = str(common_parent)
        arg_paths = [str(p.relative_to(common_parent)) for p in resolved]
    else:
        arg_paths = [str(p) for p in resolved]

    listfile_path: Optional[Path] = None
    try:
        # Pass file paths via a UTF-8 @listfile to prevent flag/listfile injection and 32KB cmdline limits
        fd, listfile_str = tempfile.mkstemp(prefix="tf_7z_list_", suffix=".txt")
        listfile_path = Path(listfile_str)
        with os.fdopen(fd, "w", encoding="utf-8") as lf:
            for item in arg_paths:
                lf.write(item + "\n")

        cmd = [
            str(seven_zip_exe),
            "a",
            "-t7z",
            "-mtc=on",
            "-mta=on",
            "-mtm=on",
            "-scsUTF-8",
            "-y",
            "--",
            str(tmp_7z),
            f"@{listfile_path}",
        ]
        rc, stdout, stderr, cancelled = _run_7z_cancellable(
            cmd, cwd=cwd, cancel_flag=cancel_flag
        )
        if cancelled:
            return {
                "archive_path": dst_7z,
                "format": "7z",
                "dir_count": 0,
                "file_count": 0,
                "archive_times": None,
                "cancelled": True,
            }
        if rc != 0:
            raise RuntimeError(f"7z 打包失败 (退出码 {rc}): {stderr or stdout}")

        atomic_replace(tmp_7z, dst_7z)
    finally:
        if listfile_path is not None and listfile_path.exists():
            try:
                listfile_path.unlink()
            except OSError:
                pass
        if tmp_7z.exists():
            try:
                clear_protected_attributes(tmp_7z)
                tmp_7z.unlink()
            except OSError as exc:
                logger.warning("Failed to remove temp 7z %s: %s", tmp_7z, exc)

    target_times = archive_times or latest_times
    if target_times is not None:
        set_file_times(dst_7z, target_times)

    return {
        "archive_path": dst_7z,
        "format": "7z",
        "dir_count": sum(1 for p in resolved if p.is_dir()),
        "file_count": sum(1 for p in resolved if p.is_file()),
        "archive_times": get_file_times(dst_7z),
    }


def _snapshot_dir_state(root_dir: Path) -> dict[str, tuple[int, int]]:
    """Snapshot existing files & directories in root_dir as {normcase_rel: (size, mtime_ns)}."""
    snap: dict[str, tuple[int, int]] = {}
    if not root_dir.is_dir():
        return snap
    for root_str, dirnames, filenames in os.walk(root_dir, followlinks=False):
        root_p = Path(root_str)
        dirnames[:] = [d for d in dirnames if not is_reparse_or_link(root_p / d)]
        for name in filenames + dirnames:
            p = root_p / name
            if is_reparse_or_link(p):
                continue
            try:
                st = os.stat(_win_path(p))
                rel_key = os.path.normcase(str(p.relative_to(root_dir)))
                snap[rel_key] = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
    return snap


def extract_preserving_7z(
    archive_7z: Path,
    dst_dir: Path,
    seven_zip_exe: Path,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> list[dict]:
    """Extract a .7z archive using 7z.exe, restoring stored NTFS timestamps."""
    archive_7z = Path(os.path.abspath(os.fspath(archive_7z)))
    dst_dir = Path(os.path.abspath(os.fspath(dst_dir)))
    dst_dir.mkdir(parents=True, exist_ok=True)

    pre_snapshot = _snapshot_dir_state(dst_dir)

    cmd = [
        str(seven_zip_exe),
        "x",
        "-y",
        f"-o{dst_dir}",
        "--",
        str(archive_7z),
    ]
    rc, stdout, stderr, cancelled = _run_7z_cancellable(cmd, cancel_flag=cancel_flag)
    if cancelled:
        return []
    if rc != 0:
        raise RuntimeError(f"7z 解压失败 (退出码 {rc}): {stderr or stdout}")

    results: list[dict] = []
    for root_str, dirnames, filenames in os.walk(dst_dir, followlinks=False):
        root_p = Path(root_str)
        dirnames[:] = [d for d in dirnames if not is_reparse_or_link(root_p / d)]
        for fname in filenames:
            fp = root_p / fname
            if is_reparse_or_link(fp):
                continue
            rel_str = str(fp.relative_to(dst_dir))
            rel_key = os.path.normcase(rel_str)
            try:
                st = os.stat(_win_path(fp))
                if rel_key in pre_snapshot and pre_snapshot[rel_key] == (st.st_size, st.st_mtime_ns):
                    continue
                ts = get_file_times(fp)
            except OSError as exc:
                logger.warning("Failed to inspect extracted 7z file %s: %s", fp, exc)
                continue
            results.append(
                {
                    "name": rel_str,
                    "dst": fp,
                    "is_dir": False,
                    "expected_times": ts,
                    "restored_times": ts,
                    "has_extended_time": True,
                    "matched": True,
                }
            )
        for dname in dirnames:
            dp = root_p / dname
            if is_reparse_or_link(dp):
                continue
            rel_str = str(dp.relative_to(dst_dir))
            rel_key = os.path.normcase(rel_str)
            try:
                st = os.stat(_win_path(dp))
                if rel_key in pre_snapshot and pre_snapshot[rel_key] == (st.st_size, st.st_mtime_ns):
                    continue
                ts = get_file_times(dp)
            except OSError as exc:
                logger.warning("Failed to inspect extracted 7z dir %s: %s", dp, exc)
                continue
            results.append(
                {
                    "name": rel_str,
                    "dst": dp,
                    "is_dir": True,
                    "expected_times": ts,
                    "restored_times": ts,
                    "has_extended_time": True,
                    "matched": True,
                }
            )
    return results
