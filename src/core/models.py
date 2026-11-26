"""Core data models and configuration structures for TimeForge."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from enum import Enum
from pathlib import Path
from typing import Literal, Optional


def get_local_tz():
    """Return the current local system timezone."""
    return datetime.now().astimezone().tzinfo


def ensure_local_dt(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware in the local system timezone (DST-aware)."""
    if dt.tzinfo is None:
        try:
            return dt.astimezone()
        except (OSError, ValueError, OverflowError):
            return dt.replace(tzinfo=get_local_tz())
    try:
        return dt.astimezone()
    except (OSError, ValueError, OverflowError):
        try:
            return dt.astimezone(get_local_tz())
        except OverflowError:
            return dt.replace(tzinfo=get_local_tz())


@dataclass
class TimestampSet:
    """Represents filesystem or target created/modified/accessed timestamps."""

    created: datetime
    modified: datetime
    accessed: datetime

    def __post_init__(self) -> None:
        self.created = ensure_local_dt(self.created)
        self.modified = ensure_local_dt(self.modified)
        self.accessed = ensure_local_dt(self.accessed)

    def clamped(self) -> TimestampSet:
        """Return a copy enforcing created <= modified <= accessed."""
        c = self.created
        m = self.modified if self.modified >= c else c
        a = self.accessed if self.accessed >= m else m
        return TimestampSet(created=c, modified=m, accessed=a)

    @property
    def created_utc(self) -> datetime:
        return self.created.astimezone(timezone.utc)

    @property
    def modified_utc(self) -> datetime:
        return self.modified.astimezone(timezone.utc)

    @property
    def accessed_utc(self) -> datetime:
        return self.accessed.astimezone(timezone.utc)

    def format_pair(self) -> str:
        return (
            f"创: {self.created.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"改: {self.modified.strftime('%Y-%m-%d %H:%M:%S')}"
        )

    def format_compact(self) -> str:
        return (
            f"创 {self.created.strftime('%Y-%m-%d %H:%M:%S')} | "
            f"改 {self.modified.strftime('%Y-%m-%d %H:%M:%S')}"
        )


@dataclass
class TraceFinding:
    """A single discovered timestamp or residual trace inside a file."""

    layer: str
    field: str
    raw_value: str
    parsed_dt: Optional[datetime] = None
    severity: str = "info"  # "info" | "warning" | "ok"
    editable: bool = True


@dataclass
class FileInspection:
    """Full inspection report for a single file or directory."""

    path: Path
    is_dir: bool
    size: int
    ext: str
    detected_format: str
    fs_times: TimestampSet
    internal_created: Optional[datetime] = None
    internal_modified: Optional[datetime] = None
    findings: list[TraceFinding] = field(default_factory=list)
    revision_dates_count: int = 0
    error: Optional[str] = None

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "warning")

    @property
    def has_warnings(self) -> bool:
        return self.warning_count > 0


class RuleMode(Enum):
    """Supported timestamp generation/transformation modes."""

    YEAR_REPLACE = "year_replace"
    TIME_SHIFT = "time_shift"
    FIXED = "fixed"
    RANDOM_RANGE = "random_range"


class TrackMode(Enum):
    """Per-track timestamp generation/transformation modes for dual-track rules."""

    KEEP_ORIGINAL = "keep_original"
    PARTIAL_REPLACE = "partial_replace"
    TIME_SHIFT = "time_shift"
    FIXED = "fixed"
    RANDOM_RANGE = "random_range"
    SEQUENTIAL_STEP = "sequential_step"
    FOLLOW_CREATED = "follow_created"
    RELATIVE_LAG = "relative_lag"


class AccessedPolicy(Enum):
    """Policy for setting the filesystem Accessed timestamp."""

    FOLLOW_MODIFIED = "follow_modified"
    KEEP_ORIGINAL = "keep_original"


class ReplacePrecision(Enum):
    """Cumulative prefix granularity for partial timestamp replacement."""

    YEAR = "year"
    YEAR_MONTH = "year_month"
    DATE = "date"
    DATE_HOUR = "date_hour"
    DATE_HOUR_MINUTE = "date_hour_minute"


