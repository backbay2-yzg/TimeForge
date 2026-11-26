"""Rule engine for timestamp calculation and smart baseline alignment."""

from __future__ import annotations

import calendar
import logging
import random
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

from dateutil.relativedelta import relativedelta

from src.core.models import (
    AccessedPolicy,
    FileInspection,
    ReplacePrecision,
    RuleMode,
    SpreadConfig,
    SpreadMode,
    TimeRule,
    TimestampSet,
    TrackMode,
    TrackRule,
    ensure_local_dt,
)

logger = logging.getLogger(__name__)
_NATURAL_SORT_RE = re.compile(r"(\d+)")
_MIN_WIN32_YEAR = 1601
_MAX_WIN32_YEAR = 9999


def _clamp_year(year: int) -> int:
    """Clamp target year into Win32 FILETIME & Python datetime supported range [1601, 9999]."""
    return max(_MIN_WIN32_YEAR, min(_MAX_WIN32_YEAR, int(year)))


def safe_replace_year(dt: datetime, target_year: int) -> datetime:
    """Replace year on datetime while clamping Feb 29 -> Feb 28 for non-leap years."""
    dt = ensure_local_dt(dt)
    year = _clamp_year(target_year)
    last_day = calendar.monthrange(year, dt.month)[1]
    day = min(dt.day, last_day)
    return ensure_local_dt(dt.replace(year=year, day=day, tzinfo=None))


def safe_replace_partial(dt: datetime, rule: TimeRule) -> datetime:
    """Replace a cumulative prefix of datetime fields according to rule.replace_precision."""
    return _safe_replace_partial_fields(
        dt,
        rule.replace_precision,
        rule.target_year,
        rule.target_month,
        rule.target_day,
        rule.target_hour,
        rule.target_minute,
    )


def safe_replace_partial_track(dt: datetime, track: TrackRule) -> datetime:
    """Replace a cumulative prefix of datetime fields according to track.replace_precision."""
    return _safe_replace_partial_fields(
        dt,
        track.replace_precision,
        track.target_year,
        track.target_month,
        track.target_day,
        track.target_hour,
        track.target_minute,
    )


def _safe_replace_partial_fields(
    dt: datetime,
    prec: ReplacePrecision,
    target_year: int,
    target_month: int,
    target_day: int,
    target_hour: int,
    target_minute: int,
) -> datetime:
    dt = ensure_local_dt(dt)
    year = _clamp_year(target_year)

    if prec == ReplacePrecision.YEAR:
        return safe_replace_year(dt, year)

    month = max(1, min(12, target_month))
    last_day = calendar.monthrange(year, month)[1]

    if prec == ReplacePrecision.YEAR_MONTH:
        day = min(dt.day, last_day)
        return ensure_local_dt(dt.replace(year=year, month=month, day=day, tzinfo=None))

    day = max(1, min(last_day, target_day))
    if prec == ReplacePrecision.DATE:
        return ensure_local_dt(dt.replace(year=year, month=month, day=day, tzinfo=None))

    hour = max(0, min(23, target_hour))
    if prec == ReplacePrecision.DATE_HOUR:
        return ensure_local_dt(
            dt.replace(year=year, month=month, day=day, hour=hour, tzinfo=None)
        )

    minute = max(0, min(59, target_minute))
    if prec == ReplacePrecision.DATE_HOUR_MINUTE:
        return ensure_local_dt(
            dt.replace(year=year, month=month, day=day, hour=hour, minute=minute, tzinfo=None)
        )

    raise ValueError(f"Unsupported ReplacePrecision: {prec}")


def _get_precision_bounds_fields(
    prec: ReplacePrecision,
    target_year: int,
    target_month: int,
    target_day: int,
    target_hour: int,
    target_minute: int,
) -> tuple[datetime, datetime]:
    year = _clamp_year(target_year)
    month = max(1, min(12, target_month))
    last_day = calendar.monthrange(year, month)[1]
    day = max(1, min(last_day, target_day))
    hour = max(0, min(23, target_hour))
    minute = max(0, min(59, target_minute))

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


def get_replace_precision_bounds(rule: TimeRule) -> tuple[datetime, datetime]:
    """Return inclusive (min_dt, max_dt) bounds locking all replaced prefix units."""
    return _get_precision_bounds_fields(
        rule.replace_precision,
        rule.target_year,
        rule.target_month,
        rule.target_day,
        rule.target_hour,
        rule.target_minute,
    )


def get_track_precision_bounds(track: TrackRule) -> tuple[datetime, datetime]:
    """Return inclusive (min_dt, max_dt) bounds for a TrackRule in PARTIAL_REPLACE mode."""
    return _get_precision_bounds_fields(
        track.replace_precision,
        track.target_year,
        track.target_month,
        track.target_day,
        track.target_hour,
        track.target_minute,
    )


