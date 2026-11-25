"""Handler for inspecting and rewriting timestamps inside existing .zip archives."""

from __future__ import annotations

import os
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.core.handlers.base import MetadataHandler
from src.core.models import ProcessOptions, TimeRule, TimestampSet, TraceFinding
from src.core.zip_ntfs import (
    build_ntfs_extra,
    dos_tuple_to_dt,
    dt_to_dos_tuple,
    parse_zip_extra_times,
    strip_time_extras,
)


class ZipArchiveHandler(MetadataHandler):
    """Inspect and rewrite timestamps of all entries inside an existing ZIP archive."""

    format_name = "ZIP 压缩包"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        if path.suffix.lower() != ".zip":
            return False
        return magic.startswith((b"PK\x03\x04", b"PK\x05\x06"))

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        created_list: list[datetime] = []
        modified_list: list[datetime] = []

        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            for zi in infos:
                extra_ts = parse_zip_extra_times(zi.extra)
                if extra_ts is not None:
                    created_list.append(extra_ts.created)
                    modified_list.append(extra_ts.modified)
                else:
                    dt = dos_tuple_to_dt(zi.date_time)
                    created_list.append(dt)
                    modified_list.append(dt)

            if infos:
                min_m = min(modified_list)
                max_m = max(modified_list)
                years = sorted({str(d.year) for d in created_list + modified_list})
                findings.append(
                    TraceFinding(
                        layer="ZIP 内部条目",
                        field=f"共 {len(infos)} 个条目",
                        raw_value=(
                            f"时间范围 {min_m.strftime('%Y-%m-%d %H:%M:%S')} ~ "
                            f"{max_m.strftime('%Y-%m-%d %H:%M:%S')} (年份: {', '.join(years)})"
                        ),
                        parsed_dt=max_m,
                    )
                )

        ic = min(created_list) if created_list else None
        im = max(modified_list) if modified_list else None
        return (ic, im, findings, 0)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        tmp_path = path.with_name(f".{path.name}.tmp_{os.getpid()}")
        ntfs_extra = build_ntfs_extra(target)
        dos_dt = dt_to_dos_tuple(target.modified)

        try:
            with zipfile.ZipFile(path, "r") as zin, zipfile.ZipFile(
                tmp_path, "w", allowZip64=True
            ) as zout:
                for orig_zi in zin.infolist():
                    new_zi = zipfile.ZipInfo(orig_zi.filename, date_time=dos_dt)
                    new_zi.compress_type = orig_zi.compress_type
                    new_zi.external_attr = orig_zi.external_attr
                    new_zi.comment = orig_zi.comment
                    new_zi.extra = strip_time_extras(orig_zi.extra) + ntfs_extra
                    data = zin.read(orig_zi.filename)
                    zout.writestr(new_zi, data)
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return ["ZIP 内部条目时间 (DOS + NTFS 0x000a + 0x5455)"]