class SpreadMode(Enum):
    """Anti-collision dispersion strategy across multiple files."""

    NONE = "none"
    JITTER = "jitter"
    SEQUENTIAL_STEP = "sequential_step"


class CopyTimeMode(Enum):
    """Timestamp transformation strategy during timestamp-preserving copy."""

    EXACT = "exact"
    OFFSET_JITTER = "offset_jitter"
    SEQUENTIAL_STEP = "sequential_step"
    RANDOM_RANGE = "random_range"


@dataclass
class SpreadConfig:
    """Controls per-file dispersion, edit duration, and realistic folder lead/lag."""

    spread_mode: SpreadMode = SpreadMode.NONE
    jitter_seconds: int = 300
    step_min_seconds: int = 60
    step_max_seconds: int = 600
    sort_by: Literal["name", "orig_time"] = "name"
    avoid_duplicate_seconds: bool = True
    auto_edit_gap: bool = False
    edit_gap_min_seconds: int = 60
    edit_gap_max_seconds: int = 1800
    realistic_folder_times: bool = True
    folder_lead_min_seconds: int = 5
    folder_lead_max_seconds: int = 60
    folder_lag_min_seconds: int = 0
    folder_lag_max_seconds: int = 30

    def validate(self) -> list[str]:
        """Return a list of Chinese validation errors for invalid spread parameters."""
        errors: list[str] = []
        if self.jitter_seconds < 0:
            errors.append("随机抖动幅度不能为负数")
        if self.step_min_seconds < 0 or self.step_max_seconds < 0:
            errors.append("顺序步长间隔不能为负数")
        elif self.step_max_seconds < self.step_min_seconds:
            errors.append("顺序步长最大间隔不能小于最小间隔")
        if self.edit_gap_min_seconds < 0 or self.edit_gap_max_seconds < 0:
            errors.append("编辑耗时范围不能为负数")
        elif self.edit_gap_max_seconds < self.edit_gap_min_seconds:
            errors.append("编辑耗时上限不能小于下限")
        if (
            self.folder_lead_min_seconds < 0
            or self.folder_lead_max_seconds < 0
            or self.folder_lead_max_seconds < self.folder_lead_min_seconds
        ):
            errors.append("文件夹创建时间提前范围无效")
        if (
            self.folder_lag_min_seconds < 0
            or self.folder_lag_max_seconds < 0
            or self.folder_lag_max_seconds < self.folder_lag_min_seconds
        ):
            errors.append("文件夹修改时间滞后范围无效")
        return errors


def _default_fixed_dt() -> datetime:
    return ensure_local_dt(datetime(2024, 5, 20, 10, 30, 0))


def _default_rand_start() -> datetime:
    return ensure_local_dt(datetime(2024, 1, 1, 9, 0, 0))


def _default_rand_end() -> datetime:
    return ensure_local_dt(datetime(2024, 12, 31, 18, 0, 0))


def _format_duration_compact(seconds: int) -> str:
    if seconds <= 0:
        return "0秒"
    if seconds % 86400 == 0:
        return f"{seconds // 86400}天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}小时"
    if seconds % 60 == 0:
        return f"{seconds // 60}分"
    return f"{seconds}秒"


def _format_duration_range(min_sec: int, max_sec: int) -> str:
    lo = max(0, min(min_sec, max_sec))
    hi = max(lo, max_sec)
    if lo == hi:
        return _format_duration_compact(lo)
    for unit_sec, unit_lbl in ((86400, "天"), (3600, "小时"), (60, "分")):
        if lo % unit_sec == 0 and hi % unit_sec == 0:
            return f"{lo // unit_sec}~{hi // unit_sec}{unit_lbl}"
    return f"{_format_duration_compact(lo)}~{_format_duration_compact(hi)}"


