"""Batch file inspection and full-chain timestamp modification orchestrator."""

from __future__ import annotations

import os
import random
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from src.core.backup_manager import BackupManager
from src.core.handlers import detect_handler
from src.core.models import (
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    ProcessResult,
    RuleMode,
    TimeRule,
    TimestampSet,
    TraceFinding,
)
from src.core.rule_engine import (
    compute_batch_targets,
    derive_realistic_folder_times,
    get_replace_precision_bounds,
)
from src.core.win_fs import (
    FILE_ATTRIBUTE_READONLY,
    compute_relative_mappings,
    get_file_attributes,
    get_file_times,
    set_file_attributes,
    set_file_times,
)


def _matches_watch_year(finding: TraceFinding, watch: str) -> bool:
    w = watch.strip()
    if not w:
        return False
    if w in (finding.raw_value or ""):
        return True
    if finding.parsed_dt is not None and str(finding.parsed_dt.year) == w:
        return True
    return False


def reapply_watch_year(inspection: FileInspection, old_year_watch: str) -> None:
    """Re-evaluate finding severities on an existing inspection against a new watch year."""
    w = old_year_watch.strip()
    for f in inspection.findings:
        if w:
            f.severity = "warning" if _matches_watch_year(f, w) else "ok"
        else:
            f.severity = "info"


def inspect_file(path: Path, old_year_watch: str = "2023") -> FileInspection:
    """Inspect NTFS and internal metadata timestamps and flag residual old-year traces."""
    path = Path(os.path.abspath(os.fspath(path)))
    fs_times = get_file_times(path)

    if path.is_dir():
        findings = [
            TraceFinding(
                layer="文件系统 (NTFS)",
                field="文件夹创建时间",
                raw_value=fs_times.created.strftime("%Y-%m-%d %H:%M:%S"),
                parsed_dt=fs_times.created,
            ),
            TraceFinding(
                layer="文件系统 (NTFS)",
                field="文件夹修改时间",
                raw_value=fs_times.modified.strftime("%Y-%m-%d %H:%M:%S"),
                parsed_dt=fs_times.modified,
            ),
        ]
        insp = FileInspection(
            path=path,
            is_dir=True,
            size=0,
            ext="",
            detected_format="文件夹",
            fs_times=fs_times,
            findings=findings,
        )
        reapply_watch_year(insp, old_year_watch)
        return insp

    size = path.stat().st_size
    ext = path.suffix.lower()
    handler = detect_handler(path)

    findings: list[TraceFinding] = [
        TraceFinding(
            layer="文件系统 (NTFS)",
            field="创建时间",
            raw_value=fs_times.created.strftime("%Y-%m-%d %H:%M:%S"),
            parsed_dt=fs_times.created,
        ),
        TraceFinding(
            layer="文件系统 (NTFS)",
            field="修改时间",
            raw_value=fs_times.modified.strftime("%Y-%m-%d %H:%M:%S"),
            parsed_dt=fs_times.modified,
        ),
        TraceFinding(
            layer="文件系统 (NTFS)",
            field="访问时间",
            raw_value=fs_times.accessed.strftime("%Y-%m-%d %H:%M:%S"),
            parsed_dt=fs_times.accessed,
        ),
    ]

    internal_created = None
    internal_modified = None
    revision_count = 0
    error_msg: Optional[str] = None

    try:
        ic, im, inner_findings, rev_count = handler.inspect(path)
        internal_created = ic
        internal_modified = im
        findings.extend(inner_findings)
        revision_count = rev_count
    except Exception as exc:
        error_msg = str(exc)

    insp = FileInspection(
        path=path,
        is_dir=False,
        size=size,
        ext=ext,
        detected_format=handler.format_name,
        fs_times=fs_times,
        internal_created=internal_created,
        internal_modified=internal_modified,
        findings=findings,
        revision_dates_count=revision_count,
        error=error_msg,
    )
    reapply_watch_year(insp, old_year_watch)
    return insp