def get_track_bounds(track: TrackRule) -> tuple[Optional[datetime], Optional[datetime]]:
    """Return (min_dt, max_dt) bounds for modes with hard clamping ranges, else (None, None)."""
    if track.mode == TrackMode.PARTIAL_REPLACE:
        return get_track_precision_bounds(track)
    if track.mode == TrackMode.RANDOM_RANGE:
        s = ensure_local_dt(track.rand_start)
        e = ensure_local_dt(track.rand_end)
        if e < s:
            e = s
        return (s, e)
    return (None, None)


def resolve_baseline_pair(
    fs_times: TimestampSet,
    internal_created: Optional[datetime],
    internal_modified: Optional[datetime],
    smart_baseline: bool = True,
) -> tuple[datetime, datetime]:
    """Choose baseline (created, modified) pair given raw filesystem and optional internal times."""
    fs_c = ensure_local_dt(fs_times.created)
    fs_m = ensure_local_dt(fs_times.modified)

    if not smart_baseline:
        return (fs_c, fs_m)

    if internal_created is not None or internal_modified is not None:
        base_c = ensure_local_dt(internal_created if internal_created is not None else internal_modified)  # type: ignore[arg-type]
        base_m = ensure_local_dt(internal_modified if internal_modified is not None else internal_created)  # type: ignore[arg-type]
        if base_c > base_m:
            base_c = base_m
        return (base_c, base_m)

    # No internal timestamps: detect Windows copy-reset symptom (NTFS CreationTime > LastWriteTime)
    if fs_c <= fs_m:
        return (fs_c, fs_m)
    return (fs_m, fs_m)


def resolve_baseline_times(
    inspection: FileInspection, smart_baseline: bool = True
) -> tuple[datetime, datetime]:
    """Choose the baseline (created, modified) pair according to smart baseline alignment."""
    return resolve_baseline_pair(
        inspection.fs_times,
        inspection.internal_created,
        inspection.internal_modified,
        smart_baseline=smart_baseline,
    )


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


def _count_weekdays_inclusive(start_d: date, end_d: date) -> int:
    """Return the exact number of weekdays (Mon-Fri) in [start_d, end_d] in O(1)."""
    if end_d < start_d:
        return 0
    total_days = (end_d - start_d).days + 1
    full_weeks, rem_days = divmod(total_days, 7)
    start_wd = start_d.weekday()
    rem_weekdays = sum(1 for i in range(rem_days) if (start_wd + i) % 7 < 5)
    return full_weeks * 5 + rem_weekdays


def _nth_valid_date(start_d: date, idx: int, weekdays_only: bool) -> date:
    """Return the idx-th (0-based) valid date on or after start_d in O(1)."""
    if not weekdays_only:
        return start_d + timedelta(days=idx)
    start_wd = start_d.weekday()
    skip = (7 - start_wd) if start_wd >= 5 else 0
    first_wd_date = start_d + timedelta(days=skip)
    first_wd = first_wd_date.weekday()
    weeks, target_wd = divmod(first_wd + idx, 5)
    return first_wd_date + timedelta(days=weeks * 7 + (target_wd - first_wd))


