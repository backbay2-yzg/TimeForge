"""Copy planner and executor with offset/random dispersion, metadata sync, and realistic folder times."""

from __future__ import annotations

import logging
import os
import random
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from dateutil.relativedelta import relativedelta

from src.core.models import (
    CopyOptions,
    CopyPlanEntry,
    CopyTimeMode,
    FileInspection,
    ProcessOptions,
    RuleMode,
    TimeRule,
    TimestampSet,
    TrackMode,
    TrackRule,
    ensure_local_dt,
)
from src.core.rule_engine import (
    _generate_random_pair,
    apply_single_file_edit_gap,
    compute_dual_track_batch,
    deduplicate_second,
    derive_realistic_folder_times,
    get_track_precision_bounds,
    natural_sort_key,
)
from src.core.win_fs import (
    _win_path,
    atomic_replace,
    clear_protected_attributes,
    compute_relative_mappings,
    get_file_attributes,
    get_file_times,
    is_reparse_or_link,
    make_unique_name,
    preserve_file_attributes,
    set_file_times,
    validate_path_within_root,
)

logger = logging.getLogger(__name__)


def _detect_handler(path: Path):
    """Lazily import handler registry to avoid loading format libraries at app startup."""
    from src.core.handlers import detect_handler

    return detect_handler(path)


def _smart_copy_baseline(orig: TimestampSet) -> tuple[datetime, datetime]:
    """Use (created, modified) when consistent; otherwise use modified for both."""
    if orig.created <= orig.modified:
        return (orig.created, orig.modified)
    return (orig.modified, orig.modified)


