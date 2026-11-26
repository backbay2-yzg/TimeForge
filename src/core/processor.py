"""Batch file inspection and full-chain timestamp modification orchestrator."""

from __future__ import annotations

import logging
import os
import random
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from src.core.backup_manager import BackupManager
from src.core.models import (
    FileInspection,
    FilePlanItem,
    ProcessOptions,
    ProcessResult,
    RuleMode,
    TimeRule,
    TimestampSet,
    TraceFinding,
    TrackMode,
    ensure_local_dt,
)
from src.core.rule_engine import (
    compute_batch_targets,
    derive_realistic_folder_times,
    get_replace_precision_bounds,
    get_track_precision_bounds,
)
from src.core.win_fs import (
    _win_path,
    atomic_replace,
    clear_protected_attributes,
    compute_relative_mappings,
    get_file_attributes,
    get_file_times,
    is_reparse_or_link,
    preserve_file_attributes,
    restore_file_attributes,
    set_file_times,
    validate_path_within_root,
)

logger = logging.getLogger(__name__)


def _detect_handler(path: Path):
    """Lazily import handler registry to avoid loading format libraries at app startup."""
    from src.core.handlers import detect_handler

    return detect_handler(path)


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
    try:
        fs_times = get_file_times(path)
    except OSError as exc:
        logger.warning("Failed to read NTFS times for %s: %s", path, exc)
        now_dt = ensure_local_dt(datetime.now())
        fallback_ts = TimestampSet(created=now_dt, modified=now_dt, accessed=now_dt)
        return FileInspection(
            path=path,
            is_dir=path.is_dir(),
            size=0,
            ext=path.suffix.lower(),
            detected_format="无法访问",
            fs_times=fallback_ts,
            findings=[],
            error=str(exc),
        )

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

    try:
        size = os.stat(_win_path(path)).st_size
    except OSError as exc:
        logger.warning("Failed to stat file %s: %s", path, exc)
        size = 0
    ext = path.suffix.lower()
    handler = _detect_handler(path)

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
        logger.warning("Metadata inspection failed for %s: %s", path, exc)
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
        if is_reparse_or_link(abs_p):
            logger.warning("Skipping symlink/junction input path: %s", abs_p)
            continue
        if not abs_p.exists():
            continue
        if abs_p.is_file():
            key = os.path.normcase(str(abs_p))
            if key not in seen:
                seen.add(key)
                files.append(abs_p)
        elif abs_p.is_dir():
            for root_str, dirnames, filenames in os.walk(abs_p, followlinks=False):
                root_p = Path(root_str)
                kept_dirs: list[str] = []
                for dname in dirnames:
                    dp = root_p / dname
                    if is_reparse_or_link(dp):
                        logger.warning("Skipping symlink/junction directory during scan: %s", dp)
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs
                for fname in sorted(filenames):
                    fp = root_p / fname
                    if is_reparse_or_link(fp):
                        logger.warning("Skipping symlink file during scan: %s", fp)
                        continue
                    key = os.path.normcase(str(fp))
                    if key not in seen:
                        seen.add(key)
                        files.append(fp)
    return files