def _sample_random_dt_with_day_max(
    start: datetime,
    end: datetime,
    *,
    weekdays_only: bool = True,
    work_hours_only: bool = True,
    work_start: time = time(9, 0, 0),
    work_end: time = time(18, 0, 0),
    rng: Optional[random.Random] = None,
) -> tuple[datetime, datetime, bool]:
    """Sample a uniformly-weighted datetime in [start, end] in O(1) time.

    Returns (sampled_dt, day_max, matched_filter).
    """
    if rng is None:
        rng = random.Random()
    s = ensure_local_dt(start)
    e = ensure_local_dt(end)
    if e < s:
        e = s

    if work_hours_only and work_end >= work_start:
        win_start, win_end = work_start, work_end
    else:
        win_start, win_end = time(0, 0, 0), time(23, 59, 59)

    def _day_interval(d: date) -> Optional[tuple[datetime, datetime, int]]:
        if weekdays_only and d.weekday() >= 5:
            return None
        d_min = max(ensure_local_dt(datetime.combine(d, win_start)), s)
        d_max = min(ensure_local_dt(datetime.combine(d, win_end)), e)
        if d_max < d_min:
            return None
        span_secs = max(0, int((d_max - d_min).total_seconds())) + 1
        return (d_min, d_max, span_secs)

    first_d = s.date()
    last_d = e.date()

    first_iv = _day_interval(first_d)
    w_first = first_iv[2] if first_iv is not None else 0

    last_iv = _day_interval(last_d) if last_d > first_d else None
    w_last = last_iv[2] if last_iv is not None else 0

    m_start = first_d + timedelta(days=1)
    m_end = last_d - timedelta(days=1)
    mid_start_sec = win_start.hour * 3600 + win_start.minute * 60 + win_start.second
    mid_end_sec = win_end.hour * 3600 + win_end.minute * 60 + win_end.second
    mid_day_span = max(0, mid_end_sec - mid_start_sec) + 1

    if m_end >= m_start:
        mid_valid_days = (
            _count_weekdays_inclusive(m_start, m_end)
            if weekdays_only
            else (m_end - m_start).days + 1
        )
    else:
        mid_valid_days = 0
    w_mid = mid_valid_days * mid_day_span

    total_w = w_first + w_mid + w_last
    if total_w <= 0:
        total_secs = max(0, int((e - s).total_seconds()))
        offset = rng.randint(0, total_secs) if total_secs > 0 else 0
        return (s + timedelta(seconds=offset), e, False)

    pick = rng.randrange(total_w)
    if pick < w_first and first_iv is not None:
        return (first_iv[0] + timedelta(seconds=pick), first_iv[1], True)

    if pick < w_first + w_mid:
        day_idx, sec_off = divmod(pick - w_first, mid_day_span)
        chosen_d = _nth_valid_date(m_start, day_idx, weekdays_only)
        t_sec = mid_start_sec + sec_off
        hr, rem = divmod(t_sec, 3600)
        mi, sc = divmod(rem, 60)
        chosen_dt = ensure_local_dt(
            datetime(chosen_d.year, chosen_d.month, chosen_d.day, hr, mi, sc)
        )
        day_max = ensure_local_dt(datetime.combine(chosen_d, win_end))
        return (chosen_dt, day_max, True)

    assert last_iv is not None
    return (last_iv[0] + timedelta(seconds=pick - w_first - w_mid), last_iv[1], True)


def generate_random_single_dt(
    start: datetime,
    end: datetime,
    *,
    weekdays_only: bool = True,
    work_hours_only: bool = True,
    work_start: time = time(9, 0, 0),
    work_end: time = time(18, 0, 0),
    rng: Optional[random.Random] = None,
) -> datetime:
    """Sample a single datetime within [start, end] honoring optional weekday and work-hour filters."""
    dt, _day_max, _matched = _sample_random_dt_with_day_max(
        start,
        end,
        weekdays_only=weekdays_only,
        work_hours_only=work_hours_only,
        work_start=work_start,
        work_end=work_end,
        rng=rng,
    )
    return dt


def advance_to_work_window(
    dt: datetime,
    *,
    weekdays_only: bool = False,
    work_hours_only: bool = False,
    work_start: time = time(9, 0, 0),
    work_end: time = time(18, 0, 0),
) -> datetime:
    """Advance dt forward (never backward) to the nearest matching weekday/work-hour timestamp."""
    cur = ensure_local_dt(dt)
    if not weekdays_only and not work_hours_only:
        return cur

    for _ in range(15):
        if weekdays_only and cur.weekday() >= 5:
            next_day = cur.date() + timedelta(days=1)
            start_t = work_start if work_hours_only else time(0, 0, 0)
            cur = ensure_local_dt(datetime.combine(next_day, start_t))
            continue

        if work_hours_only:
            w_start = ensure_local_dt(datetime.combine(cur.date(), work_start))
            w_end = ensure_local_dt(datetime.combine(cur.date(), work_end))
            if w_end < w_start:
                w_end = w_start
            if cur < w_start:
                cur = w_start
            elif cur > w_end:
                next_day = cur.date() + timedelta(days=1)
                cur = ensure_local_dt(datetime.combine(next_day, work_start))
                continue

        return cur
    return cur


def _generate_random_pair(
    rule: TimeRule, rng: random.Random
) -> tuple[datetime, datetime]:
    """Generate a random (created, modified) pair within [rand_start, rand_end]."""
    start = ensure_local_dt(rule.rand_start)
    end = ensure_local_dt(rule.rand_end)
    if end < start:
        end = start

    new_c, day_max, matched = _sample_random_dt_with_day_max(
        start,
        end,
        weekdays_only=rule.rand_weekdays_only,
        work_hours_only=rule.rand_work_hours_only,
        work_start=rule.rand_work_start,
        work_end=rule.rand_work_end,
        rng=rng,
    )
    if not matched:
        gap_secs = rng.randint(0, max(0, rule.rand_max_gap_minutes) * 60)
        new_m = min(end, new_c + timedelta(seconds=gap_secs))
        return (new_c, new_m)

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