def _walk_copy_tree(
    src_paths: list[Path],
    dst_root: Path,
    preserve_structure: bool,
) -> tuple[
    list[tuple[Path, Path, str, TimestampSet]],  # files: (src, dst, rel_display, orig_ts)
    dict[Path, tuple[Path, str, TimestampSet]],  # dirs: dst -> (src, rel_display, orig_ts)
    dict[Path, list[Path]],                      # dir_children: parent_dst -> [child_dst, ...]
]:
    dst_root = Path(os.path.abspath(os.fspath(dst_root)))
    files: list[tuple[Path, Path, str, TimestampSet]] = []
    dirs: dict[Path, tuple[Path, str, TimestampSet]] = {}
    dir_children: dict[Path, list[Path]] = {}
    seen_srcs: set[str] = set()
    used_dst_names: dict[str, set[str]] = {}

    def _dedup_dst_file(candidate: Path) -> Path:
        parent_key = os.path.normcase(str(candidate.parent))
        used = used_dst_names.setdefault(parent_key, set())
        unique_name = make_unique_name(candidate.name, False, used)
        return candidate.parent / unique_name

    def _add_child(parent_d: Path, child_p: Path) -> None:
        children = dir_children.setdefault(parent_d, [])
        if child_p not in children:
            children.append(child_p)

    def _ensure_dir_record(src_d: Path, dst_d: Path) -> None:
        if dst_d not in dirs and dst_d != dst_root:
            try:
                rel_s = dst_d.relative_to(dst_root).as_posix()
            except ValueError:
                rel_s = dst_d.name
            try:
                ts = get_file_times(src_d)
            except OSError as exc:
                logger.warning("Failed to read dir times for %s: %s", src_d, exc)
                now_dt = ensure_local_dt(datetime.now())
                ts = TimestampSet(created=now_dt, modified=now_dt, accessed=now_dt)
            dirs[dst_d] = (src_d, rel_s, ts)
            dir_children.setdefault(dst_d, [])

    base_mappings = compute_relative_mappings(src_paths, preserve_structure=preserve_structure)
    for src_item, rel_base in base_mappings:
        if is_reparse_or_link(src_item):
            logger.warning("Skipping symlink/junction during copy planning: %s", src_item)
            continue
        if not src_item.exists():
            continue
        if src_item.is_file():
            skey = os.path.normcase(str(src_item))
            if skey in seen_srcs:
                continue
            seen_srcs.add(skey)
            dst_file = validate_path_within_root(_dedup_dst_file(dst_root / rel_base), dst_root)
            if os.path.normcase(str(src_item)) == os.path.normcase(str(dst_file)):
                raise ValueError(f"目标路径不能与源文件路径相同: {dst_file}")
            orig_ts = get_file_times(src_item)
            try:
                rel_disp = dst_file.relative_to(dst_root).as_posix()
            except ValueError:
                rel_disp = dst_file.name
            files.append((src_item, dst_file, rel_disp, orig_ts))
            if preserve_structure:
                cur_src = src_item.parent
                cur_dst = dst_file.parent
                child_dst = dst_file
                while cur_dst != dst_root and cur_src != cur_src.parent:
                    _ensure_dir_record(cur_src, cur_dst)
                    _add_child(cur_dst, child_dst)
                    child_dst = cur_dst
                    cur_src = cur_src.parent
                    cur_dst = cur_dst.parent
        elif src_item.is_dir():
            if dst_root == src_item or dst_root.is_relative_to(src_item):
                raise ValueError(f"目标目录不能位于源目录内部: {dst_root}")
            dst_base = validate_path_within_root(dst_root / rel_base, dst_root)
            _ensure_dir_record(src_item, dst_base)
            # Also register ancestor directories if rel_base has multiple segments (e.g., cross-drive)
            cur_dst = dst_base.parent
            cur_src = src_item.parent
            child_dst = dst_base
            while cur_dst != dst_root and cur_src != cur_src.parent:
                _ensure_dir_record(cur_src, cur_dst)
                _add_child(cur_dst, child_dst)
                child_dst = cur_dst
                cur_src = cur_src.parent
                cur_dst = cur_dst.parent

            for root_str, dirnames, filenames in os.walk(src_item, followlinks=False):
                root_p = Path(root_str)
                kept_dirs: list[str] = []
                for dname in dirnames:
                    sd = root_p / dname
                    if is_reparse_or_link(sd):
                        logger.warning("Skipping symlink/junction directory in copy walk: %s", sd)
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                rel_sub = root_p.relative_to(src_item)
                cur_dst_dir = dst_base if str(rel_sub) == "." else dst_base / rel_sub
                _ensure_dir_record(root_p, cur_dst_dir)

                for dname in sorted(dirnames):
                    sd = root_p / dname
                    dd = cur_dst_dir / dname
                    _ensure_dir_record(sd, dd)
                    _add_child(cur_dst_dir, dd)

                for fname in sorted(filenames):
                    sf = root_p / fname
                    if is_reparse_or_link(sf):
                        logger.warning("Skipping symlink file in copy walk: %s", sf)
                        continue
                    skey = os.path.normcase(str(sf))
                    if skey in seen_srcs:
                        continue
                    seen_srcs.add(skey)
                    df = validate_path_within_root(_dedup_dst_file(cur_dst_dir / fname), dst_root)
                    if os.path.normcase(str(sf)) == os.path.normcase(str(df)):
                        raise ValueError(f"目标路径不能与源文件路径相同: {df}")
                    orig_ts = get_file_times(sf)
                    try:
                        rel_disp = df.relative_to(dst_root).as_posix()
                    except ValueError:
                        rel_disp = df.name
                    files.append((sf, df, rel_disp, orig_ts))
                    _add_child(cur_dst_dir, df)

    return files, dirs, dir_children


