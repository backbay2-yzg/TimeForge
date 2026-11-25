"""Rule engine for timestamp calculation and smart baseline alignment."""

from __future__ import annotations

import calendar
import random
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

from dateutil.relativedelta import relativedelta

from src.core.models import (
    FileInspection,
    ReplacePrecision,
    RuleMode,
    SpreadConfig,
    SpreadMode,
    TimeRule,
    TimestampSet,
    ensure_local_dt,
)


def safe_replace_year(dt: datetime, target_year: int) -> datetime:
    """Replace year on datetime while clamping Feb 29 -> Feb 28 for non-leap years."""
    dt = ensure_local_dt(dt)
    last_day = calendar.monthrange(target_year, dt.month)[1]
    day = min(dt.day, last_day)
    return dt.replace(year=target_year, day=day)


def safe_replace_partial(dt: datetime, rule: TimeRule) -> datetime:
    """Replace a cumulative prefix of datetime fields according to rule.replace_precision."""
    dt = ensure_local_dt(dt)
    year = rule.target_year
    prec = rule.replace_precision

    if prec == ReplacePrecision.YEAR:
        return safe_replace_year(dt, year)

    month = max(1, min(12, rule.target_month))
    last_day = calendar.monthrange(year, month)[1]

    if prec == ReplacePrecision.YEAR_MONTH:
        day = min(dt.day, last_day)
        return dt.replace(year=year, month=month, day=day)

    day = max(1, min(last_day, rule.target_day))
    if prec == ReplacePrecision.DATE:
        return dt.replace(year=year, month=month, day=day)

    hour = max(0, min(23, rule.target_hour))
    if prec == ReplacePrecision.DATE_HOUR:
        return dt.replace(year=year, month=month, day=day, hour=hour)

    minute = max(0, min(59, rule.target_minute))
    if prec == ReplacePrecision.DATE_HOUR_MINUTE:
        return dt.replace(year=year, month=month, day=day, hour=hour, minute=minute)

    raise ValueError(f"Unsupported ReplacePrecision: {prec}")


def get_replace_precision_bounds(rule: TimeRule) -> tuple[datetime, datetime]:
    """Return inclusive (min_dt, max_dt) bounds locking all replaced prefix units."""
    year = rule.target_year
    month = max(1, min(12, rule.target_month))
    last_day = calendar.monthrange(year, month)[1]
    day = max(1, min(last_day, rule.target_day))
    hour = max(0, min(23, rule.target_hour))
    minute = max(0, min(59, rule.target_minute))
    prec = rule.replace_precision

    if prec == ReplacePrecision.YEAR:
        return (
            ensure_local_dt(datetime(year, 1, 1, 0, 0, 0)),
            ensure_local_dt(datetime(year, 12, 31, 23, 59, 59)),
        )
    if prec == ReplacePrecision.YEAR_MONTH:
        return (
            ensure_local_dt(datetime(year, month, 1, 0, 0, 0)),
            ensure_local_dt(datetime(year, month, last_day, 23, 59, 59)),
        )
    if prec == ReplacePrecision.DATE:
        return (
            ensure_local_dt(datetime(year, month, day, 0, 0, 0)),
            ensure_local_dt(datetime(year, month, day, 23, 59, 59)),
        )
    if prec == ReplacePrecision.DATE_HOUR:
        return (
            ensure_local_dt(datetime(year, month, day, hour, 0, 0)),
            ensure_local_dt(datetime(year, month, day, hour, 59, 59)),
        )
    if prec == ReplacePrecision.DATE_HOUR_MINUTE:
        return (
            ensure_local_dt(datetime(year, month, day, hour, minute, 0)),
            ensure_local_dt(datetime(year, month, day, hour, minute, 59)),
        )
    raise ValueError(f"Unsupported ReplacePrecision: {prec}")


def resolve_baseline_times(
    inspection: FileInspection, smart_baseline: bool = True
) -> tuple[datetime, datetime]:
    """Choose the baseline (created, modified) pair according to smart baseline alignment."""
    fs_c = inspection.fs_times.created
    fs_m = inspection.fs_times.modified

    if not smart_baseline:
        return (fs_c, fs_m)

    ic = inspection.internal_created
    im = inspection.internal_modified
    if ic is not None or im is not None:
        base_c = ensure_local_dt(ic if ic is not None else im)  # type: ignore[arg-type]
        base_m = ensure_local_dt(im if im is not None else ic)  # type: ignore[arg-type]
        if base_c > base_m:
            base_c = base_m
        return (base_c, base_m)

    # No internal timestamps: detect Windows copy-reset symptom (NTFS CreationTime > LastWriteTime)
    if fs_c <= fs_m:
        return (fs_c, fs_m)
    return (fs_m, fs_m)