def _preserve_wrapped_edit_delta(
    orig_c: datetime,
    orig_m: datetime,
    new_c: datetime,
    new_m: datetime,
    prec: ReplacePrecision,
    max_bound: datetime,
    enforce_order: bool,
) -> datetime:
    """Preserve original edit duration when PARTIAL_REPLACE wraps modified before created.

    Applies when orig_m > orig_c but replacing a prefix (e.g. YEAR on Dec 31 -> Jan 2,
    or DATE across midnight) wrapped new_m < new_c. Stays within precision bounds unless
    it is a true cross-year (YEAR precision) or cross-midnight (<24h DATE precision) wrap.
    """
    if not enforce_order or orig_m <= orig_c or new_m >= new_c:
        return new_m
    orig_delta = orig_m - orig_c
    candidate = new_c + orig_delta
    if candidate <= max_bound:
        return candidate
    if prec == ReplacePrecision.YEAR and orig_m.year > orig_c.year:
        return candidate
    if prec == ReplacePrecision.DATE and orig_delta < timedelta(days=1):
        return candidate
    return new_m


def compute_target_timestamps(
    inspection: FileInspection,
    rule: TimeRule,
    rng: Optional[random.Random] = None,
) -> TimestampSet:
    """Compute target (created, modified, accessed) timestamps for an inspected item."""
    if rng is None:
        rng = random.Random()

    if rule.is_dual_track:
        c_rule = rule.created_rule or TrackRule(mode=TrackMode.KEEP_ORIGINAL)
        m_rule = rule.modified_rule or TrackRule(mode=TrackMode.FOLLOW_CREATED)
        res = compute_dual_track_batch(
            [
                (
                    inspection.path,
                    inspection.fs_times,
                    inspection.internal_created,
                    inspection.internal_modified,
                )
            ],
            c_rule,
            m_rule,
            rule.spread,
            smart_baseline=rule.smart_baseline,
            enforce_order=rule.enforce_order,
            accessed_policy=rule.accessed_policy,
            rng=rng,
        )
        return res[0]

    base_c, base_m = resolve_baseline_times(inspection, smart_baseline=rule.smart_baseline)

    if rule.mode == RuleMode.YEAR_REPLACE:
        new_c = safe_replace_partial(base_c, rule)
        new_m = safe_replace_partial(base_m, rule)
        _min_b, max_b = get_replace_precision_bounds(rule)
        new_m = _preserve_wrapped_edit_delta(
            base_c, base_m, new_c, new_m, rule.replace_precision, max_b, rule.enforce_order
        )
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

    if rule.is_dual_track:
        c_rule = rule.created_rule or TrackRule(mode=TrackMode.KEEP_ORIGINAL)
        m_rule = rule.modified_rule
        eff_track = (
            c_rule
            if (m_rule is None or m_rule.mode in (TrackMode.FOLLOW_CREATED, TrackMode.RELATIVE_LAG))
            else m_rule
        )
        if eff_track.mode == TrackMode.PARTIAL_REPLACE:
            shifted = safe_replace_partial_track(dt, eff_track)
        elif eff_track.mode == TrackMode.TIME_SHIFT:
            delta = relativedelta(
                years=eff_track.shift_years,
                days=eff_track.shift_days,
                hours=eff_track.shift_hours,
                minutes=eff_track.shift_minutes,
                seconds=eff_track.shift_seconds,
            )
            shifted = ensure_local_dt(dt + delta)
        elif eff_track.mode == TrackMode.FIXED:
            shifted = target_modified
        elif eff_track.mode == TrackMode.KEEP_ORIGINAL:
            shifted = dt
        else:
            shifted = safe_replace_year(dt, target_modified.year)
        if rule.enforce_order and shifted > target_modified:
            shifted = target_modified
        return shifted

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
        for chunk in _NATURAL_SORT_RE.split(seg.lower()):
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


def _clamp_dt_range(
    dt: datetime,
    min_bound: Optional[datetime],
    max_bound: Optional[datetime],
) -> datetime:
    if min_bound is not None and dt < min_bound:
        dt = min_bound
    if max_bound is not None and dt > max_bound:
        dt = max_bound
    return dt