@dataclass
class TrackRule:
    """Single-track timestamp configuration supporting independent Created/Modified rules."""

    mode: TrackMode = TrackMode.PARTIAL_REPLACE
    # Partial replace
    replace_precision: ReplacePrecision = ReplacePrecision.YEAR
    target_year: int = 2024
    target_month: int = 1
    target_day: int = 1
    target_hour: int = 9
    target_minute: int = 0
    # Time shift
    shift_years: int = 1
    shift_days: int = 0
    shift_hours: int = 0
    shift_minutes: int = 0
    shift_seconds: int = 0
    # Fixed timestamp
    fixed_dt: datetime = field(default_factory=_default_fixed_dt)
    # Random range
    rand_start: datetime = field(default_factory=_default_rand_start)
    rand_end: datetime = field(default_factory=_default_rand_end)
    rand_work_hours_only: bool = True
    rand_work_start: time = field(default_factory=lambda: time(9, 0, 0))
    rand_work_end: time = field(default_factory=lambda: time(18, 0, 0))
    rand_weekdays_only: bool = True
    rand_sort_ascending: bool = False
    # Sequential step across files
    step_sort_by: Literal["name", "orig_time"] = "name"
    step_use_custom_start: bool = False
    step_custom_start: datetime = field(default_factory=_default_fixed_dt)
    step_min_seconds: int = 60
    step_max_seconds: int = 900
    # Relative lag after created timestamp (modified track only)
    lag_min_seconds: int = 300
    lag_max_seconds: int = 3600
    lag_work_hours_only: bool = False
    lag_work_start: time = field(default_factory=lambda: time(9, 0, 0))
    lag_work_end: time = field(default_factory=lambda: time(18, 0, 0))
    lag_weekdays_only: bool = False
    # Optional per-track jitter (for PARTIAL_REPLACE / TIME_SHIFT / FIXED)
    jitter_enabled: bool = False
    jitter_seconds: int = 300

    def __post_init__(self) -> None:
        self.fixed_dt = ensure_local_dt(self.fixed_dt)
        self.rand_start = ensure_local_dt(self.rand_start)
        self.rand_end = ensure_local_dt(self.rand_end)
        self.step_custom_start = ensure_local_dt(self.step_custom_start)

    def has_randomness(self) -> bool:
        if self.mode == TrackMode.RANDOM_RANGE:
            return True
        if self.mode == TrackMode.SEQUENTIAL_STEP:
            return self.step_max_seconds > self.step_min_seconds
        if self.mode == TrackMode.RELATIVE_LAG:
            return self.lag_max_seconds > self.lag_min_seconds
        if self.mode in (TrackMode.PARTIAL_REPLACE, TrackMode.TIME_SHIFT, TrackMode.FIXED):
            return self.jitter_enabled and self.jitter_seconds > 0
        return False

    def format_summary(self) -> str:
        jitter_suffix = ""
        if (
            self.mode in (TrackMode.PARTIAL_REPLACE, TrackMode.TIME_SHIFT, TrackMode.FIXED)
            and self.jitter_enabled
            and self.jitter_seconds > 0
        ):
            jitter_suffix = f" ±{_format_duration_compact(self.jitter_seconds)}"

        if self.mode == TrackMode.KEEP_ORIGINAL:
            return "保持原样"
        if self.mode == TrackMode.FOLLOW_CREATED:
            return "跟随创建"
        if self.mode == TrackMode.RELATIVE_LAG:
            return f"相对顺延 +{_format_duration_range(self.lag_min_seconds, self.lag_max_seconds)}"
        if self.mode == TrackMode.PARTIAL_REPLACE:
            p = self.replace_precision
            if p == ReplacePrecision.YEAR:
                txt = f"局部替换 {self.target_year}年"
            elif p == ReplacePrecision.YEAR_MONTH:
                txt = f"局部替换 {self.target_year}-{self.target_month:02d}"
            elif p == ReplacePrecision.DATE:
                txt = f"局部替换 {self.target_year}-{self.target_month:02d}-{self.target_day:02d}"
            elif p == ReplacePrecision.DATE_HOUR:
                txt = f"局部替换 {self.target_month:02d}-{self.target_day:02d} {self.target_hour:02d}时"
            else:
                txt = (
                    f"局部替换 {self.target_month:02d}-{self.target_day:02d} "
                    f"{self.target_hour:02d}:{self.target_minute:02d}"
                )
            return txt + jitter_suffix
        if self.mode == TrackMode.TIME_SHIFT:
            parts: list[str] = []
            for val, unit in (
                (self.shift_years, "年"),
                (self.shift_days, "天"),
                (self.shift_hours, "时"),
                (self.shift_minutes, "分"),
                (self.shift_seconds, "秒"),
            ):
                if val != 0:
                    parts.append(f"{val:+d}{unit}")
            delta_s = " ".join(parts) if parts else "0"
            return f"时间平移 {delta_s}{jitter_suffix}"
        if self.mode == TrackMode.FIXED:
            return f"固定 {self.fixed_dt.strftime('%Y-%m-%d %H:%M')}{jitter_suffix}"
        if self.mode == TrackMode.RANDOM_RANGE:
            return f"区间随机 {self.rand_start.strftime('%m-%d')}~{self.rand_end.strftime('%m-%d')}"
        if self.mode == TrackMode.SEQUENTIAL_STEP:
            return f"顺序顺延 {_format_duration_range(self.step_min_seconds, self.step_max_seconds)}"
        return self.mode.value

    def validate(self) -> list[str]:
        """Return a list of Chinese validation error messages for this TrackRule."""
        errors: list[str] = []
        if self.mode == TrackMode.PARTIAL_REPLACE:
            if not (1601 <= self.target_year <= 9999):
                errors.append(f"目标年份 {self.target_year} 超出 Windows 支持范围 (1601-9999)")
            if not (1 <= self.target_month <= 12):
                errors.append(f"目标月份无效: {self.target_month}")
            if not (1 <= self.target_day <= 31):
                errors.append(f"目标日期无效: {self.target_day}")
            if not (0 <= self.target_hour <= 23):
                errors.append(f"目标小时无效: {self.target_hour}")
            if not (0 <= self.target_minute <= 59):
                errors.append(f"目标分钟无效: {self.target_minute}")
        elif self.mode == TrackMode.FIXED:
            if not (1601 <= self.fixed_dt.year <= 9999):
                errors.append(f"固定时间年份 {self.fixed_dt.year} 超出范围 (1601-9999)")
        elif self.mode == TrackMode.RANDOM_RANGE:
            if not (1601 <= self.rand_start.year <= 9999) or not (1601 <= self.rand_end.year <= 9999):
                errors.append("随机区间年份必须在 1601-9999 之间")
            if self.rand_end < self.rand_start:
                errors.append("随机区间的结束时间不能早于开始时间")
            if self.rand_work_hours_only and self.rand_work_end < self.rand_work_start:
                errors.append("随机工作时段的结束时间不能早于开始时间")
        elif self.mode == TrackMode.SEQUENTIAL_STEP:
            if self.step_min_seconds < 0 or self.step_max_seconds < 0:
                errors.append("顺序递增步长不能为负数")
            elif self.step_max_seconds < self.step_min_seconds:
                errors.append("顺序递增最大步长不能小于最小步长")
            if self.step_use_custom_start and not (1601 <= self.step_custom_start.year <= 9999):
                errors.append("顺序递增自定义起点年份必须在 1601-9999 之间")
        elif self.mode == TrackMode.RELATIVE_LAG:
            if self.lag_min_seconds < 0 or self.lag_max_seconds < 0:
                errors.append("相对顺延间隔不能为负数")
            elif self.lag_max_seconds < self.lag_min_seconds:
                errors.append("相对顺延最大间隔不能小于最小间隔")
            if self.lag_work_hours_only and self.lag_work_end < self.lag_work_start:
                errors.append("相对顺延工作时段的结束时间不能早于开始时间")

        if self.jitter_enabled and self.jitter_seconds < 0:
            errors.append("随机抖动幅度不能为负数")
        return errors

    def to_dict(self) -> dict:
        """Serialize TrackRule to a JSON-compatible dictionary."""
        return {
            "mode": self.mode.value,
            "replace_precision": self.replace_precision.value,
            "target_year": int(self.target_year),
            "target_month": int(self.target_month),
            "target_day": int(self.target_day),
            "target_hour": int(self.target_hour),
            "target_minute": int(self.target_minute),
            "shift_years": int(self.shift_years),
            "shift_days": int(self.shift_days),
            "shift_hours": int(self.shift_hours),
            "shift_minutes": int(self.shift_minutes),
            "shift_seconds": int(self.shift_seconds),
            "fixed_dt": self.fixed_dt.isoformat(),
            "rand_start": self.rand_start.isoformat(),
            "rand_end": self.rand_end.isoformat(),
            "rand_work_hours_only": bool(self.rand_work_hours_only),
            "rand_work_start": self.rand_work_start.isoformat(),
            "rand_work_end": self.rand_work_end.isoformat(),
            "rand_weekdays_only": bool(self.rand_weekdays_only),
            "rand_sort_ascending": bool(self.rand_sort_ascending),
            "step_sort_by": self.step_sort_by,
            "step_use_custom_start": bool(self.step_use_custom_start),
            "step_custom_start": self.step_custom_start.isoformat(),
            "step_min_seconds": int(self.step_min_seconds),
            "step_max_seconds": int(self.step_max_seconds),
            "lag_min_seconds": int(self.lag_min_seconds),
            "lag_max_seconds": int(self.lag_max_seconds),
            "lag_work_hours_only": bool(self.lag_work_hours_only),
            "lag_work_start": self.lag_work_start.isoformat(),
            "lag_work_end": self.lag_work_end.isoformat(),
            "lag_weekdays_only": bool(self.lag_weekdays_only),
            "jitter_enabled": bool(self.jitter_enabled),
            "jitter_seconds": int(self.jitter_seconds),
        }

    @classmethod
    def from_dict(cls, data: dict) -> TrackRule:
        """Deserialize TrackRule from a dictionary, applying safe defaults for missing fields."""
        if not isinstance(data, dict):
            raise ValueError("TrackRule data must be a dictionary.")

        def _parse_dt(val: object, default_fn) -> datetime:
            if isinstance(val, str) and val.strip():
                try:
                    return ensure_local_dt(datetime.fromisoformat(val))
                except ValueError:
                    pass
            return default_fn()

        def _parse_time(val: object, default_t: time) -> time:
            if isinstance(val, str) and val.strip():
                try:
                    return time.fromisoformat(val)
                except ValueError:
                    pass
            return default_t

        def _parse_int(key: str, default: int) -> int:
            raw = data.get(key, default)
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default

        try:
            mode = TrackMode(data.get("mode", TrackMode.PARTIAL_REPLACE.value))
        except ValueError:
            mode = TrackMode.PARTIAL_REPLACE

        try:
            prec = ReplacePrecision(
                data.get("replace_precision", ReplacePrecision.YEAR.value)
            )
        except ValueError:
            prec = ReplacePrecision.YEAR

        step_sort_raw = data.get("step_sort_by", "name")
        step_sort: Literal["name", "orig_time"] = (
            "orig_time" if step_sort_raw == "orig_time" else "name"
        )

        return cls(
            mode=mode,
            replace_precision=prec,
            target_year=_parse_int("target_year", 2024),
            target_month=_parse_int("target_month", 1),
            target_day=_parse_int("target_day", 1),
            target_hour=_parse_int("target_hour", 9),
            target_minute=_parse_int("target_minute", 0),
            shift_years=_parse_int("shift_years", 1),
            shift_days=_parse_int("shift_days", 0),
            shift_hours=_parse_int("shift_hours", 0),
            shift_minutes=_parse_int("shift_minutes", 0),
            shift_seconds=_parse_int("shift_seconds", 0),
            fixed_dt=_parse_dt(data.get("fixed_dt"), _default_fixed_dt),
            rand_start=_parse_dt(data.get("rand_start"), _default_rand_start),
            rand_end=_parse_dt(data.get("rand_end"), _default_rand_end),
            rand_work_hours_only=bool(data.get("rand_work_hours_only", True)),
            rand_work_start=_parse_time(data.get("rand_work_start"), time(9, 0, 0)),
            rand_work_end=_parse_time(data.get("rand_work_end"), time(18, 0, 0)),
            rand_weekdays_only=bool(data.get("rand_weekdays_only", True)),
            rand_sort_ascending=bool(data.get("rand_sort_ascending", False)),
            step_sort_by=step_sort,
            step_use_custom_start=bool(data.get("step_use_custom_start", False)),
            step_custom_start=_parse_dt(data.get("step_custom_start"), _default_fixed_dt),
            step_min_seconds=_parse_int("step_min_seconds", 60),
            step_max_seconds=_parse_int("step_max_seconds", 900),
            lag_min_seconds=_parse_int("lag_min_seconds", 300),
            lag_max_seconds=_parse_int("lag_max_seconds", 3600),
            lag_work_hours_only=bool(data.get("lag_work_hours_only", False)),
            lag_work_start=_parse_time(data.get("lag_work_start"), time(9, 0, 0)),
            lag_work_end=_parse_time(data.get("lag_work_end"), time(18, 0, 0)),
            lag_weekdays_only=bool(data.get("lag_weekdays_only", False)),
            jitter_enabled=bool(data.get("jitter_enabled", False)),
            jitter_seconds=_parse_int("jitter_seconds", 300),
        )