def build_copy_plan(
    src_paths: list[Path],
    dst_root: Path,
    options: CopyOptions,
    rng: Optional[random.Random] = None,
) -> list[CopyPlanEntry]:
    """Build a complete preview/execution copy plan for files and nested directories."""
    if rng is None:
        rng = random.Random()

    files, dirs, dir_children = _walk_copy_tree(
        src_paths, dst_root, preserve_structure=options.preserve_structure
    )
    if not files and not dirs:
        return []

    spread = options.spread
    delta = relativedelta(
        years=options.shift_years,
        days=options.shift_days,
        hours=options.shift_hours,
        minutes=options.shift_minutes,
        seconds=options.shift_seconds,
    )

    file_planned: dict[Path, TimestampSet] = {}

    if options.is_pure_exact:
        for _src, dst, _rel, orig_ts in files:
            file_planned[dst] = orig_ts
        entries: list[CopyPlanEntry] = []
        for src, dst, rel, orig_ts in files:
            entries.append(
                CopyPlanEntry(
                    src=src,
                    dst=dst,
                    rel_display=rel,
                    is_dir=False,
                    orig_times=orig_ts,
                    planned_times=orig_ts,
                )
            )
        for dst, (src, rel, orig_ts) in dirs.items():
            entries.append(
                CopyPlanEntry(
                    src=src,
                    dst=dst,
                    rel_display=rel,
                    is_dir=True,
                    orig_times=orig_ts,
                    planned_times=orig_ts,
                )
            )
        entries.sort(key=lambda e: (natural_sort_key(Path(e.rel_display)), 0 if e.is_dir else 1))
        return entries

    if options.is_dual_track:
        c_rule = options.created_rule or TrackRule(mode=TrackMode.KEEP_ORIGINAL)
        m_rule = options.modified_rule or TrackRule(mode=TrackMode.FOLLOW_CREATED)

        file_inputs = [(dst, orig_ts, None, None) for _src, dst, _rel, orig_ts in files]
        file_targets = compute_dual_track_batch(
            file_inputs,
            c_rule,
            m_rule,
            spread,
            smart_baseline=options.smart_baseline,
            enforce_order=options.enforce_order,
            accessed_policy=options.accessed_policy,
            rng=rng,
        )
        item_times: dict[Path, TimestampSet] = {}
        for (_src, dst, _rel, _orig_ts), ts in zip(files, file_targets):
            file_planned[dst] = ts
            item_times[dst] = ts

        empty_dirs = [
            (dst_dir, dirs[dst_dir][2])
            for dst_dir in dirs
            if not dir_children.get(dst_dir)
        ]
        empty_dir_fallback: dict[Path, TimestampSet] = {}
        if empty_dirs:
            empty_inputs = [(d_path, d_ts, None, None) for d_path, d_ts in empty_dirs]
            empty_targets = compute_dual_track_batch(
                empty_inputs,
                c_rule,
                m_rule,
                spread,
                smart_baseline=options.smart_baseline,
                enforce_order=options.enforce_order,
                accessed_policy=options.accessed_policy,
                rng=rng,
            )
            for (d_path, _d_ts), ts in zip(empty_dirs, empty_targets):
                empty_dir_fallback[d_path] = ts

        c_min: Optional[datetime] = None
        c_max: Optional[datetime] = None
        m_min: Optional[datetime] = None
        m_max: Optional[datetime] = None
        if c_rule.mode == TrackMode.PARTIAL_REPLACE:
            c_min, c_max = get_track_precision_bounds(c_rule)
        eff_m = (
            c_rule
            if m_rule.mode in (TrackMode.FOLLOW_CREATED, TrackMode.RELATIVE_LAG)
            else m_rule
        )
        if eff_m.mode == TrackMode.PARTIAL_REPLACE and m_rule.mode != TrackMode.RELATIVE_LAG:
            m_min, m_max = get_track_precision_bounds(eff_m)

        dir_planned = derive_realistic_folder_times(
            dir_children,
            item_times,
            empty_dir_fallback,
            spread,
            rng=rng,
            c_min_bound=c_min,
            c_max_bound=c_max,
            m_min_bound=m_min,
            m_max_bound=m_max,
            enforce_order=options.enforce_order,
        )

        entries = []
        for dst, (src, rel, orig_ts) in dirs.items():
            entries.append(
                CopyPlanEntry(
                    src=src,
                    dst=dst,
                    rel_display=rel,
                    is_dir=True,
                    orig_times=orig_ts,
                    planned_times=dir_planned.get(dst, orig_ts),
                )
            )
        for src, dst, rel, orig_ts in files:
            entries.append(
                CopyPlanEntry(
                    src=src,
                    dst=dst,
                    rel_display=rel,
                    is_dir=False,
                    orig_times=orig_ts,
                    planned_times=file_planned[dst],
                )
            )
        entries.sort(key=lambda e: (natural_sort_key(Path(e.rel_display)), 0 if e.is_dir else 1))
        return entries

    # Non-EXACT modes: compute file targets first
    n_files = len(files)
    file_c: list[datetime] = []
    file_m: list[datetime] = []
    orig_gaps: list[float] = []
    baselines: list[tuple[datetime, datetime]] = []

    for _src, _dst, _rel, orig_ts in files:
        bc, bm = _smart_copy_baseline(orig_ts)
        baselines.append((bc, bm))
        orig_gaps.append(max(0.0, (bm - bc).total_seconds()))

    order = list(range(n_files))
    min_bound: Optional[datetime] = None
    max_bound: Optional[datetime] = None

    if options.mode == CopyTimeMode.OFFSET_JITTER:
        jit = max(0, spread.jitter_seconds)
        for i in range(n_files):
            bc, _bm = baselines[i]
            shifted_c = ensure_local_dt(bc + delta)
            j_sec = rng.randint(-jit, jit) if jit > 0 else 0
            new_c = shifted_c + timedelta(seconds=j_sec)
            new_m = apply_single_file_edit_gap(new_c, orig_gaps[i], spread, rng)
            file_c.append(new_c)
            file_m.append(new_m)

    elif options.mode == CopyTimeMode.SEQUENTIAL_STEP:
        file_c = [baselines[i][0] for i in range(n_files)]
        file_m = [baselines[i][1] for i in range(n_files)]
        if n_files > 0:
            if spread.sort_by == "name":
                order = sorted(range(n_files), key=lambda i: natural_sort_key(files[i][1]))
            else:
                order = sorted(range(n_files), key=lambda i: files[i][3].modified)

            if options.use_custom_start:
                cur_c = ensure_local_dt(options.custom_start)
            else:
                cur_c = ensure_local_dt(baselines[order[0]][0] + delta)

            lo = max(1, min(spread.step_min_seconds, spread.step_max_seconds))
            hi = max(lo, spread.step_max_seconds)
            for pos, idx in enumerate(order):
                if pos > 0:
                    cur_c = cur_c + timedelta(seconds=rng.randint(lo, hi))
                file_c[idx] = cur_c
                file_m[idx] = apply_single_file_edit_gap(cur_c, orig_gaps[idx], spread, rng)

    elif options.mode == CopyTimeMode.RANDOM_RANGE:
        min_bound = ensure_local_dt(options.rand_start)
        max_bound = ensure_local_dt(options.rand_end)
        if max_bound < min_bound:
            max_bound = min_bound

        temp_rule = TimeRule(
            mode=RuleMode.RANDOM_RANGE,
            rand_start=min_bound,
            rand_end=max_bound,
            rand_work_hours_only=options.rand_work_hours_only,
            rand_work_start=options.rand_work_start,
            rand_work_end=options.rand_work_end,
            rand_weekdays_only=options.rand_weekdays_only,
            rand_max_gap_minutes=0,
        )
        generated_c = [_generate_random_pair(temp_rule, rng)[0] for _ in range(n_files)]
        if options.rand_sort_ascending and n_files > 0:
            generated_c.sort()
            order = sorted(range(n_files), key=lambda i: natural_sort_key(files[i][1]))
        else:
            order = list(range(n_files))

        file_c = [generated_c[0]] * n_files if n_files > 0 else []
        file_m = [generated_c[0]] * n_files if n_files > 0 else []
        for pos, idx in enumerate(order):
            c_val = generated_c[pos]
            m_val = apply_single_file_edit_gap(
                c_val, orig_gaps[idx], spread, rng, max_dt=max_bound
            )
            file_c[idx] = c_val
            file_m[idx] = m_val

    # Anti-collision deduplication across all files
    if spread.avoid_duplicate_seconds and n_files > 0:
        used_c: set[int] = set()
        used_m: set[int] = set()
        for idx in order:
            c_val = deduplicate_second(
                file_c[idx], used_c, direction=1, min_dt=min_bound, max_dt=max_bound
            )
            m_floor = max(c_val, min_bound) if min_bound is not None else c_val
            m_val = deduplicate_second(
                max(file_m[idx], c_val),
                used_m,
                direction=1,
                min_dt=m_floor,
                max_dt=max_bound,
            )
            file_c[idx] = c_val
            file_m[idx] = m_val

    item_times: dict[Path, TimestampSet] = {}
    for i, (_src, dst, _rel, _orig_ts) in enumerate(files):
        ts = TimestampSet(created=file_c[i], modified=file_m[i], accessed=file_m[i]).clamped()
        file_planned[dst] = ts
        item_times[dst] = ts

    # Prepare fallback times for any empty directories
    empty_dir_fallback: dict[Path, TimestampSet] = {}
    for dst_dir, (_src_d, _rel_d, orig_ts) in dirs.items():
        if dir_children.get(dst_dir):
            continue
        bc, bm = _smart_copy_baseline(orig_ts)
        gap = max(0.0, (bm - bc).total_seconds())
        if options.mode == CopyTimeMode.OFFSET_JITTER:
            jit = max(0, spread.jitter_seconds)
            dc = ensure_local_dt(bc + delta) + timedelta(
                seconds=(rng.randint(-jit, jit) if jit > 0 else 0)
            )
            dm = apply_single_file_edit_gap(dc, gap, spread, rng)
        elif options.mode == CopyTimeMode.SEQUENTIAL_STEP:
            dc = ensure_local_dt(options.custom_start if options.use_custom_start else bc + delta)
            dm = apply_single_file_edit_gap(dc, gap, spread, rng)
        else:
            temp_rule = TimeRule(
                mode=RuleMode.RANDOM_RANGE,
                rand_start=ensure_local_dt(options.rand_start),
                rand_end=ensure_local_dt(options.rand_end),
                rand_work_hours_only=options.rand_work_hours_only,
                rand_work_start=options.rand_work_start,
                rand_work_end=options.rand_work_end,
                rand_weekdays_only=options.rand_weekdays_only,
                rand_max_gap_minutes=0,
            )
            dc, _ = _generate_random_pair(temp_rule, rng)
            dm = apply_single_file_edit_gap(dc, gap, spread, rng, max_dt=temp_rule.rand_end)
        empty_dir_fallback[dst_dir] = TimestampSet(created=dc, modified=dm, accessed=dm).clamped()

    dir_planned = derive_realistic_folder_times(
        dir_children,
        item_times,
        empty_dir_fallback,
        spread,
        rng=rng,
        min_bound=min_bound,
        max_bound=max_bound,
    )

    entries: list[CopyPlanEntry] = []
    for dst, (src, rel, orig_ts) in dirs.items():
        entries.append(
            CopyPlanEntry(
                src=src,
                dst=dst,
                rel_display=rel,
                is_dir=True,
                orig_times=orig_ts,
                planned_times=dir_planned.get(dst, orig_ts),
            )
        )
    for src, dst, rel, orig_ts in files:
        entries.append(
            CopyPlanEntry(
                src=src,
                dst=dst,
                rel_display=rel,
                is_dir=False,
                orig_times=orig_ts,
                planned_times=file_planned[dst],
            )
        )

    entries.sort(key=lambda e: (natural_sort_key(Path(e.rel_display)), 0 if e.is_dir else 1))
    return entries


