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
    """Ensure a datetime is timezone-aware in the local system timezone."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=get_local_tz())
    return dt.astimezone(get_local_tz())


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


def _default_fixed_dt() -> datetime:
    return ensure_local_dt(datetime(2024, 5, 20, 10, 30, 0))


def _default_rand_start() -> datetime:
    return ensure_local_dt(datetime(2024, 1, 1, 9, 0, 0))


def _default_rand_end() -> datetime:
    return ensure_local_dt(datetime(2024, 12, 31, 18, 0, 0))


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

    def __post_init__(self) -> None:
        self.fixed_created = ensure_local_dt(self.fixed_created)
        self.fixed_modified = ensure_local_dt(self.fixed_modified)
        self.fixed_accessed = ensure_local_dt(self.fixed_accessed)
        self.rand_start = ensure_local_dt(self.rand_start)
        self.rand_end = ensure_local_dt(self.rand_end)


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