def _compute_single_track(
    track: TrackRule,
    paths: list[Path],
    orig_dts: list[datetime],
    smart_dts: list[datetime],
    rng: random.Random,
    min_floors: Optional[list[datetime]] = None,
) -> list[datetime]:
    """Compute target datetimes for a single independent track across all items."""
    n = len(paths)
    if n == 0:
        return []

    mode = track.mode
    min_b, max_b = get_track_bounds(track)

    if mode == TrackMode.KEEP_ORIGINAL:
        return [ensure_local_dt(dt) for dt in orig_dts]

    if mode == TrackMode.PARTIAL_REPLACE:
        out: list[datetime] = []
        jit = max(0, track.jitter_seconds) if track.jitter_enabled else 0
        for dt in smart_dts:
            val = safe_replace_partial_track(dt, track)
            if jit > 0:
                val = _clamp_dt_range(
                    val + timedelta(seconds=rng.randint(-jit, jit)), min_b, max_b
                )
            out.append(val)
        return out

    if mode == TrackMode.TIME_SHIFT:
        delta = relativedelta(
            years=track.shift_years,
            days=track.shift_days,
            hours=track.shift_hours,
            minutes=track.shift_minutes,
            seconds=track.shift_seconds,
        )
        jit = max(0, track.jitter_seconds) if track.jitter_enabled else 0
        out = []
        for dt in smart_dts:
            val = ensure_local_dt(dt + delta)
            if jit > 0:
                val = val + timedelta(seconds=rng.randint(-jit, jit))
            out.append(val)
        return out

    if mode == TrackMode.FIXED:
        base_dt = ensure_local_dt(track.fixed_dt)
        jit = max(0, track.jitter_seconds) if track.jitter_enabled else 0
        out = []
        for _ in range(n):
            val = base_dt
            if jit > 0:
                val = val + timedelta(seconds=rng.randint(-jit, jit))
            out.append(val)
        return out

    if mode == TrackMode.RANDOM_RANGE:
        start = ensure_local_dt(track.rand_start)
        end = ensure_local_dt(track.rand_end)
        if end < start:
            end = start

        if min_floors is None:
            samples = [
                generate_random_single_dt(
                    start,
                    end,
                    weekdays_only=track.rand_weekdays_only,
                    work_hours_only=track.rand_work_hours_only,
                    work_start=track.rand_work_start,
                    work_end=track.rand_work_end,
                    rng=rng,
                )
                for _ in range(n)
            ]
            if track.rand_sort_ascending:
                samples.sort()
                order = sorted(range(n), key=lambda i: natural_sort_key(paths[i]))
                out = [samples[0]] * n
                for pos, idx in enumerate(order):
                    out[idx] = samples[pos]
                return out
            return samples

        if not track.rand_sort_ascending:
            out = []
            for i in range(n):
                fl = ensure_local_dt(min_floors[i])
                if end >= fl:
                    eff_start = max(start, fl)
                    out.append(
                        generate_random_single_dt(
                            eff_start,
                            end,
                            weekdays_only=track.rand_weekdays_only,
                            work_hours_only=track.rand_work_hours_only,
                            work_start=track.rand_work_start,
                            work_end=track.rand_work_end,
                            rng=rng,
                        )
                    )
                else:
                    out.append(fl)
            return out

        # Smart ascending sampling respecting both natural name order and min_floors
        order = sorted(range(n), key=lambda i: natural_sort_key(paths[i]))
        samples = sorted(
            generate_random_single_dt(
                start,
                end,
                weekdays_only=track.rand_weekdays_only,
                work_hours_only=track.rand_work_hours_only,
                work_start=track.rand_work_start,
                work_end=track.rand_work_end,
                rng=rng,
            )
            for _ in range(n)
        )
        out = [samples[0]] * n
        prev_dt: Optional[datetime] = None
        for pos, idx in enumerate(order):
            fl = ensure_local_dt(min_floors[idx])
            floor_dt = max(fl, prev_dt) if prev_dt is not None else fl
            cand = samples[pos]
            if cand < floor_dt:
                eff_start = max(start, floor_dt)
                if eff_start <= end:
                    next_upper = end
                    if pos + 1 < n and samples[pos + 1] >= eff_start:
                        next_upper = min(end, samples[pos + 1])
                    cand = generate_random_single_dt(
                        eff_start,
                        next_upper,
                        weekdays_only=track.rand_weekdays_only,
                        work_hours_only=track.rand_work_hours_only,
                        work_start=track.rand_work_start,
                        work_end=track.rand_work_end,
                        rng=rng,
                    )
                else:
                    cand = floor_dt
            out[idx] = cand
            prev_dt = cand
        return out

    if mode == TrackMode.SEQUENTIAL_STEP:
        if track.step_sort_by == "name":
            order = sorted(range(n), key=lambda i: natural_sort_key(paths[i]))
        else:
            order = sorted(range(n), key=lambda i: smart_dts[i])

        cur = (
            ensure_local_dt(track.step_custom_start)
            if track.step_use_custom_start
            else ensure_local_dt(smart_dts[order[0]])
        )
        lo = max(0, min(track.step_min_seconds, track.step_max_seconds))
        hi = max(lo, track.step_max_seconds)
        out = [cur] * n
        for pos, idx in enumerate(order):
            if pos > 0:
                step = rng.randint(lo, hi) if hi > lo else lo
                cur = cur + timedelta(seconds=step)
            out[idx] = cur
        return out

    raise ValueError(f"Unsupported single-track mode: {mode}")


def _track_has_dispersion(track: TrackRule) -> bool:
    if track.mode in (TrackMode.RANDOM_RANGE, TrackMode.SEQUENTIAL_STEP):
        return True
    if track.mode in (TrackMode.PARTIAL_REPLACE, TrackMode.TIME_SHIFT, TrackMode.FIXED):
        return track.jitter_enabled and track.jitter_seconds > 0
    return False