def execute_copy_plan(
    plan: list[CopyPlanEntry],
    options: CopyOptions,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> list[dict]:
    """Execute a previewed CopyPlanEntry list, optionally syncing metadata, and verify NTFS times."""
    dir_entries = [e for e in plan if e.is_dir]
    file_entries = [e for e in plan if not e.is_dir]

    # Create all directories top-down first
    for d in sorted(dir_entries, key=lambda e: len(e.dst.parts)):
        d.dst.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    total = len(file_entries) + len(dir_entries)
    done = 0

    meta_opts = ProcessOptions(
        output_mode="in_place",
        create_backup=False,
        sync_folder_times=False,
        rewrite_ooxml_zip_times=True,
        clean_pdf_history=True,
        shift_office_revisions=False,
    )

    for fe in file_entries:
        if cancel_flag and cancel_flag():
            break
        done += 1
        if progress_cb:
            progress_cb(done, max(total, 1), f"复制文件: {fe.src.name}")

        tmp_dst: Optional[Path] = None
        try:
            if os.path.normcase(str(fe.src)) == os.path.normcase(str(fe.dst)):
                raise ValueError(f"源路径与目标路径相同: {fe.dst}")
            fe.dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                src_attrs = get_file_attributes(fe.src)
            except OSError as attr_exc:
                logger.warning("Failed to read source attributes for %s: %s", fe.src, attr_exc)
                src_attrs = None

            # Preserve extension on sibling temp file so detect_handler matches format accurately
            tmp_dst = fe.dst.parent / f".tf_cp_{uuid.uuid4().hex[:8]}_{fe.dst.name}"
            shutil.copyfile(_win_path(fe.src), _win_path(tmp_dst))

            updated_layers: list[str] = []
            meta_error: Optional[str] = None
            if not options.is_pure_exact and options.sync_internal_metadata:
                try:
                    handler = _detect_handler(tmp_dst)
                    updated_layers = handler.apply(tmp_dst, fe.planned_times, meta_opts)
                except Exception as meta_exc:
                    logger.warning(
                        "Internal metadata sync failed during copy for %s: %s",
                        fe.dst,
                        meta_exc,
                    )
                    meta_error = str(meta_exc)
                    updated_layers = []

            set_file_times(tmp_dst, fe.planned_times)
            atomic_replace(tmp_dst, fe.dst)
            tmp_dst = None
            set_file_times(fe.dst, fe.planned_times)
            preserve_file_attributes(src_attrs, fe.dst)
            updated_layers.append("Win32 NTFS 时间戳")
            verified = get_file_times(fe.dst)
            matched = (
                abs((fe.planned_times.created - verified.created).total_seconds()) < 2.0
                and abs((fe.planned_times.modified - verified.modified).total_seconds()) < 2.0
            )
            entry_res: dict = {
                "src": fe.src,
                "dst": fe.dst,
                "rel_display": fe.rel_display,
                "is_dir": False,
                "orig_times": fe.orig_times,
                "planned_times": fe.planned_times,
                "dst_times": verified,
                "updated_layers": updated_layers,
                "matched": matched,
            }
            if meta_error is not None:
                entry_res["metadata_error"] = meta_error
            results.append(entry_res)
        except Exception as exc:
            logger.error("Failed copying %s -> %s: %s", fe.src, fe.dst, exc)
            if tmp_dst is not None and tmp_dst.exists():
                try:
                    clear_protected_attributes(tmp_dst)
                    tmp_dst.unlink()
                except OSError as rm_exc:
                    logger.warning("Failed to remove temp copy file %s: %s", tmp_dst, rm_exc)
            results.append(
                {
                    "src": fe.src,
                    "dst": fe.dst,
                    "rel_display": fe.rel_display,
                    "is_dir": False,
                    "orig_times": fe.orig_times,
                    "planned_times": fe.planned_times,
                    "dst_times": fe.orig_times,
                    "updated_layers": [],
                    "matched": False,
                    "error": str(exc),
                }
            )

    # Apply directory timestamps bottom-up (deepest first)
    for de in sorted(dir_entries, key=lambda e: len(e.dst.parts), reverse=True):
        if cancel_flag and cancel_flag():
            break
        done += 1
        if progress_cb:
            progress_cb(done, max(total, 1), f"设置目录时间: {de.dst.name}")
        try:
            if not de.dst.exists():
                de.dst.mkdir(parents=True, exist_ok=True)
            set_file_times(de.dst, de.planned_times)
            verified = get_file_times(de.dst)
            matched = (
                abs((de.planned_times.created - verified.created).total_seconds()) < 2.0
                and abs((de.planned_times.modified - verified.modified).total_seconds()) < 2.0
            )
            results.append(
                {
                    "src": de.src,
                    "dst": de.dst,
                    "rel_display": de.rel_display,
                    "is_dir": True,
                    "orig_times": de.orig_times,
                    "planned_times": de.planned_times,
                    "dst_times": verified,
                    "updated_layers": ["Win32 NTFS 目录时间"],
                    "matched": matched,
                }
            )
        except Exception as exc:
            logger.error("Failed setting directory times for %s: %s", de.dst, exc)
            results.append(
                {
                    "src": de.src,
                    "dst": de.dst,
                    "rel_display": de.rel_display,
                    "is_dir": True,
                    "orig_times": de.orig_times,
                    "planned_times": de.planned_times,
                    "dst_times": de.orig_times,
                    "updated_layers": [],
                    "matched": False,
                    "error": str(exc),
                }
            )

    return results