@dataclass
class TimeRule:
    """Configuration for computing target timestamps."""

    mode: RuleMode = RuleMode.YEAR_REPLACE
    target_year: int = 2024
    replace_precision: ReplacePrecision = ReplacePrecision.YEAR
    target_month: int = 1
    target_day: int = 1
    target_hour: int = 9
    target_minute: int = 0
    shift_years: int = 1
    shift_days: int = 0
    shift_hours: int = 0
    shift_minutes: int = 0
    shift_seconds: int = 0
    fixed_created: datetime = field(default_factory=_default_fixed_dt)
    fixed_modified: datetime = field(default_factory=_default_fixed_dt)
    fixed_accessed: datetime = field(default_factory=_default_fixed_dt)
    rand_start: datetime = field(default_factory=_default_rand_start)
    rand_end: datetime = field(default_factory=_default_rand_end)
    rand_work_hours_only: bool = True
    rand_work_start: time = field(default_factory=lambda: time(9, 0, 0))
    rand_work_end: time = field(default_factory=lambda: time(18, 0, 0))
    rand_weekdays_only: bool = True
    rand_max_gap_minutes: int = 120
    smart_baseline: bool = True
    enforce_order: bool = True
    old_year_watch: str = "2023"
    spread: SpreadConfig = field(default_factory=SpreadConfig)
    created_rule: Optional[TrackRule] = None
    modified_rule: Optional[TrackRule] = None
    accessed_policy: AccessedPolicy = AccessedPolicy.FOLLOW_MODIFIED

    @property
    def is_dual_track(self) -> bool:
        return self.created_rule is not None or self.modified_rule is not None

    def __post_init__(self) -> None:
        self.fixed_created = ensure_local_dt(self.fixed_created)
        self.fixed_modified = ensure_local_dt(self.fixed_modified)
        self.fixed_accessed = ensure_local_dt(self.fixed_accessed)
        self.rand_start = ensure_local_dt(self.rand_start)
        self.rand_end = ensure_local_dt(self.rand_end)

    def validate(self) -> list[str]:
        """Return a list of Chinese validation errors for this TimeRule."""
        errors: list[str] = list(self.spread.validate())
        if self.is_dual_track:
            if self.created_rule is not None:
                errors.extend(f"创建时间: {msg}" for msg in self.created_rule.validate())
            if self.modified_rule is not None:
                errors.extend(f"修改时间: {msg}" for msg in self.modified_rule.validate())
            return errors

        if self.mode == RuleMode.YEAR_REPLACE:
            if not (1601 <= self.target_year <= 9999):
                errors.append(f"目标年份 {self.target_year} 超出 Windows 支持范围 (1601-9999)")
            if not (1 <= self.target_month <= 12):
                errors.append(f"目标月份无效: {self.target_month}")
            if not (1 <= self.target_day <= 31):
                errors.append(f"目标日期无效: {self.target_day}")
            if not (0 <= self.target_hour <= 23):
                errors.append(f"目标小时无效: {self.target_hour}")
            if not (0 <= self.target_minute <= 59):
                errors.append(f"目标分钟无效: {self.target_minute}")
        elif self.mode == RuleMode.FIXED:
            for lbl, dt in (
                ("固定创建时间", self.fixed_created),
                ("固定修改时间", self.fixed_modified),
                ("固定访问时间", self.fixed_accessed),
            ):
                if not (1601 <= dt.year <= 9999):
                    errors.append(f"{lbl}年份 {dt.year} 超出范围 (1601-9999)")
        elif self.mode == RuleMode.RANDOM_RANGE:
            if self.rand_end < self.rand_start:
                errors.append("随机区间的结束时间不能早于开始时间")
            if self.rand_work_hours_only and self.rand_work_end < self.rand_work_start:
                errors.append("随机工作时段的结束时间不能早于开始时间")
            if self.rand_max_gap_minutes < 0:
                errors.append("随机修改最大间隔不能为负数")
        return errors