def _clamp_to_work_window(
    dt: datetime,
    work_start: time,
    work_end: time,
) -> datetime:
    """Return a time on the same date inside [work_start, work_end]."""
    start_dt = dt.replace(
        hour=work_start.hour,
        minute=work_start.minute,
        second=work_start.second,
        microsecond=0,
    )
    end_dt = dt.replace(
        hour=work_end.hour,
        minute=work_end.minute,
        second=work_end.second,
        microsecond=0,
    )
    if end_dt < start_dt:
        end_dt = start_dt
    if dt < start_dt:
        return start_dt
    if dt > end_dt:
        return end_dt
    return dt


def _generate_random_pair(
    rule: TimeRule, rng: random.Random
) -> tuple[datetime, datetime]:
    """Generate a random (created, modified) pair within [rand_start, rand_end]."""
    start = ensure_local_dt(rule.rand_start)
    end = ensure_local_dt(rule.rand_end)
    if end < start:
        end = start

    candidate_days: list[datetime] = []
    cur_date = start.date()
    end_date = end.date()
    while cur_date <= end_date:
        if not rule.rand_weekdays_only or cur_date.weekday() < 5:
            day_min = datetime.combine(cur_date, time(0, 0, 0), tzinfo=start.tzinfo)
            day_max = datetime.combine(cur_date, time(23, 59, 59), tzinfo=start.tzinfo)
            if rule.rand_work_hours_only:
                w_start = datetime.combine(cur_date, rule.rand_work_start, tzinfo=start.tzinfo)
                w_end = datetime.combine(cur_date, rule.rand_work_end, tzinfo=start.tzinfo)
                if w_end >= w_start:
                    day_min = max(day_min, w_start)
                    day_max = min(day_max, w_end)
            day_min = max(day_min, start)
            day_max = min(day_max, end)
            if day_max >= day_min:
                candidate_days.append((day_min, day_max))  # type: ignore[arg-type]
        cur_date += timedelta(days=1)

    if not candidate_days:
        # Relax weekday/work-hour filter cleanly if the user's window had no matching slots
        total_secs = max(0, int((end - start).total_seconds()))
        offset = rng.randint(0, total_secs) if total_secs > 0 else 0
        new_c = start + timedelta(seconds=offset)
        gap_secs = rng.randint(0, max(0, rule.rand_max_gap_minutes) * 60)
        new_m = min(end, new_c + timedelta(seconds=gap_secs))
        return (new_c, new_m)

    day_min, day_max = rng.choice(candidate_days)  # type: ignore[misc]
    span = max(0, int((day_max - day_min).total_seconds()))
    offset = rng.randint(0, span) if span > 0 else 0
    new_c = day_min + timedelta(seconds=offset)

    max_gap = max(0, rule.rand_max_gap_minutes) * 60
    gap = rng.randint(0, max_gap) if max_gap > 0 else 0
    new_m = new_c + timedelta(seconds=gap)
    if new_m > day_max:
        # Keep within day_max/work hours on the same day if possible, else clamp to end
        new_m = min(day_max, end)
    if rule.rand_work_hours_only and new_m.date() == new_c.date():
        new_m = min(new_m, _clamp_to_work_window(new_m, rule.rand_work_start, rule.rand_work_end))
        if new_m < new_c:
            new_m = new_c
    return (new_c, new_m)


def compute_target_timestamps(
    inspection: FileInspection,
    rule: TimeRule,
    rng: Optional[random.Random] = None,
) -> TimestampSet:
    """Compute target (created, modified, accessed) timestamps for an inspected item."""
    if rng is None:
        rng = random.Random()

    base_c, base_m = resolve_baseline_times(inspection, smart_baseline=rule.smart_baseline)

    if rule.mode == RuleMode.YEAR_REPLACE:
        new_c = safe_replace_partial(base_c, rule)
        new_m = safe_replace_partial(base_m, rule)
        new_a = new_m
    elif rule.mode == RuleMode.TIME_SHIFT:
        delta = relativedelta(
            years=rule.shift_years,
            days=rule.shift_days,
            hours=rule.shift_hours,
            minutes=rule.shift_minutes,
            seconds=rule.shift_seconds,
        )
        new_c = ensure_local_dt(base_c + delta)
        new_m = ensure_local_dt(base_m + delta)
        new_a = new_m
    elif rule.mode == RuleMode.FIXED:
        new_c = ensure_local_dt(rule.fixed_created)
        new_m = ensure_local_dt(rule.fixed_modified)
        new_a = ensure_local_dt(rule.fixed_accessed)
    elif rule.mode == RuleMode.RANDOM_RANGE:
        new_c, new_m = _generate_random_pair(rule, rng)
        new_a = new_m
    else:
        raise ValueError(f"Unsupported RuleMode: {rule.mode}")

    ts = TimestampSet(created=new_c, modified=new_m, accessed=new_a)
    if rule.enforce_order:
        ts = ts.clamped()
    return ts