def _track_sort_order(
    track: TrackRule,
    paths: list[Path],
    ref_dts: list[datetime],
) -> list[int]:
    n = len(paths)
    if track.mode == TrackMode.SEQUENTIAL_STEP:
        if track.step_sort_by == "name":
            return sorted(range(n), key=lambda i: natural_sort_key(paths[i]))
        return sorted(range(n), key=lambda i: ref_dts[i])
    if track.mode == TrackMode.RANDOM_RANGE and track.rand_sort_ascending:
        return sorted(range(n), key=lambda i: natural_sort_key(paths[i]))
    return list(range(n))


def compute_dual_track_batch(
    items: list[tuple[Path, TimestampSet, Optional[datetime], Optional[datetime]]],
    created_rule: TrackRule,
    modified_rule: TrackRule,
    spread: SpreadConfig,
    *,
    smart_baseline: bool = True,
    enforce_order: bool = True,
    accessed_policy: AccessedPolicy = AccessedPolicy.FOLLOW_MODIFIED,
    rng: Optional[random.Random] = None,
) -> list[TimestampSet]:
    """Compute dual-track (created, modified, accessed) timestamps across a batch."""
    n = len(items)
    if n == 0:
        return []
    if rng is None:
        rng = random.Random()

    paths = [it[0] for it in items]
    orig_c = [ensure_local_dt(it[1].created) for it in items]
    orig_m = [ensure_local_dt(it[1].modified) for it in items]
    orig_a = [ensure_local_dt(it[1].accessed) for it in items]

    smart_c: list[datetime] = []
    smart_m: list[datetime] = []
    orig_gaps: list[float] = []
    for _p, fs_ts, ic, im in items:
        bc, bm = resolve_baseline_pair(fs_ts, ic, im, smart_baseline=smart_baseline)
        smart_c.append(bc)
        smart_m.append(bm)
        orig_gaps.append(max(0.0, (bm - bc).total_seconds()))

    c_list = _compute_single_track(created_rule, paths, orig_c, smart_c, rng, min_floors=None)
    c_min_b, c_max_b = get_track_bounds(created_rule)

    # Compute Modified track
    m_mode = modified_rule.mode
    if m_mode == TrackMode.FOLLOW_CREATED:
        c_mode = created_rule.mode
        m_list: list[datetime] = []
        if c_mode == TrackMode.KEEP_ORIGINAL:
            m_list = list(orig_m)
        elif c_mode == TrackMode.PARTIAL_REPLACE:
            c_jit = created_rule.jitter_enabled and created_rule.jitter_seconds > 0
            for i in range(n):
                raw_c = safe_replace_partial_track(smart_c[i], created_rule)
                raw_m = safe_replace_partial_track(smart_m[i], created_rule)
                if c_max_b is not None:
                    raw_m = _preserve_wrapped_edit_delta(
                        smart_c[i],
                        smart_m[i],
                        raw_c,
                        raw_m,
                        created_rule.replace_precision,
                        c_max_b,
                        enforce_order,
                    )
                if c_jit:
                    gap = max(0.0, (raw_m - raw_c).total_seconds())
                    m_list.append(
                        apply_single_file_edit_gap(c_list[i], gap, spread, rng, max_dt=c_max_b)
                    )
                elif spread.auto_edit_gap and raw_m <= c_list[i] and raw_m == raw_c:
                    m_list.append(
                        apply_single_file_edit_gap(c_list[i], 0.0, spread, rng, max_dt=c_max_b)
                    )
                else:
                    m_list.append(raw_m)
        elif c_mode == TrackMode.TIME_SHIFT:
            delta = relativedelta(
                years=created_rule.shift_years,
                days=created_rule.shift_days,
                hours=created_rule.shift_hours,
                minutes=created_rule.shift_minutes,
                seconds=created_rule.shift_seconds,
            )
            c_jit = created_rule.jitter_enabled and created_rule.jitter_seconds > 0
            for i in range(n):
                if c_jit:
                    m_list.append(
                        apply_single_file_edit_gap(c_list[i], orig_gaps[i], spread, rng)
                    )
                else:
                    raw_m = ensure_local_dt(smart_m[i] + delta)
                    if spread.auto_edit_gap and raw_m == c_list[i]:
                        m_list.append(
                            apply_single_file_edit_gap(c_list[i], 0.0, spread, rng)
                        )
                    else:
                        m_list.append(raw_m)
        elif c_mode == TrackMode.FIXED:
            for i in range(n):
                m_list.append(apply_single_file_edit_gap(c_list[i], 0.0, spread, rng))
        elif c_mode == TrackMode.RANDOM_RANGE:
            for i in range(n):
                m_val = apply_single_file_edit_gap(
                    c_list[i], orig_gaps[i], spread, rng, max_dt=c_max_b
                )
                if created_rule.rand_work_hours_only and m_val.date() == c_list[i].date():
                    m_val = min(
                        m_val,
                        _clamp_to_work_window(
                            m_val, created_rule.rand_work_start, created_rule.rand_work_end
                        ),
                    )
                    if m_val < c_list[i]:
                        m_val = c_list[i]
                m_list.append(m_val)
        elif c_mode == TrackMode.SEQUENTIAL_STEP:
            for i in range(n):
                m_list.append(
                    apply_single_file_edit_gap(c_list[i], orig_gaps[i], spread, rng)
                )
        else:
            m_list = list(c_list)
        m_min_b, m_max_b = c_min_b, c_max_b
    elif m_mode == TrackMode.RELATIVE_LAG:
        lo = max(0, min(modified_rule.lag_min_seconds, modified_rule.lag_max_seconds))
        hi = max(lo, modified_rule.lag_max_seconds)
        m_list = []
        for i in range(n):
            lag = rng.randint(lo, hi) if hi > lo else lo
            cand = c_list[i] + timedelta(seconds=lag)
            if modified_rule.lag_weekdays_only or modified_rule.lag_work_hours_only:
                cand = advance_to_work_window(
                    cand,
                    weekdays_only=modified_rule.lag_weekdays_only,
                    work_hours_only=modified_rule.lag_work_hours_only,
                    work_start=modified_rule.lag_work_start,
                    work_end=modified_rule.lag_work_end,
                )
            m_list.append(cand)
        m_min_b, m_max_b = None, None
    else:
        m_list = _compute_single_track(
            modified_rule,
            paths,
            orig_m,
            smart_m,
            rng,
            min_floors=(c_list if enforce_order else None),
        )
        m_min_b, m_max_b = get_track_bounds(modified_rule)

    # Anti-collision second deduplication (only on tracks that actually vary/disperse)
    c_deduped = spread.avoid_duplicate_seconds and _track_has_dispersion(created_rule)
    if c_deduped:
        c_order = _track_sort_order(created_rule, paths, smart_c)
        used_c: set[int] = set()
        for idx in c_order:
            c_list[idx] = deduplicate_second(
                c_list[idx], used_c, direction=1, min_dt=c_min_b, max_dt=c_max_b
            )

    if spread.avoid_duplicate_seconds:
        should_dedup_m = False
        if m_mode == TrackMode.FOLLOW_CREATED:
            should_dedup_m = c_deduped or (
                spread.auto_edit_gap and created_rule.mode != TrackMode.KEEP_ORIGINAL
            )
            m_order = _track_sort_order(created_rule, paths, smart_c)
        elif m_mode == TrackMode.RELATIVE_LAG:
            should_dedup_m = c_deduped or (modified_rule.lag_max_seconds > modified_rule.lag_min_seconds)
            m_order = _track_sort_order(created_rule, paths, smart_c)
        else:
            should_dedup_m = _track_has_dispersion(modified_rule)
            m_order = _track_sort_order(modified_rule, paths, smart_m)

        if should_dedup_m:
            used_m: set[int] = set()
            for idx in m_order:
                cand_m = m_list[idx]
                eff_min = m_min_b
                if enforce_order:
                    c_floor = c_list[idx]
                    eff_min = max(c_floor, m_min_b) if m_min_b is not None else c_floor
                    if cand_m < c_floor:
                        cand_m = c_floor
                m_list[idx] = deduplicate_second(
                    cand_m, used_m, direction=1, min_dt=eff_min, max_dt=m_max_b
                )

    out: list[TimestampSet] = []
    for i in range(n):
        c_val = ensure_local_dt(c_list[i])
        m_val = ensure_local_dt(m_list[i])
        if enforce_order and m_val < c_val:
            m_val = c_val
        if accessed_policy == AccessedPolicy.KEEP_ORIGINAL:
            a_val = orig_a[i]
            if enforce_order and a_val < m_val:
                a_val = m_val
        else:
            a_val = m_val
        out.append(TimestampSet(created=c_val, modified=m_val, accessed=a_val))
    return out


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

    if rule.is_dual_track:
        c_rule = rule.created_rule or TrackRule(mode=TrackMode.KEEP_ORIGINAL)
        m_rule = rule.modified_rule or TrackRule(mode=TrackMode.FOLLOW_CREATED)
        items = [
            (insp.path, insp.fs_times, insp.internal_created, insp.internal_modified)
            for insp in inspections
        ]
        return compute_dual_track_batch(
            items,
            c_rule,
            m_rule,
            rule.spread,
            smart_baseline=rule.smart_baseline,
            enforce_order=rule.enforce_order,
            accessed_policy=rule.accessed_policy,
            rng=rng,
        )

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
    c_min_bound: Optional[datetime] = None,
    c_max_bound: Optional[datetime] = None,
    m_min_bound: Optional[datetime] = None,
    m_max_bound: Optional[datetime] = None,
    enforce_order: bool = True,
) -> dict[Path, TimestampSet]:
    """Derive bottom-up directory timestamps respecting child extrema and natural lead/lag."""
    if rng is None:
        rng = random.Random()

    eff_c_min = c_min_bound if c_min_bound is not None else min_bound
    eff_c_max = c_max_bound if c_max_bound is not None else max_bound
    eff_m_min = m_min_bound if m_min_bound is not None else min_bound
    eff_m_max = m_max_bound if m_max_bound is not None else max_bound

    def _tighten_track_bounds(
        base_floor: datetime,
        base_ceil: datetime,
        ref_dt: datetime,
        track_min: Optional[datetime],
        track_max: Optional[datetime],
    ) -> tuple[datetime, datetime]:
        floor_dt = base_floor
        if track_min is not None:
            mb = ensure_local_dt(track_min)
            if mb <= ref_dt:
                floor_dt = max(floor_dt, mb)
        ceil_dt = base_ceil
        if track_max is not None:
            xb = ensure_local_dt(track_max)
            if xb >= ref_dt.replace(microsecond=0):
                ceil_dt = min(ceil_dt, xb)
        if ceil_dt < floor_dt:
            ceil_dt = floor_dt
        return floor_dt, ceil_dt

    def _finalize_ts(c_val: datetime, m_val: datetime, a_val: datetime) -> TimestampSet:
        ts = TimestampSet(created=c_val, modified=m_val, accessed=a_val)
        return ts.clamped() if enforce_order else ts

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
                c_year_floor = dir_c.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
                c_year_ceil = dir_c.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
                m_year_floor = dir_m.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
                m_year_ceil = dir_m.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
                c_floor, c_ceil = _tighten_track_bounds(
                    c_year_floor, c_year_ceil, dir_c, eff_c_min, eff_c_max
                )
                m_floor, m_ceil = _tighten_track_bounds(
                    m_year_floor, m_year_ceil, dir_m, eff_m_min, eff_m_max
                )
                dir_c = deduplicate_second(
                    dir_c, used_c, direction=-1, min_dt=c_floor, max_dt=c_ceil
                )
                eff_m_floor = max(dir_c, m_floor) if enforce_order else m_floor
                dir_m = deduplicate_second(
                    max(dir_c, dir_m) if enforce_order else dir_m,
                    used_m,
                    direction=1,
                    min_dt=eff_m_floor,
                    max_dt=m_ceil,
                )
                dir_a = max(dir_m, dir_a) if enforce_order else dir_a
            ts = _finalize_ts(dir_c, dir_m, dir_a)
            item_times[dpath] = ts
            derived[dpath] = ts
            continue

        earliest_c = min(t.created for t in child_ts)
        latest_m = max(t.modified for t in child_ts)
        latest_a = max(t.accessed for t in child_ts)

        if spread.realistic_folder_times:
            c_year_floor = earliest_c.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
            c_year_ceil = earliest_c.replace(
                month=12, day=31, hour=23, minute=59, second=59, microsecond=0
            )
            m_year_floor = latest_m.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
            m_year_ceil = latest_m.replace(
                month=12, day=31, hour=23, minute=59, second=59, microsecond=0
            )
            c_floor, c_ceil = _tighten_track_bounds(
                c_year_floor, c_year_ceil, earliest_c, eff_c_min, eff_c_max
            )
            m_floor, m_ceil = _tighten_track_bounds(
                m_year_floor, m_year_ceil, latest_m, eff_m_min, eff_m_max
            )
            lead = rng.randint(lead_lo, lead_hi)
            lag = rng.randint(lag_lo, lag_hi)
            dir_c = max(c_floor, earliest_c - timedelta(seconds=lead))
            dir_m = min(m_ceil, latest_m + timedelta(seconds=lag))
            if spread.avoid_duplicate_seconds:
                dir_c = deduplicate_second(
                    dir_c,
                    used_c,
                    direction=-1,
                    min_dt=c_floor,
                    max_dt=min(c_ceil, earliest_c),
                )
                eff_m_floor = max(dir_c, latest_m, m_floor) if enforce_order else max(latest_m, m_floor)
                dir_m = deduplicate_second(
                    max(dir_c, dir_m) if enforce_order else dir_m,
                    used_m,
                    direction=1,
                    min_dt=eff_m_floor,
                    max_dt=m_ceil,
                )
            dir_a = max(dir_m, latest_a) if enforce_order else latest_a
            ts = _finalize_ts(dir_c, dir_m, dir_a)
        else:
            ts = _finalize_ts(
                earliest_c,
                latest_m,
                max(latest_m, latest_a) if enforce_order else latest_a,
            )

        item_times[dpath] = ts
        derived[dpath] = ts

    return derived

