"""Handler for OOXML documents (.docx, .xlsx, .pptx, OOXML .wps/.et/.dps)."""

from __future__ import annotations

import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from dateutil import parser as dt_parser
from lxml import etree

from src.core.handlers.base import MetadataHandler
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
)
from src.core.rule_engine import shift_single_datetime
from src.core.zip_ntfs import (
    build_ntfs_extra,
    dos_tuple_to_dt,
    dt_to_dos_tuple,
    parse_zip_extra_times,
    strip_time_extras,
)

OOXML_EXTS = {
    ".docx",
    ".xlsx",
    ".pptx",
    ".docm",
    ".xlsm",
    ".pptm",
    ".dotx",
    ".xltx",
    ".potx",
    ".wps",
    ".et",
    ".dps",
}

NS_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_DCTERMS = "http://purl.org/dc/terms/"
NS_DCMITYPE = "http://purl.org/dc/dcmitype/"
NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?$")

_REVISION_XML_PATTERNS = (
    "word/document.xml",
    "word/comments",
    "word/header",
    "word/footer",
    "word/footnotes.xml",
    "word/endnotes.xml",
    "ppt/comments/",
    "xl/comments",
    "xl/threadedComments/",
)


def _is_revision_xml(name: str) -> bool:
    low = name.lower()
    if not low.endswith(".xml"):
        return False
    return any(low.startswith(pat.lower()) for pat in _REVISION_XML_PATTERNS)


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip()
    if not txt:
        return None
    try:
        dt = dt_parser.isoparse(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return ensure_local_dt(dt)
    except Exception:
        return None


def _format_w3cdtf_utc(dt: datetime) -> str:
    return ensure_local_dt(dt).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_preserving_style(dt: datetime, orig_raw: str) -> str:
    """Format datetime matching the original ISO-8601 string style (Z, offset, or naive)."""
    orig = orig_raw.strip()
    local_dt = ensure_local_dt(dt)
    if orig.endswith("Z"):
        return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if re.search(r"[+-]\d{2}:\d{2}$", orig):
        s = local_dt.strftime("%Y-%m-%dT%H:%M:%S%z")
        return s[:-2] + ":" + s[-2:]
    if "T" in orig:
        return local_dt.strftime("%Y-%m-%dT%H:%M:%S")
    return local_dt.strftime("%Y-%m-%d")


class OOXMLHandler(MetadataHandler):
    """Inspect and modify Office Open XML documents and their internal ZIP timestamps."""

    format_name = "Office OOXML"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        if not magic.startswith(b"PK\x03\x04"):
            return False
        ext = path.suffix.lower()
        if ext not in OOXML_EXTS and ext != ".zip":
            # Still probe if it has [Content_Types].xml
            pass
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                if "[Content_Types].xml" in names or "docProps/core.xml" in names:
                    return True
                if ext in OOXML_EXTS and any(
                    n.startswith(("word/", "xl/", "ppt/")) for n in names
                ):
                    return True
        except Exception:
            return False
        return False

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        internal_created: Optional[datetime] = None
        internal_modified: Optional[datetime] = None
        revision_count = 0

        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)

        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            if "docProps/core.xml" in names:
                raw_core = zf.read("docProps/core.xml")
                root = etree.fromstring(raw_core, parser=parser)
                if root is not None:
                    el_c = root.find(f"{{{NS_DCTERMS}}}created")
                    if el_c is not None and (el_c.text or "").strip():
                        raw = el_c.text.strip()
                        dt = _parse_iso_dt(raw)
                        internal_created = dt
                        findings.append(
                            TraceFinding(
                                layer="Office 元数据",
                                field="docProps/core.xml: created",
                                raw_value=raw,
                                parsed_dt=dt,
                            )
                        )
                    el_m = root.find(f"{{{NS_DCTERMS}}}modified")
                    if el_m is not None and (el_m.text or "").strip():
                        raw = el_m.text.strip()
                        dt = _parse_iso_dt(raw)
                        internal_modified = dt
                        findings.append(
                            TraceFinding(
                                layer="Office 元数据",
                                field="docProps/core.xml: modified",
                                raw_value=raw,
                                parsed_dt=dt,
                            )
                        )
                    el_p = root.find(f"{{{NS_CP}}}lastPrinted")
                    if el_p is not None and (el_p.text or "").strip():
                        raw = el_p.text.strip()
                        dt = _parse_iso_dt(raw)
                        findings.append(
                            TraceFinding(
                                layer="Office 元数据",
                                field="docProps/core.xml: lastPrinted",
                                raw_value=raw,
                                parsed_dt=dt,
                            )
                        )

            # Inspect internal ZIP entry timestamps
            zip_dts: list[datetime] = []
            for zi in zf.infolist():
                extra_ts = parse_zip_extra_times(zi.extra)
                if extra_ts is not None:
                    zip_dts.append(extra_ts.modified)
                else:
                    zip_dts.append(dos_tuple_to_dt(zi.date_time))
            if zip_dts:
                min_dt = min(zip_dts)
                max_dt = max(zip_dts)
                years = sorted({str(d.year) for d in zip_dts})
                raw_summary = (
                    f"{len(zip_dts)} 个内部条目 | 范围 {min_dt.strftime('%Y-%m-%d %H:%M:%S')} ~ "
                    f"{max_dt.strftime('%Y-%m-%d %H:%M:%S')} (年份: {', '.join(years)})"
                )
                findings.append(
                    TraceFinding(
                        layer="OOXML 内部 ZIP 条目",
                        field="ZIP 条目时间戳",
                        raw_value=raw_summary,
                        parsed_dt=max_dt,
                    )
                )

            # Scan comments / tracked changes / revisions for ISO dates
            rev_samples: list[tuple[str, str, Optional[datetime]]] = []
            for name in zf.namelist():
                if not _is_revision_xml(name):
                    continue
                try:
                    xml_bytes = zf.read(name)
                    xroot = etree.fromstring(xml_bytes, parser=parser)
                except Exception:
                    continue
                if xroot is None:
                    continue
                for elem in xroot.iter():
                    for attr_k, attr_v in elem.attrib.items():
                        local_attr = attr_k.split("}")[-1].lower()
                        if local_attr in ("date", "dt") and _ISO_DATE_RE.match(attr_v.strip()):
                            revision_count += 1
                            if len(rev_samples) < 25:
                                rev_samples.append((name, attr_v.strip(), _parse_iso_dt(attr_v)))

            for part_name, raw_val, parsed in rev_samples:
                findings.append(
                    TraceFinding(
                        layer="Office 批注/修订日期",
                        field=part_name,
                        raw_value=raw_val,
                        parsed_dt=parsed,
                    )
                )

        return (internal_created, internal_modified, findings, revision_count)

    def _update_core_xml(
        self, raw_core: Optional[bytes], target: TimestampSet
    ) -> bytes:
        nsmap = {
            "cp": NS_CP,
            "dc": NS_DC,
            "dcterms": NS_DCTERMS,
            "dcmitype": NS_DCMITYPE,
            "xsi": NS_XSI,
        }
        if raw_core:
            parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
            root = etree.fromstring(raw_core, parser=parser)
        else:
            root = etree.Element(f"{{{NS_CP}}}coreProperties", nsmap=nsmap)

        def _set_dcterms_el(tag_local: str, iso_val: str) -> None:
            el = root.find(f"{{{NS_DCTERMS}}}{tag_local}")
            if el is None:
                el = etree.SubElement(root, f"{{{NS_DCTERMS}}}{tag_local}")
            el.set(f"{{{NS_XSI}}}type", "dcterms:W3CDTF")
            el.text = iso_val

        _set_dcterms_el("created", _format_w3cdtf_utc(target.created))
        _set_dcterms_el("modified", _format_w3cdtf_utc(target.modified))

        el_printed = root.find(f"{{{NS_CP}}}lastPrinted")
        if el_printed is not None:
            el_printed.text = _format_w3cdtf_utc(target.modified)

        return etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )

    def _ensure_core_registration(
        self, entries: dict[str, bytes]
    ) -> None:
        """If docProps/core.xml was newly created, register it in [Content_Types].xml and _rels/.rels."""
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
        if "[Content_Types].xml" in entries:
            ct_root = etree.fromstring(entries["[Content_Types].xml"], parser=parser)
            if ct_root is not None:
                ns = ct_root.nsmap.get(None, "http://schemas.openxmlformats.org/package/2006/content-types")
                has_core = any(
                    el.attrib.get("PartName", "").lower() == "/docprops/core.xml"
                    for el in ct_root.findall(f"{{{ns}}}Override")
                )
                if not has_core:
                    ov = etree.SubElement(ct_root, f"{{{ns}}}Override")
                    ov.set("PartName", "/docProps/core.xml")
                    ov.set(
                        "ContentType",
                        "application/vnd.openxmlformats-package.core-properties+xml",
                    )
                    entries["[Content_Types].xml"] = etree.tostring(
                        ct_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )

        if "_rels/.rels" in entries:
            rels_root = etree.fromstring(entries["_rels/.rels"], parser=parser)
            if rels_root is not None:
                ns = rels_root.nsmap.get(None, "http://schemas.openxmlformats.org/package/2006/relationships")
                core_rel_type = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
                has_rel = any(
                    el.attrib.get("Type") == core_rel_type
                    for el in rels_root.findall(f"{{{ns}}}Relationship")
                )
                if not has_rel:
                    existing_ids = {
                        el.attrib.get("Id", "")
                        for el in rels_root.findall(f"{{{ns}}}Relationship")
                    }
                    idx = 1
                    while f"rId{idx}" in existing_ids:
                        idx += 1
                    rel = etree.SubElement(rels_root, f"{{{ns}}}Relationship")
                    rel.set("Id", f"rId{idx}")
                    rel.set("Type", core_rel_type)
                    rel.set("Target", "docProps/core.xml")
                    entries["_rels/.rels"] = etree.tostring(
                        rels_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )

    def _shift_revisions_xml(
        self, xml_bytes: bytes, target: TimestampSet, rule: Optional[TimeRule]
    ) -> bytes:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
        root = etree.fromstring(xml_bytes, parser=parser)
        if root is None:
            return xml_bytes
        changed = False
        for elem in root.iter():
            for attr_k in list(elem.attrib.keys()):
                local_attr = attr_k.split("}")[-1].lower()
                if local_attr in ("date", "dt"):
                    raw = elem.attrib[attr_k].strip()
                    if _ISO_DATE_RE.match(raw):
                        parsed = _parse_iso_dt(raw)
                        if parsed is not None:
                            shifted = shift_single_datetime(parsed, target.modified, rule)
                            elem.attrib[attr_k] = _format_preserving_style(shifted, raw)
                            changed = True
        if not changed:
            return xml_bytes
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    def apply(
        self,
        path: Path,
        target: TimestampSet,
        options: ProcessOptions,
        rule: Optional[TimeRule] = None,
    ) -> list[str]:
        updated_layers: list[str] = []
        tmp_path = path.with_name(f".{path.name}.tmp_{os.getpid()}")

        try:
            with zipfile.ZipFile(path, "r") as zin:
                orig_infos = zin.infolist()
                raw_map: dict[str, bytes] = {}
                for zi in orig_infos:
                    raw_map[zi.filename] = zin.read(zi.filename)

            core_existed = "docProps/core.xml" in raw_map
            raw_map["docProps/core.xml"] = self._update_core_xml(
                raw_map.get("docProps/core.xml"), target
            )
            if not core_existed:
                self._ensure_core_registration(raw_map)
            updated_layers.append("Office 元数据 (core.xml)")

            if options.shift_office_revisions:
                rev_updated = False
                for fname in list(raw_map.keys()):
                    if _is_revision_xml(fname):
                        new_xml = self._shift_revisions_xml(raw_map[fname], target, rule)
                        if new_xml != raw_map[fname]:
                            raw_map[fname] = new_xml
                            rev_updated = True
                if rev_updated:
                    updated_layers.append("Office 批注/修订日期")

            ntfs_extra = build_ntfs_extra(target)
            dos_dt = dt_to_dos_tuple(target.modified)

            with zipfile.ZipFile(tmp_path, "w", allowZip64=True) as zout:
                seen_names: set[str] = set()
                for orig_zi in orig_infos:
                    name = orig_zi.filename
                    seen_names.add(name)
                    new_zi = zipfile.ZipInfo(name)
                    new_zi.compress_type = orig_zi.compress_type
                    new_zi.external_attr = orig_zi.external_attr
                    new_zi.comment = orig_zi.comment
                    if options.rewrite_ooxml_zip_times:
                        new_zi.date_time = dos_dt
                        new_zi.extra = strip_time_extras(orig_zi.extra) + ntfs_extra
                    else:
                        new_zi.date_time = orig_zi.date_time
                        new_zi.extra = orig_zi.extra
                    zout.writestr(new_zi, raw_map[name])

                if not core_existed and "docProps/core.xml" not in seen_names:
                    new_zi = zipfile.ZipInfo("docProps/core.xml", date_time=dos_dt)
                    new_zi.compress_type = zipfile.ZIP_DEFLATED
                    if options.rewrite_ooxml_zip_times:
                        new_zi.extra = ntfs_extra
                    zout.writestr(new_zi, raw_map["docProps/core.xml"])

            if options.rewrite_ooxml_zip_times:
                updated_layers.append("OOXML 内部 ZIP 条目时间")

            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return updated_layers