def shift_single_datetime(
    dt: datetime,
    target_modified: datetime,
    rule: Optional[TimeRule] = None,
) -> datetime:
    """Transform an auxiliary embedded datetime (e.g. Office comment/revision date) consistently."""
    dt = ensure_local_dt(dt)
    target_modified = ensure_local_dt(target_modified)

    if rule is None:
        return safe_replace_year(dt, target_modified.year)

    if rule.mode == RuleMode.YEAR_REPLACE:
        shifted = safe_replace_partial(dt, rule)
    elif rule.mode == RuleMode.TIME_SHIFT:
        delta = relativedelta(
            years=rule.shift_years,
            days=rule.shift_days,
            hours=rule.shift_hours,
            minutes=rule.shift_minutes,
            seconds=rule.shift_seconds,
        )
        shifted = ensure_local_dt(dt + delta)
    elif rule.mode == RuleMode.FIXED:
        shifted = target_modified
    elif rule.mode == RuleMode.RANDOM_RANGE:
        shifted = safe_replace_year(dt, target_modified.year)
        if shifted > target_modified:
            shifted = target_modified
    else:
        shifted = safe_replace_year(dt, target_modified.year)

    if rule.enforce_order and shifted > target_modified:
        shifted = target_modified
    return shifted


def natural_sort_key(path: Path) -> list[tuple[int, object]]:
    """Return a Python-3-safe natural sort key splitting digits and text."""
    parts: list[tuple[int, object]] = []
    for seg in path.parts:
        for chunk in re.split(r"(\d+)", seg.lower()):
            if not chunk:
                continue
            if chunk.isdigit():
                parts.append((0, int(chunk)))
            else:
                parts.append((1, chunk))
    return parts


def deduplicate_second(
    dt: datetime,
    used_secs: set[int],
    direction: int = 1,
    min_dt: Optional[datetime] = None,
    max_dt: Optional[datetime] = None,
) -> datetime:
    """Shift dt by 1-second steps until its integer Unix second is unique in used_secs."""
    dt = ensure_local_dt(dt).replace(microsecond=0)
    min_bound = ensure_local_dt(min_dt).replace(microsecond=0) if min_dt else None
    max_bound = ensure_local_dt(max_dt).replace(microsecond=0) if max_dt else None

    if min_bound is not None and dt < min_bound:
        dt = min_bound
    if max_bound is not None and dt > max_bound:
        dt = max_bound

    def _in_bounds(cand: datetime) -> bool:
        if min_bound is not None and cand < min_bound:
            return False
        if max_bound is not None and cand > max_bound:
            return False
        return True

    sec = int(dt.timestamp())
    if sec not in used_secs:
        used_secs.add(sec)
        return dt

    step_dir = 1 if direction >= 0 else -1
    for step in range(1, 10001):
        cand = dt + timedelta(seconds=step * step_dir)
        if not _in_bounds(cand):
            break
        csec = int(cand.timestamp())
        if csec not in used_secs:
            used_secs.add(csec)
            return cand

    for step in range(1, 10001):
        cand = dt - timedelta(seconds=step * step_dir)
        if not _in_bounds(cand):
            break
        csec = int(cand.timestamp())
        if csec not in used_secs:
            used_secs.add(csec)
            return cand

    used_secs.add(sec)
    return dt


def apply_single_file_edit_gap(
    created: datetime,
    orig_gap_seconds: float,
    spread: SpreadConfig,
    rng: random.Random,
    max_dt: Optional[datetime] = None,
) -> datetime:
    """Compute modified timestamp preserving original edit duration or synthesizing one."""
    created = ensure_local_dt(created)
    if orig_gap_seconds > 0:
        modified = created + timedelta(seconds=int(round(orig_gap_seconds)))
    elif spread.auto_edit_gap:
        lo = max(0, min(spread.edit_gap_min_seconds, spread.edit_gap_max_seconds))
        hi = max(lo, spread.edit_gap_max_seconds)
        modified = created + timedelta(seconds=rng.randint(lo, hi))
    else:
        modified = created

    if max_dt is not None:
        max_bound = ensure_local_dt(max_dt)
        if modified > max_bound:
            modified = max(created, max_bound)
    return modified


