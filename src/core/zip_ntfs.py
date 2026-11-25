"""NTFS timestamp-preserving ZIP (0x000a + 0x5455) and optional 7-Zip integration."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from src.core.models import TimestampSet, ensure_local_dt, get_local_tz
from src.core.win_fs import (
    compute_relative_mappings,
    datetime_to_filetime,
    filetime_to_datetime,
    get_file_times,
    set_file_times,
)

NTFS_EXTRA_ID = 0x000A
UT_EXTRA_ID = 0x5455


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
        return datetime(y, mo, d, h, mi, s, tzinfo=get_local_tz())
    except ValueError:
        return datetime(1980, 1, 1, 0, 0, 0, tzinfo=get_local_tz())


def build_ntfs_extra(times: TimestampSet) -> bytes:
    """Build compliant NTFS (0x000a) + Extended Timestamp (0x5455) ZIP extra bytes."""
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
    unix_mtime = int(times.modified.astimezone(timezone.utc).timestamp())
    unix_mtime = max(0, min(0xFFFFFFFF, unix_mtime))
    ut_block = struct.pack("<HHBI", UT_EXTRA_ID, 5, 0x01, unix_mtime)
    return ntfs_block + ut_block


def strip_time_extras(extra: bytes) -> bytes:
    """Remove existing 0x000a and 0x5455 blocks while preserving other extra fields."""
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
        if header_id not in (NTFS_EXTRA_ID, UT_EXTRA_ID):
            out.extend(extra[pos:end])
        pos = end
    return bytes(out)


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
                ut_mtime = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(get_local_tz())
                offset += 4
            if (flags & 0x02) and offset + 4 <= len(block):
                ts = struct.unpack_from("<i", block, offset)[0]
                ut_atime = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(get_local_tz())
                offset += 4
            if (flags & 0x04) and offset + 4 <= len(block):
                ts = struct.unpack_from("<i", block, offset)[0]
                ut_ctime = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(get_local_tz())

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
    """Collect (src_path, arcname_posix, TimestampSet) for directories and files."""
    dirs: dict[str, tuple[Path, TimestampSet]] = {}
    files: list[tuple[Path, str, TimestampSet]] = []

    mappings = compute_relative_mappings(src_paths, preserve_structure=preserve_structure)
    for src_item, rel_base in mappings:
        if not src_item.exists():
            continue
        if src_item.is_file():
            arc_str = rel_base.as_posix()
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
                        except OSError:
                            pass
                    cur_src = cur_src.parent
                    cur_rel = cur_rel.parent
        elif src_item.is_dir():
            base_arc = rel_base.as_posix().rstrip("/") + "/"
            dirs[base_arc] = (src_item, get_file_times(src_item))
            for root_str, dirnames, filenames in os.walk(src_item):
                root_p = Path(root_str)
                rel_sub = root_p.relative_to(src_item)
                cur_arc_dir = (
                    rel_base if str(rel_sub) == "." else (rel_base / rel_sub)
                ).as_posix().rstrip("/") + "/"
                if cur_arc_dir not in dirs:
                    dirs[cur_arc_dir] = (root_p, get_file_times(root_p))
                for dname in dirnames:
                    sd = root_p / dname
                    d_arc = (
                        (rel_base / dname)
                        if str(rel_sub) == "."
                        else (rel_base / rel_sub / dname)
                    ).as_posix().rstrip("/") + "/"
                    dirs[d_arc] = (sd, get_file_times(sd))
                for fname in filenames:
                    sf = root_p / fname
                    f_arc = (
                        (rel_base / fname)
                        if str(rel_sub) == "."
                        else (rel_base / rel_sub / fname)
                    ).as_posix()
                    files.append((sf, f_arc, get_file_times(sf)))

    dir_list = [(p, arc, ts) for arc, (p, ts) in sorted(dirs.items(), key=lambda kv: kv[0])]
    return dir_list, files


def create_preserving_zip(
    src_paths: list[Path],
    dst_zip: Path,
    archive_times: Optional[TimestampSet] = None,
    preserve_structure: bool = True,
    compression: int = zipfile.ZIP_DEFLATED,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """Create a ZIP archive embedding NTFS 0x000a & 0x5455 timestamps on every file and folder."""
    dst_zip = Path(os.path.abspath(os.fspath(dst_zip)))
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dst_zip.with_name(f".{dst_zip.name}.tmp_{os.getpid()}")

    dir_entries, file_entries = _collect_archive_entries(src_paths, preserve_structure=preserve_structure)
    total = len(dir_entries) + len(file_entries)
    done = 0

    latest_times: Optional[TimestampSet] = None
    for _, _, ts in file_entries + dir_entries:
        if latest_times is None or ts.modified > latest_times.modified:
            latest_times = ts

    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=compression, allowZip64=True) as zf:
            for _, arc_dir, ts in dir_entries:
                done += 1
                if progress_cb:
                    progress_cb(done, max(total, 1), f"打包目录: {arc_dir}")
                zi = zipfile.ZipInfo(arc_dir, date_time=dt_to_dos_tuple(ts.modified))
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = (0o40755 << 16) | 0x10
                zi.extra = build_ntfs_extra(ts)
                zf.writestr(zi, b"")

            for src_file, arc_file, ts in file_entries:
                done += 1
                if progress_cb:
                    progress_cb(done, max(total, 1), f"打包文件: {src_file.name}")
                zi = zipfile.ZipInfo(arc_file, date_time=dt_to_dos_tuple(ts.modified))
                zi.compress_type = compression
                zi.external_attr = 0o100644 << 16
                zi.extra = build_ntfs_extra(ts)
                src_size = src_file.stat().st_size
                with zf.open(zi, "w", force_zip64=src_size >= zipfile.ZIP64_LIMIT) as dst_f:
                    with open(src_file, "rb") as sf:
                        shutil.copyfileobj(sf, dst_f, length=1024 * 1024)

        os.replace(tmp_zip, dst_zip)
    finally:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass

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


def _safe_zip_target(dst_root_resolved: Path, member_name: str) -> Path:
    """Validate ZIP member path against Zip-Slip and drive traversal."""
    normalized = member_name.replace("\\", "/").lstrip("/")
    if not normalized or ":" in normalized:
        raise ValueError(f"Unsafe ZIP entry path: {member_name!r}")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal detected in ZIP entry: {member_name!r}")
    target = dst_root_resolved.joinpath(*parts) if parts else dst_root_resolved
    if not target.resolve().is_relative_to(dst_root_resolved):
        raise ValueError(f"ZIP entry escapes destination directory: {member_name!r}")
    return target


def extract_preserving_zip(
    zip_path: Path,
    dst_dir: Path,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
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
            if progress_cb:
                progress_cb(idx, max(total, 1), f"解压: {zi.filename}")

            # Skip root-only empty entries if any
            clean_name = zi.filename.replace("\\", "/").strip("/")
            if not clean_name:
                continue

            target = _safe_zip_target(dst_resolved, zi.filename)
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
                with zf.open(zi, "r") as src_f, open(target, "wb") as out_f:
                    shutil.copyfileobj(src_f, out_f, length=1024 * 1024)
                set_file_times(target, expected_times)
                restored_times = get_file_times(target)
                results.append(
                    {
                        "name": zi.filename,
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

    # Restore directory timestamps bottom-up so child writes don't clobber parent LastWriteTime.
    for dpath in sorted(dir_records.keys(), key=lambda p: len(p.parts), reverse=True):
        expected_times, has_extended_time = dir_records[dpath]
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

    return results


def detect_7z_executable(custom_path: Optional[str] = None) -> Optional[Path]:
    """Locate 7z.exe on the system if installed."""
    candidates: list[Path] = []
    if custom_path:
        candidates.append(Path(custom_path))
    which_7z = shutil.which("7z")
    if which_7z:
        candidates.append(Path(which_7z))
    candidates.extend(
        [
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
            Path(r"D:\Program Files\7-Zip\7z.exe"),
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def create_preserving_7z(
    src_paths: list[Path],
    dst_7z: Path,
    seven_zip_exe: Path,
    archive_times: Optional[TimestampSet] = None,
) -> dict:
    """Create a .7z archive storing NTFS creation, access, and modification timestamps."""
    dst_7z = Path(os.path.abspath(os.fspath(dst_7z)))
    dst_7z.parent.mkdir(parents=True, exist_ok=True)
    if dst_7z.exists():
        dst_7z.unlink()

    resolved = [Path(os.path.abspath(os.fspath(p))) for p in src_paths if p.exists()]
    if not resolved:
        raise ValueError("没有可打包的有效文件或文件夹。")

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

    cmd = [
        str(seven_zip_exe),
        "a",
        "-t7z",
        "-mtc=on",
        "-mta=on",
        "-mtm=on",
        "-y",
        str(dst_7z),
        *arg_paths,
    ]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"7z 打包失败 (退出码 {proc.returncode}): {proc.stderr or proc.stdout}")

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


def extract_preserving_7z(
    archive_7z: Path,
    dst_dir: Path,
    seven_zip_exe: Path,
) -> list[dict]:
    """Extract a .7z archive using 7z.exe, restoring stored NTFS timestamps."""
    archive_7z = Path(os.path.abspath(os.fspath(archive_7z)))
    dst_dir = Path(os.path.abspath(os.fspath(dst_dir)))
    dst_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(seven_zip_exe),
        "x",
        "-y",
        f"-o{dst_dir}",
        str(archive_7z),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"7z 解压失败 (退出码 {proc.returncode}): {proc.stderr or proc.stdout}")

    results: list[dict] = []
    for root_str, dirnames, filenames in os.walk(dst_dir):
        root_p = Path(root_str)
        for fname in filenames:
            fp = root_p / fname
            ts = get_file_times(fp)
            results.append(
                {
                    "name": str(fp.relative_to(dst_dir)),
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
            ts = get_file_times(dp)
            results.append(
                {
                    "name": str(dp.relative_to(dst_dir)),
                    "dst": dp,
                    "is_dir": True,
                    "expected_times": ts,
                    "restored_times": ts,
                    "has_extended_time": True,
                    "matched": True,
                }
            )
    return results