@dataclass
class CopyOptions:
    """Configuration for timestamp-preserving copy with optional offset and dispersion."""

    mode: CopyTimeMode = CopyTimeMode.EXACT
    preserve_structure: bool = True
    sync_internal_metadata: bool = True
    shift_years: int = 0
    shift_days: int = 0
    shift_hours: int = 0
    shift_minutes: int = 0
    shift_seconds: int = 0
    use_custom_start: bool = False
    custom_start: datetime = field(default_factory=_default_fixed_dt)
    rand_start: datetime = field(default_factory=_default_rand_start)
    rand_end: datetime = field(default_factory=_default_rand_end)
    rand_work_hours_only: bool = True
    rand_work_start: time = field(default_factory=lambda: time(9, 0, 0))
    rand_work_end: time = field(default_factory=lambda: time(18, 0, 0))
    rand_weekdays_only: bool = True
    rand_sort_ascending: bool = True
    spread: SpreadConfig = field(default_factory=SpreadConfig)
    created_rule: Optional[TrackRule] = None
    modified_rule: Optional[TrackRule] = None
    accessed_policy: AccessedPolicy = AccessedPolicy.FOLLOW_MODIFIED
    enforce_order: bool = True
    smart_baseline: bool = True

    @property
    def is_dual_track(self) -> bool:
        return self.created_rule is not None or self.modified_rule is not None

    @property
    def is_pure_exact(self) -> bool:
        if self.spread.spread_mode != SpreadMode.NONE or self.spread.auto_edit_gap:
            return False
        if self.is_dual_track:
            c_mode = self.created_rule.mode if self.created_rule else TrackMode.KEEP_ORIGINAL
            m_mode = self.modified_rule.mode if self.modified_rule else TrackMode.FOLLOW_CREATED
            return c_mode == TrackMode.KEEP_ORIGINAL and m_mode in (
                TrackMode.KEEP_ORIGINAL,
                TrackMode.FOLLOW_CREATED,
            )
        return self.mode == CopyTimeMode.EXACT

    def __post_init__(self) -> None:
        self.custom_start = ensure_local_dt(self.custom_start)
        self.rand_start = ensure_local_dt(self.rand_start)
        self.rand_end = ensure_local_dt(self.rand_end)