def expand_input_paths(raw_paths: list[Path]) -> list[Path]:
    """Expand files and folders recursively into a deduplicated ordered list of file paths."""
    seen: set[str] = set()
    files: list[Path] = []
    for p in raw_paths:
        abs_p = Path(os.path.abspath(os.fspath(p)))
        if not abs_p.exists():
            continue
        if abs_p.is_file():
            key = os.path.normcase(str(abs_p))
            if key not in seen:
                seen.add(key)
                files.append(abs_p)
        elif abs_p.is_dir():
            for root_str, _dirnames, filenames in os.walk(abs_p):
                root_p = Path(root_str)
                for fname in sorted(filenames):
                    fp = root_p / fname
                    key = os.path.normcase(str(fp))
                    if key not in seen:
                        seen.add(key)
                        files.append(fp)
    return files


def _collect_touched_dirs_for_in_place(file_paths: list[Path]) -> list[Path]:
    """Collect direct parent directories (and common ancestor chain) for in-place backup/sync."""
    if not file_paths:
        return []
    dirs: set[Path] = {p.parent for p in file_paths}
    drives = {p.drive.upper() for p in file_paths}
    if len(drives) == 1:
        common = Path(os.path.commonpath([str(p.parent) for p in file_paths]))
        for p in file_paths:
            cur = p.parent
            while True:
                dirs.add(cur)
                if cur == common or cur == cur.parent:
                    break
                cur = cur.parent
    return sorted(dirs, key=lambda d: len(d.parts))


