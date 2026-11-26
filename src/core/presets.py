"""Built-in and user-saved timestamp rule presets with atomic JSON persistence."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Optional

from src.core.models import ReplacePrecision, TrackMode, TrackRule, ensure_local_dt
from src.core.win_fs import atomic_replace, clear_protected_attributes

logger = logging.getLogger(__name__)

DEFAULT_PRESETS_PATH = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "TimeForge" / "presets.json"
)


@dataclass
class PresetItem:
    """A named dual-track timestamp rule preset."""

    name: str
    description: str
    created_rule: TrackRule
    modified_rule: TrackRule
    builtin: bool = False
    auto_edit_gap: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "created_rule": self.created_rule.to_dict(),
            "modified_rule": self.modified_rule.to_dict(),
            "auto_edit_gap": bool(self.auto_edit_gap),
        }

    @classmethod
    def from_dict(cls, data: dict, *, builtin: bool = False) -> PresetItem:
        if not isinstance(data, dict):
            raise ValueError("Preset entry must be a JSON object.")
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("Preset entry missing non-empty name.")
        desc = str(data.get("description", ""))
        c_raw = data.get("created_rule")
        m_raw = data.get("modified_rule")
        c_rule = TrackRule.from_dict(c_raw) if isinstance(c_raw, dict) else TrackRule()
        m_rule = (
            TrackRule.from_dict(m_raw)
            if isinstance(m_raw, dict)
            else TrackRule(mode=TrackMode.FOLLOW_CREATED)
        )
        return cls(
            name=name,
            description=desc,
            created_rule=c_rule,
            modified_rule=m_rule,
            builtin=builtin,
            auto_edit_gap=bool(data.get("auto_edit_gap", False)),
        )


def _builtin_presets() -> list[PresetItem]:
    """Return practical built-in presets covering the most common workflows."""
    return [
        PresetItem(
            name="仅改年份（保持月日时分）",
            description="仅替换年份为 2024，保留原始月、日、时、分、秒及编辑间隔",
            created_rule=TrackRule(
                mode=TrackMode.PARTIAL_REPLACE,
                replace_precision=ReplacePrecision.YEAR,
                target_year=2024,
            ),
            modified_rule=TrackRule(mode=TrackMode.FOLLOW_CREATED),
            builtin=True,
            auto_edit_gap=False,
        ),
        PresetItem(
            name="工作时间随机分布（保留编辑间隔）",
            description="创建时间在工作日 09:00-18:00 内随机分布，修改时间相对顺延 5~60 分钟",
            created_rule=TrackRule(
                mode=TrackMode.RANDOM_RANGE,
                rand_start=ensure_local_dt(datetime(2024, 1, 2, 9, 0, 0)),
                rand_end=ensure_local_dt(datetime(2024, 12, 31, 18, 0, 0)),
                rand_work_hours_only=True,
                rand_work_start=time(9, 0, 0),
                rand_work_end=time(18, 0, 0),
                rand_weekdays_only=True,
            ),
            modified_rule=TrackRule(
                mode=TrackMode.RELATIVE_LAG,
                lag_min_seconds=300,
                lag_max_seconds=3600,
                lag_work_hours_only=True,
                lag_work_start=time(9, 0, 0),
                lag_work_end=time(18, 0, 0),
                lag_weekdays_only=True,
            ),
            builtin=True,
            auto_edit_gap=True,
        ),
        PresetItem(
            name="统一为同一固定时间",
            description="将创建时间与修改时间统一设置为固定时间点",
            created_rule=TrackRule(
                mode=TrackMode.FIXED,
                fixed_dt=ensure_local_dt(datetime(2024, 5, 20, 10, 30, 0)),
            ),
            modified_rule=TrackRule(mode=TrackMode.FOLLOW_CREATED),
            builtin=True,
            auto_edit_gap=False,
        ),
        PresetItem(
            name="递增序列（按顺序间隔分布）",
            description="按文件名自然顺序每次递增 1~10 分钟，修改时间相对顺延 2~15 分钟",
            created_rule=TrackRule(
                mode=TrackMode.SEQUENTIAL_STEP,
                step_sort_by="name",
                step_use_custom_start=True,
                step_custom_start=ensure_local_dt(datetime(2024, 5, 20, 9, 0, 0)),
                step_min_seconds=60,
                step_max_seconds=600,
            ),
            modified_rule=TrackRule(
                mode=TrackMode.RELATIVE_LAG,
                lag_min_seconds=120,
                lag_max_seconds=900,
            ),
            builtin=True,
            auto_edit_gap=True,
        ),
    ]


def _resolve_presets_path(presets_path: Optional[Path]) -> Path:
    return Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH


def _load_user_presets(path: Path) -> list[PresetItem]:
    if not path.is_file():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except Exception as exc:
        logger.warning("Failed to read presets file %s: %s", path, exc)
        return []

    entries = payload.get("presets", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        logger.warning("Unexpected presets JSON structure in %s; ignoring.", path)
        return []

    items: list[PresetItem] = []
    for raw in entries:
        try:
            items.append(PresetItem.from_dict(raw, builtin=False))
        except Exception as exc:
            logger.warning("Skipping malformed preset entry in %s: %s", path, exc)
    return items


def _write_user_presets(path: Path, items: list[PresetItem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "presets": [it.to_dict() for it in items if not it.builtin],
    }
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        atomic_replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                clear_protected_attributes(tmp_path)
                tmp_path.unlink()
            except OSError:
                pass
        raise


def load_all_presets(presets_path: Optional[Path] = None) -> list[PresetItem]:
    """Return built-in presets followed by user-saved presets from presets.json."""
    path = _resolve_presets_path(presets_path)
    return _builtin_presets() + _load_user_presets(path)


def save_user_preset(
    name: str,
    created_rule: TrackRule,
    modified_rule: TrackRule,
    description: str = "",
    auto_edit_gap: bool = False,
    presets_path: Optional[Path] = None,
) -> PresetItem:
    """Save or overwrite a user preset atomically in presets.json."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("预设名称不能为空。")

    path = _resolve_presets_path(presets_path)
    existing = _load_user_presets(path)
    new_item = PresetItem(
        name=clean_name,
        description=description.strip(),
        created_rule=TrackRule.from_dict(created_rule.to_dict()),
        modified_rule=TrackRule.from_dict(modified_rule.to_dict()),
        builtin=False,
        auto_edit_gap=bool(auto_edit_gap),
    )

    updated: list[PresetItem] = []
    replaced = False
    for it in existing:
        if it.name == clean_name:
            updated.append(new_item)
            replaced = True
        else:
            updated.append(it)
    if not replaced:
        updated.append(new_item)

    _write_user_presets(path, updated)
    return new_item


def delete_user_preset(name: str, presets_path: Optional[Path] = None) -> bool:
    """Delete a user-saved preset by name; return True if removed, False if not found."""
    clean_name = name.strip()
    if not clean_name:
        return False
    path = _resolve_presets_path(presets_path)
    existing = _load_user_presets(path)
    remaining = [it for it in existing if it.name != clean_name]
    if len(remaining) == len(existing):
        return False
    _write_user_presets(path, remaining)
    return True