@dataclass
class CopyPlanEntry:
    """Planned or executed copy item with original and target timestamps."""

    src: Path
    dst: Path
    rel_display: str
    is_dir: bool
    orig_times: TimestampSet
    planned_times: TimestampSet


@dataclass
class ProcessOptions:
    """Execution options for batch timestamp modification."""

    output_mode: Literal["output_dir", "in_place"] = "output_dir"
    output_dir: Optional[Path] = None
    create_backup: bool = True
    sync_folder_times: bool = True
    rewrite_ooxml_zip_times: bool = True
    clean_pdf_history: bool = True
    shift_office_revisions: bool = False
    preserve_folder_structure: bool = True


@dataclass
class FilePlanItem:
    """An item queued for batch processing with computed and optional manual targets."""

    inspection: FileInspection
    computed_target: Optional[TimestampSet] = None
    manual_override: Optional[TimestampSet] = None
    selected: bool = True

    @property
    def effective_target(self) -> Optional[TimestampSet]:
        return self.manual_override or self.computed_target


@dataclass
class ProcessResult:
    """Result of processing a single file or directory."""

    src_path: Path
    dst_path: Path
    success: bool
    message: str
    updated_layers: list[str] = field(default_factory=list)
    post_inspection: Optional[FileInspection] = None