def compute_batch_targets(
    inspections: list[FileInspection],
    rule: TimeRule,
    rng: Optional[random.Random] = None,
) -> list[TimestampSet]:
    """Compute target timestamps across a batch with optional jitter, stepping, and anti-collision."""
    if not inspections:
        return []
    if rng is None:
        rng = random.Random()

    spread = rule.spread
    raw_targets = [compute_target_timestamps(insp, rule, rng=rng) for insp in inspections]

    if (
        spread.spread_mode == SpreadMode.NONE
        and not spread.auto_edit_gap
        and rule.mode != RuleMode.RANDOM_RANGE
    ):
        return raw_targets

    orig_gaps = [
        max(0.0, (ts.modified - ts.created).total_seconds()) for ts in raw_targets
    ]

    min_bound: Optional[datetime] = None
    max_bound: Optional[datetime] = None
    if rule.mode == RuleMode.YEAR_REPLACE:
        min_bound, max_bound = get_replace_precision_bounds(rule)
    elif rule.mode == RuleMode.RANDOM_RANGE:
        min_bound = ensure_local_dt(rule.rand_start)
        max_bound = ensure_local_dt(rule.rand_end)
        if max_bound < min_bound:
            max_bound = min_bound

    def _clamp_dt(dt: datetime) -> datetime:
        if min_bound is not None and dt < min_bound:
            dt = min_bound
        if max_bound is not None and dt > max_bound:
            dt = max_bound
        return dt

    n = len(inspections)
    c_list: list[datetime] = [ts.created for ts in raw_targets]
    m_list: list[datetime] = [ts.modified for ts in raw_targets]
    order = list(range(n))

    if spread.spread_mode == SpreadMode.JITTER:
        jit = max(0, spread.jitter_seconds)
        for i in range(n):
            delta = rng.randint(-jit, jit) if jit > 0 else 0
            c = _clamp_dt(raw_targets[i].created + timedelta(seconds=delta))
            m = apply_single_file_edit_gap(c, orig_gaps[i], spread, rng, max_dt=max_bound)
            c_list[i] = c
            m_list[i] = m
    elif spread.spread_mode == SpreadMode.SEQUENTIAL_STEP:
        if spread.sort_by == "name":
            order = sorted(range(n), key=lambda i: natural_sort_key(inspections[i].path))
        else:
            order = sorted(range(n), key=lambda i: raw_targets[i].modified)

        lo = max(1, min(spread.step_min_seconds, spread.step_max_seconds))
        hi = max(lo, spread.step_max_seconds)
        cur_c = _clamp_dt(raw_targets[order[0]].created)
        for pos, idx in enumerate(order):
            if pos > 0:
                cur_c = _clamp_dt(cur_c + timedelta(seconds=rng.randint(lo, hi)))
            c_list[idx] = cur_c
            m_list[idx] = apply_single_file_edit_gap(
                cur_c, orig_gaps[idx], spread, rng, max_dt=max_bound
            )
    else:
        for i in range(n):
            c = _clamp_dt(raw_targets[i].created)
            m = apply_single_file_edit_gap(c, orig_gaps[i], spread, rng, max_dt=max_bound)
            c_list[i] = c
            m_list[i] = m

    if spread.avoid_duplicate_seconds:
        used_c: set[int] = set()
        used_m: set[int] = set()
        for idx in order:
            c = deduplicate_second(
                c_list[idx], used_c, direction=1, min_dt=min_bound, max_dt=max_bound
            )
            m_floor = max(c, min_bound) if min_bound is not None else c
            m = deduplicate_second(
                max(m_list[idx], c),
                used_m,
                direction=1,
                min_dt=m_floor,
                max_dt=max_bound,
            )
            c_list[idx] = c
            m_list[idx] = m

    out: list[TimestampSet] = []
    for i in range(n):
        ts = TimestampSet(created=c_list[i], modified=m_list[i], accessed=m_list[i])
        if rule.enforce_order:
            ts = ts.clamped()
        out.append(ts)
    return out