def process_batch(
    items: list[FilePlanItem],
    rule: TimeRule,
    options: ProcessOptions,
    backup_mgr: Optional[BackupManager] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
    rng: Optional[random.Random] = None,
) -> list[ProcessResult]:
    """Execute full-chain timestamp modification on all selected items."""
    active_items = [
        it
        for it in items
        if it.selected and it.inspection.path.exists() and not it.inspection.is_dir
    ]
    if not active_items:
        return []

    src_paths = [it.inspection.path for it in active_items]
    results: list[ProcessResult] = []
    dir_children: dict[Path, list[Path]] = {}
    item_times: dict[Path, TimestampSet] = {}

    fallback_targets = compute_batch_targets(
        [it.inspection for it in active_items], rule, rng=rng
    )

    def _register_dir_edge(parent_d: Path, child_p: Path) -> None:
        children = dir_children.setdefault(parent_d, [])
        if child_p not in children:
            children.append(child_p)

    if options.output_mode == "output_dir":
        out_root = options.output_dir
        if out_root is None:
            out_root = src_paths[0].parent / "输出_已修改时间"
        out_root = Path(os.path.abspath(os.fspath(out_root)))
        out_root.mkdir(parents=True, exist_ok=True)
        mappings = compute_relative_mappings(
            src_paths, preserve_structure=options.preserve_folder_structure
        )
        dst_paths = [out_root / rel for _src, rel in mappings]
        boundary_root = out_root
    else:
        dst_paths = list(src_paths)
        drives = {p.drive.upper() for p in src_paths}
        boundary_root = (
            Path(os.path.commonpath([str(p.parent) for p in src_paths]))
            if len(drives) == 1
            else None
        )
        if options.create_backup and backup_mgr is not None:
            touched_dirs = (
                _collect_touched_dirs_for_in_place(src_paths)
                if options.sync_folder_times
                else []
            )
            backup_mgr.create_backup(
                src_paths,
                dirs=touched_dirs,
                description=f"批量修改前备份 ({len(src_paths)} 个文件)",
            )

    total = len(active_items)
    for idx, (item, dst_path, fb_target) in enumerate(
        zip(active_items, dst_paths, fallback_targets), start=1
    ):
        if cancel_flag and cancel_flag():
            break
        src_path = item.inspection.path
        if progress_cb:
            progress_cb(idx, total, f"正在处理 ({idx}/{total}): {src_path.name}")

        target_ts = item.effective_target or fb_target
        copied_new_dst = False
        src_attrs: Optional[int] = None
        try:
            if options.output_mode == "output_dir":
                try:
                    src_attrs = get_file_attributes(src_path)
                except OSError:
                    src_attrs = None
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_path, dst_path)
                copied_new_dst = True

            handler = detect_handler(dst_path)
            updated_layers = handler.apply(dst_path, target_ts, options, rule=rule)

            # Always apply Win32 NTFS timestamps LAST
            set_file_times(dst_path, target_ts)
            if (
                options.output_mode == "output_dir"
                and src_attrs is not None
                and (src_attrs & FILE_ATTRIBUTE_READONLY)
            ):
                try:
                    set_file_attributes(dst_path, get_file_attributes(dst_path) | FILE_ATTRIBUTE_READONLY)
                except OSError:
                    pass
            updated_layers.append("Win32 NTFS 时间戳")

            post_insp = inspect_file(dst_path, old_year_watch=rule.old_year_watch)

            # Accumulate parent-child edges for bottom-up realistic folder timing
            if options.sync_folder_times:
                item_times[dst_path] = target_ts
                child_p = dst_path
                cur = dst_path.parent
                while True:
                    if options.output_mode == "output_dir":
                        if not cur.is_relative_to(boundary_root):  # type: ignore[arg-type]
                            break
                        _register_dir_edge(cur, child_p)
                        if cur == boundary_root or cur == cur.parent:
                            break
                        child_p = cur
                        cur = cur.parent
                    else:
                        _register_dir_edge(cur, child_p)
                        if boundary_root is None or cur == boundary_root or cur == cur.parent:
                            break
                        child_p = cur
                        cur = cur.parent

            results.append(
                ProcessResult(
                    src_path=src_path,
                    dst_path=dst_path,
                    success=True,
                    message="修改成功"
                    if not post_insp.has_warnings
                    else f"完成（仍有 {post_insp.warning_count} 项旧年份提示）",
                    updated_layers=updated_layers,
                    post_inspection=post_insp,
                )
            )
        except Exception as exc:
            if options.output_mode == "output_dir" and copied_new_dst:
                try:
                    if dst_path.exists():
                        try:
                            cur_attrs = get_file_attributes(dst_path)
                            if cur_attrs & FILE_ATTRIBUTE_READONLY:
                                set_file_attributes(dst_path, cur_attrs & ~FILE_ATTRIBUTE_READONLY)
                        except OSError:
                            pass
                        dst_path.unlink()
                except OSError:
                    pass
                cur_dir = dst_path.parent
                while (
                    boundary_root is not None
                    and cur_dir != boundary_root
                    and cur_dir.is_relative_to(boundary_root)
                ):
                    try:
                        if cur_dir.is_dir() and not any(cur_dir.iterdir()):
                            cur_dir.rmdir()
                        else:
                            break
                    except OSError:
                        break
                    if cur_dir == cur_dir.parent:
                        break
                    cur_dir = cur_dir.parent
            results.append(
                ProcessResult(
                    src_path=src_path,
                    dst_path=dst_path,
                    success=False,
                    message=f"失败: {exc}",
                    updated_layers=[],
                    post_inspection=None,
                )
            )

    # Sync directory timestamps bottom-up so parent LastWriteTime is not clobbered
    if options.sync_folder_times and dir_children:
        f_min: Optional[datetime] = None
        f_max: Optional[datetime] = None
        if rule.mode == RuleMode.YEAR_REPLACE:
            f_min, f_max = get_replace_precision_bounds(rule)
        derived_dirs = derive_realistic_folder_times(
            dir_children,
            item_times,
            {},
            rule.spread,
            rng=rng,
            min_bound=f_min,
            max_bound=f_max,
        )
        for dpath in sorted(derived_dirs.keys(), key=lambda p: len(p.parts), reverse=True):
            if not dpath.is_dir():
                continue
            try:
                set_file_times(dpath, derived_dirs[dpath])
            except OSError:
                pass

    return results