def _collect_touched_dirs_for_in_place(file_paths: list[Path]) -> list[Path]:
    """Collect direct parent directories of selected files for in-place backup/sync.

    Never climbs into unrelated ancestor trees (e.g., drive roots or parent workspaces).
    """
    if not file_paths:
        return []
    dirs: set[Path] = {p.parent for p in file_paths}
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
        if it.selected
        and it.inspection.path.exists()
        and not it.inspection.is_dir
        and not is_reparse_or_link(it.inspection.path)
    ]
    if not active_items:
        return []

    src_paths = [it.inspection.path for it in active_items]
    results: list[ProcessResult] = []
    dir_children: dict[Path, list[Path]] = {}
    item_times: dict[Path, TimestampSet] = {}

    # Compute fallback targets only for items lacking an effective_target (skip redundant O(N) work).
    fallback_by_idx: dict[int, TimestampSet] = {}
    missing_indices = [i for i, it in enumerate(active_items) if it.effective_target is None]
    if missing_indices:
        computed_missing = compute_batch_targets(
            [active_items[i].inspection for i in missing_indices], rule, rng=rng
        )
        for i, ts in zip(missing_indices, computed_missing):
            fallback_by_idx[i] = ts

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
        dst_paths: list[Path] = []
        for item, (mapped_src, rel) in zip(active_items, mappings):
            expected_src = Path(os.path.abspath(os.fspath(item.inspection.path)))
            if os.path.normcase(str(mapped_src)) != os.path.normcase(str(expected_src)):
                raise RuntimeError(
                    f"输出映射顺序异常: 期望 {expected_src}，实际 {mapped_src}"
                )
            dst_p = validate_path_within_root(out_root / rel, out_root)
            dst_paths.append(dst_p)
        boundary_root = out_root
        touched_in_place_dirs: set[Path] = set()
    else:
        dst_paths = list(src_paths)
        boundary_root = None
        touched_dirs = (
            _collect_touched_dirs_for_in_place(src_paths)
            if options.sync_folder_times
            else []
        )
        touched_in_place_dirs = set(touched_dirs)
        if options.create_backup and backup_mgr is not None:
            try:
                backup_mgr.create_backup(
                    src_paths,
                    dirs=touched_dirs,
                    description=f"批量修改前备份 ({len(src_paths)} 个文件)",
                    progress_cb=progress_cb,
                    cancel_flag=cancel_flag,
                )
            except InterruptedError:
                return []

    total = len(active_items)
    for idx, (item, dst_path) in enumerate(zip(active_items, dst_paths), start=1):
        if cancel_flag and cancel_flag():
            break
        src_path = item.inspection.path
        if progress_cb:
            progress_cb(idx, total, f"正在处理 ({idx}/{total}): {src_path.name}")

        target_ts = item.effective_target or fallback_by_idx[idx - 1]
        tmp_dst: Optional[Path] = None
        cleared_in_place_attrs: Optional[int] = None
        src_attrs: Optional[int] = None
        try:
            if options.output_mode == "output_dir":
                if os.path.normcase(str(src_path)) == os.path.normcase(str(dst_path)):
                    raise ValueError(f"输出路径不能与源文件路径相同: {dst_path}")
                try:
                    src_attrs = get_file_attributes(src_path)
                except OSError as exc:
                    logger.warning("Failed to read source attributes for %s: %s", src_path, exc)
                    src_attrs = None
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                # Preserve original extension on sibling temp file so detect_handler matches accurately
                tmp_dst = dst_path.parent / f".tf_{uuid.uuid4().hex[:8]}_{dst_path.name}"
                shutil.copyfile(_win_path(src_path), _win_path(tmp_dst))

                handler = _detect_handler(tmp_dst)
                updated_layers = handler.apply(tmp_dst, target_ts, options, rule=rule)

                set_file_times(tmp_dst, target_ts)
                atomic_replace(tmp_dst, dst_path)
                tmp_dst = None
                set_file_times(dst_path, target_ts)
                preserve_file_attributes(src_attrs, dst_path)
                updated_layers.append("Win32 NTFS 时间戳")
            else:
                # Clear READONLY|HIDDEN|SYSTEM BEFORE handler.apply() so in-place writes succeed
                cleared_in_place_attrs = clear_protected_attributes(dst_path)
                handler = _detect_handler(dst_path)
                updated_layers = handler.apply(dst_path, target_ts, options, rule=rule)

                # Always apply Win32 NTFS timestamps LAST, then restore attributes
                set_file_times(dst_path, target_ts)
                restore_file_attributes(dst_path, cleared_in_place_attrs)
                cleared_in_place_attrs = None
                updated_layers.append("Win32 NTFS 时间戳")

            post_insp = inspect_file(dst_path, old_year_watch=rule.old_year_watch)

            # Accumulate parent-child edges for bottom-up realistic folder timing
            if options.sync_folder_times:
                item_times[dst_path] = target_ts
                child_p = dst_path
                cur = dst_path.parent
                if options.output_mode == "output_dir":
                    while True:
                        if not cur.is_relative_to(boundary_root):  # type: ignore[arg-type]
                            break
                        _register_dir_edge(cur, child_p)
                        if cur == boundary_root or cur == cur.parent:
                            break
                        child_p = cur
                        cur = cur.parent
                else:
                    # Only sync direct parent folders of selected items (never climb into unrelated ancestors)
                    _register_dir_edge(cur, child_p)
                    while cur.parent != cur and cur.parent in touched_in_place_dirs:
                        _register_dir_edge(cur.parent, cur)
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
            logger.error("Failed processing %s -> %s: %s", src_path, dst_path, exc)
            if cleared_in_place_attrs is not None:
                restore_file_attributes(dst_path, cleared_in_place_attrs)
            if options.output_mode == "output_dir":
                # Clean up ONLY the sibling temp file — never delete a pre-existing dst_path
                if tmp_dst is not None and tmp_dst.exists():
                    try:
                        clear_protected_attributes(tmp_dst)
                        tmp_dst.unlink()
                    except OSError as rm_exc:
                        logger.warning("Failed to remove temp file %s: %s", tmp_dst, rm_exc)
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
        if options.output_mode == "in_place":
            # Include untouched sibling entries in each modified directory so folder mtime
            # is never set earlier than untouched siblings (nor ctime later than them).
            for dpath in list(dir_children.keys()):
                if not dpath.is_dir():
                    continue
                try:
                    with os.scandir(_win_path(dpath)) as it_entries:
                        for entry in it_entries:
                            sib_p = Path(os.path.abspath(entry.path))
                            if sib_p in item_times or sib_p in dir_children:
                                continue
                            if is_reparse_or_link(sib_p):
                                continue
                            try:
                                item_times[sib_p] = get_file_times(sib_p)
                                _register_dir_edge(dpath, sib_p)
                            except OSError as sib_exc:
                                logger.debug(
                                    "Skipping unreadable sibling %s during folder sync: %s",
                                    sib_p,
                                    sib_exc,
                                )
                except OSError as scan_exc:
                    logger.warning(
                        "Failed to scan siblings in %s for folder time sync: %s",
                        dpath,
                        scan_exc,
                    )

        f_min: Optional[datetime] = None
        f_max: Optional[datetime] = None
        c_min: Optional[datetime] = None
        c_max: Optional[datetime] = None
        m_min: Optional[datetime] = None
        m_max: Optional[datetime] = None
        if rule.is_dual_track:
            c_rule = rule.created_rule
            m_rule = rule.modified_rule
            if c_rule and c_rule.mode == TrackMode.PARTIAL_REPLACE:
                c_min, c_max = get_track_precision_bounds(c_rule)
            eff_m = (
                c_rule
                if (m_rule is None or m_rule.mode in (TrackMode.FOLLOW_CREATED, TrackMode.RELATIVE_LAG))
                else m_rule
            )
            if eff_m and eff_m.mode == TrackMode.PARTIAL_REPLACE and (
                m_rule is None or m_rule.mode != TrackMode.RELATIVE_LAG
            ):
                m_min, m_max = get_track_precision_bounds(eff_m)
        elif rule.mode == RuleMode.YEAR_REPLACE:
            f_min, f_max = get_replace_precision_bounds(rule)
        derived_dirs = derive_realistic_folder_times(
            dir_children,
            item_times,
            {},
            rule.spread,
            rng=rng,
            min_bound=f_min,
            max_bound=f_max,
            c_min_bound=c_min,
            c_max_bound=c_max,
            m_min_bound=m_min,
            m_max_bound=m_max,
            enforce_order=rule.enforce_order,
        )
        for dpath in sorted(derived_dirs.keys(), key=lambda p: len(p.parts), reverse=True):
            if not dpath.is_dir():
                continue
            try:
                set_file_times(dpath, derived_dirs[dpath])
            except OSError as exc:
                logger.warning("Failed to set directory times for %s: %s", dpath, exc)

    return results