def derive_realistic_folder_times(
    dir_children: dict[Path, list[Path]],
    item_times: dict[Path, TimestampSet],
    empty_dir_fallback: dict[Path, TimestampSet],
    spread: SpreadConfig,
    rng: Optional[random.Random] = None,
    min_bound: Optional[datetime] = None,
    max_bound: Optional[datetime] = None,
) -> dict[Path, TimestampSet]:
    """Derive bottom-up directory timestamps respecting child extrema and natural lead/lag."""
    if rng is None:
        rng = random.Random()

    def _tighten_bounds(
        base_floor: datetime,
        base_ceil: datetime,
        low_ref: datetime,
        high_ref: datetime,
    ) -> tuple[datetime, datetime]:
        floor_dt = base_floor
        if min_bound is not None:
            mb = ensure_local_dt(min_bound)
            if mb <= low_ref:
                floor_dt = max(floor_dt, mb)
        ceil_dt = base_ceil
        if max_bound is not None:
            xb = ensure_local_dt(max_bound)
            if xb >= high_ref.replace(microsecond=0):
                ceil_dt = min(ceil_dt, xb)
        if ceil_dt < floor_dt:
            ceil_dt = floor_dt
        return floor_dt, ceil_dt

    used_c: set[int] = {
        int(ensure_local_dt(ts.created).replace(microsecond=0).timestamp())
        for ts in item_times.values()
    }
    used_m: set[int] = {
        int(ensure_local_dt(ts.modified).replace(microsecond=0).timestamp())
        for ts in item_times.values()
    }

    lead_lo = max(0, min(spread.folder_lead_min_seconds, spread.folder_lead_max_seconds))
    lead_hi = max(lead_lo, spread.folder_lead_max_seconds)
    lag_lo = max(0, min(spread.folder_lag_min_seconds, spread.folder_lag_max_seconds))
    lag_hi = max(lag_lo, spread.folder_lag_max_seconds)

    derived: dict[Path, TimestampSet] = {}
    for dpath in sorted(dir_children.keys(), key=lambda p: len(p.parts), reverse=True):
        child_ts = [
            item_times[ch] for ch in dir_children[dpath] if ch in item_times
        ]
        if not child_ts:
            fb = empty_dir_fallback.get(dpath)
            if fb is None:
                continue
            dir_c = fb.created
            dir_m = fb.modified
            dir_a = fb.accessed
            if spread.realistic_folder_times and spread.avoid_duplicate_seconds:
                year_floor = dir_c.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
                year_ceil = dir_m.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
                floor_dt, ceil_dt = _tighten_bounds(year_floor, year_ceil, dir_c, dir_m)
                dir_c = deduplicate_second(dir_c, used_c, direction=-1, min_dt=floor_dt, max_dt=ceil_dt)
                dir_m = deduplicate_second(max(dir_c, dir_m), used_m, direction=1, min_dt=dir_c, max_dt=ceil_dt)
                dir_a = max(dir_m, dir_a)
            ts = TimestampSet(created=dir_c, modified=dir_m, accessed=dir_a).clamped()
            item_times[dpath] = ts
            derived[dpath] = ts
            continue

        earliest_c = min(t.created for t in child_ts)
        latest_m = max(t.modified for t in child_ts)
        latest_a = max(t.accessed for t in child_ts)

        if spread.realistic_folder_times:
            year_floor = earliest_c.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
            year_ceil = latest_m.replace(
                month=12, day=31, hour=23, minute=59, second=59, microsecond=0
            )
            floor_dt, ceil_dt = _tighten_bounds(year_floor, year_ceil, earliest_c, latest_m)
            lead = rng.randint(lead_lo, lead_hi)
            lag = rng.randint(lag_lo, lag_hi)
            dir_c = max(floor_dt, earliest_c - timedelta(seconds=lead))
            dir_m = min(ceil_dt, latest_m + timedelta(seconds=lag))
            if spread.avoid_duplicate_seconds:
                dir_c = deduplicate_second(
                    dir_c, used_c, direction=-1, min_dt=floor_dt, max_dt=earliest_c
                )
                dir_m = deduplicate_second(
                    max(dir_c, dir_m), used_m, direction=1, min_dt=max(dir_c, latest_m), max_dt=ceil_dt
                )
            dir_a = max(dir_m, latest_a)
            ts = TimestampSet(created=dir_c, modified=dir_m, accessed=dir_a).clamped()
        else:
            ts = TimestampSet(
                created=earliest_c,
                modified=latest_m,
                accessed=max(latest_m, latest_a),
            ).clamped()

        item_times[dpath] = ts
        derived[dpath] = ts

    return derived

