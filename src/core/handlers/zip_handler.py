"""Handler for inspecting and rewriting timestamps inside existing .zip archives."""

from __future__ import annotations

import logging
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.core.handlers.base import (
    ZIP_TIME_AND_Z64_EXTRA_IDS,
    MetadataHandler,
    make_sibling_tmp_path,
    safe_atomic_replace,
    strip_zip_extra_ids,
)
from src.core.models import ProcessOptions, TimeRule, TimestampSet, TraceFinding
from src.core.zip_ntfs import (
    build_ntfs_extra,
    dos_tuple_to_dt,
    dt_to_dos_tuple,
    parse_zip_extra_times,
)

logger = logging.getLogger(__name__)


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
        tmp_path = make_sibling_tmp_path(path)
        ntfs_extra = build_ntfs_extra(target)
        dos_dt = dt_to_dos_tuple(target.modified)

        try:
            with zipfile.ZipFile(path, "r") as zin:
                orig_infos = zin.infolist()
                for zi in orig_infos:
                    if zi.flag_bits & 0x1:
                        raise ValueError(
                            "ZIP 压缩包包含加密条目，无法在无密码情况下重写内部时间"
                        )

                with zipfile.ZipFile(tmp_path, "w", allowZip64=True) as zout:
                    zout.comment = zin.comment
                    for orig_zi in orig_infos:
                        new_zi = zipfile.ZipInfo(orig_zi.filename, date_time=dos_dt)
                        new_zi.compress_type = orig_zi.compress_type
                        new_zi.external_attr = orig_zi.external_attr
                        new_zi.internal_attr = orig_zi.internal_attr
                        new_zi.create_system = orig_zi.create_system
                        new_zi.create_version = orig_zi.create_version
                        new_zi.extract_version = orig_zi.extract_version
                        new_zi.comment = orig_zi.comment
                        new_zi.extra = (
                            strip_zip_extra_ids(orig_zi.extra, ZIP_TIME_AND_Z64_EXTRA_IDS)
                            + ntfs_extra
                        )
                        if orig_zi.is_dir():
                            zout.writestr(new_zi, b"")
                        else:
                            with zin.open(orig_zi, "r") as src_f, zout.open(
                                new_zi,
                                "w",
                                force_zip64=orig_zi.file_size >= zipfile.ZIP64_LIMIT,
                            ) as dst_f:
                                shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)

            safe_atomic_replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp ZIP %s: %s", tmp_path, exc)

        return ["ZIP 内部条目时间 (DOS + NTFS 0x000a + 0x5455)"]
