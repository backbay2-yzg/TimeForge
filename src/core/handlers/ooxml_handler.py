"""Handler for OOXML documents (.docx, .xlsx, .pptx, OOXML .wps/.et/.dps)."""

from __future__ import annotations

import logging
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from lxml import etree

from src.core.handlers.base import (
    ZIP_EXTRA_ZIP64,
    ZIP_TIME_AND_Z64_EXTRA_IDS,
    MetadataHandler,
    make_sibling_tmp_path,
    safe_atomic_replace,
    strip_zip_extra_ids,
)
from src.core.handlers.xmp_utils import make_safe_xml_parser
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
)

logger = logging.getLogger(__name__)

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
    ".dotm",
    ".xltm",
    ".potm",
    ".wps",
    ".et",
    ".dps",
}

_NON_OFFICE_ZIP_EXTS = frozenset(
    {
        ".zip",
        ".nupkg",
        ".vsix",
        ".xps",
        ".oxps",
        ".3mf",
        ".jar",
        ".apk",
        ".epub",
        ".odt",
        ".ods",
        ".odp",
    }
)

_OFFICE_CONTENT_TYPE_MARKERS = (
    b"application/vnd.openxmlformats-officedocument.wordprocessingml.",
    b"application/vnd.openxmlformats-officedocument.spreadsheetml.",
    b"application/vnd.openxmlformats-officedocument.presentationml.",
    b"application/vnd.ms-word.",
    b"application/vnd.ms-excel.",
    b"application/vnd.ms-powerpoint.",
)

NS_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_DCTERMS = "http://purl.org/dc/terms/"
NS_DCMITYPE = "http://purl.org/dc/dcmitype/"
NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"
NS_CUSTOM_PROPS = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
NS_VT = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"

_ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)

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


def _find_entry_ci(names: list[str], target_lower: str) -> Optional[str]:
    """Locate a ZIP member matching target_lower case-insensitively (OPC spec)."""
    for n in names:
        if n.lower() == target_lower:
            return n
    return None


def _has_ooxml_signature(names: list[str]) -> bool:
    """Detect OOXML XML digital signatures or signed VBA macros."""
    for n in names:
        low = n.lower().replace("\\", "/")
        if low.startswith("_xmlsignatures/") or low.endswith("/vbasignature.bin") or low == "vbasignature.bin":
            return True
    return False


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return ensure_local_dt(dt)
    except ValueError:
        pass
    try:
        from dateutil import parser as dt_parser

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


def _ensure_root_namespaces(
    root: etree._Element, required: dict[str, str]
) -> tuple[etree._Element, dict[str, str]]:
    """Ensure required namespace URIs are bound on root, returning (root, uri->prefix map)."""
    cur_nsmap = dict(root.nsmap or {})
    uri_to_prefix: dict[str, str] = {
        uri: prefix for prefix, uri in cur_nsmap.items() if prefix is not None
    }
    missing: dict[str, str] = {}
    for pref, uri in required.items():
        if uri not in uri_to_prefix:
            chosen = pref
            idx = 1
            while chosen in cur_nsmap:
                chosen = f"{pref}{idx}"
                idx += 1
            missing[chosen] = uri
            uri_to_prefix[uri] = chosen

    if not missing:
        return root, uri_to_prefix

    merged_nsmap = dict(cur_nsmap)
    merged_nsmap.update(missing)
    new_root = etree.Element(root.tag, attrib=dict(root.attrib), nsmap=merged_nsmap)
    new_root.text = root.text
    new_root.tail = root.tail
    for child in list(root):
        new_root.append(child)
    return new_root, uri_to_prefix


class OOXMLHandler(MetadataHandler):
    """Inspect and modify Office Open XML documents and their internal ZIP timestamps."""

    format_name = "Office OOXML"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        if not magic.startswith(b"PK\x03\x04"):
            return False
        ext = path.suffix.lower()
        if ext in _NON_OFFICE_ZIP_EXTS:
            return False
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
                names_lower = {n.lower() for n in names}
                has_office_dir = any(
                    n.startswith(("word/", "xl/", "ppt/")) for n in names_lower
                )
                if ext in OOXML_EXTS:
                    if (
                        "[content_types].xml" in names_lower
                        or "docprops/core.xml" in names_lower
                        or has_office_dir
                    ):
                        return True
                    return False

                # For unknown/missing extensions, strictly verify genuine Office Open XML parts
                if has_office_dir:
                    return True
                ct_name = _find_entry_ci(names, "[content_types].xml")
                if ct_name is not None:
                    ct_bytes = zf.read(ct_name)
                    if any(marker in ct_bytes for marker in _OFFICE_CONTENT_TYPE_MARKERS):
                        return True
        except Exception as exc:
            logger.debug("OOXMLHandler.can_handle probe failed on %s: %s", path, exc)
            return False
        return False

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        internal_created: Optional[datetime] = None
        internal_modified: Optional[datetime] = None
        revision_count = 0

        parser = make_safe_xml_parser(recover=True)

        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if _has_ooxml_signature(names):
                findings.append(
                    TraceFinding(
                        layer="Office 数字签名",
                        field="数字签名保护",
                        raw_value="检测到 Office 数字签名，为防止签名失效将拒绝修改内部元数据",
                        parsed_dt=None,
                        severity="warning",
                        editable=False,
                    )
                )

            core_name = _find_entry_ci(names, "docprops/core.xml")
            if core_name is not None:
                raw_core = zf.read(core_name)
                if raw_core.strip():
                    root = etree.fromstring(raw_core, parser=parser)
                else:
                    root = None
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

            # Inspect docProps/custom.xml for vt:filetime timestamp properties
            custom_name = _find_entry_ci(names, "docprops/custom.xml")
            if custom_name is not None:
                try:
                    raw_custom = zf.read(custom_name)
                    croot = etree.fromstring(raw_custom, parser=parser) if raw_custom.strip() else None
                    if croot is not None:
                        for prop_el in croot.findall(f"{{{NS_CUSTOM_PROPS}}}property"):
                            prop_name = prop_el.attrib.get("name", "custom")
                            for ft_el in prop_el.findall(f"{{{NS_VT}}}filetime"):
                                raw_ft = (ft_el.text or "").strip()
                                if raw_ft:
                                    dt_ft = _parse_iso_dt(raw_ft)
                                    findings.append(
                                        TraceFinding(
                                            layer="Office 自定义属性",
                                            field=f"docProps/custom.xml: {prop_name}",
                                            raw_value=raw_ft,
                                            parsed_dt=dt_ft,
                                            editable=False,
                                        )
                                    )
                except Exception as exc:
                    logger.debug("Failed to inspect docProps/custom.xml in %s: %s", path, exc)

            # Non-blocking informational notice if embedded OLE/Office objects exist
            embedded_parts = [
                n for n in names if "/embeddings/" in n.lower().replace("\\", "/") and not n.endswith("/")
            ]
            if embedded_parts:
                findings.append(
                    TraceFinding(
                        layer="Office 嵌入对象",
                        field=f"embeddings ({len(embedded_parts)} 个)",
                        raw_value=(
                            f"检测到 {len(embedded_parts)} 个嵌入对象（如内嵌表格/文档），"
                            "其内部时间戳不会随主文档自动修改"
                        ),
                        parsed_dt=None,
                        severity="info",
                        editable=False,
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
            for name in names:
                if not _is_revision_xml(name):
                    continue
                try:
                    xml_bytes = zf.read(name)
                    if not xml_bytes.strip():
                        continue
                    xroot = etree.fromstring(xml_bytes, parser=parser)
                except Exception as exc:
                    logger.debug("Skipping unreadable OOXML part %s in %s: %s", name, path, exc)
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
        root: Optional[etree._Element] = None
        if raw_core and raw_core.strip():
            parser = make_safe_xml_parser(recover=True)
            root = etree.fromstring(raw_core, parser=parser)
        if root is None:
            root = etree.Element(f"{{{NS_CP}}}coreProperties", nsmap=nsmap)

        # Ensure dcterms and xsi prefixes are properly declared on root (avoids undeclared dcterms:W3CDTF)
        root, uri_to_prefix = _ensure_root_namespaces(
            root, {"dcterms": NS_DCTERMS, "xsi": NS_XSI}
        )
        dcterms_prefix = uri_to_prefix[NS_DCTERMS]

        def _set_dcterms_el(tag_local: str, iso_val: str) -> None:
            el = root.find(f"{{{NS_DCTERMS}}}{tag_local}")
            if el is None:
                el = etree.SubElement(root, f"{{{NS_DCTERMS}}}{tag_local}")
            el.set(f"{{{NS_XSI}}}type", f"{dcterms_prefix}:W3CDTF")
            el.text = iso_val

        _set_dcterms_el("created", _format_w3cdtf_utc(target.created))
        _set_dcterms_el("modified", _format_w3cdtf_utc(target.modified))

        el_printed = root.find(f"{{{NS_CP}}}lastPrinted")
        if el_printed is not None:
            el_printed.text = _format_w3cdtf_utc(target.modified)

        return etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )

    def _update_core_registration(
        self,
        zin: zipfile.ZipFile,
        names: list[str],
        modified_entries: dict[str, bytes],
    ) -> None:
        """If docProps/core.xml was newly created, register it in [Content_Types].xml and _rels/.rels."""
        parser = make_safe_xml_parser(recover=True)
        ct_name = _find_entry_ci(names, "[content_types].xml")
        if ct_name is not None:
            ct_raw = zin.read(ct_name)
            ct_root = etree.fromstring(ct_raw, parser=parser) if ct_raw.strip() else None
            if ct_root is not None:
                ns = ct_root.nsmap.get(
                    None, "http://schemas.openxmlformats.org/package/2006/content-types"
                )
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
                    modified_entries[ct_name] = etree.tostring(
                        ct_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )

        rels_name = _find_entry_ci(names, "_rels/.rels")
        if rels_name is not None:
            rels_raw = zin.read(rels_name)
            rels_root = etree.fromstring(rels_raw, parser=parser) if rels_raw.strip() else None
            if rels_root is not None:
                ns = rels_root.nsmap.get(
                    None, "http://schemas.openxmlformats.org/package/2006/relationships"
                )
                core_rel_type = (
                    "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
                )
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
                    modified_entries[rels_name] = etree.tostring(
                        rels_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )

    def _shift_revisions_xml(
        self, xml_bytes: bytes, target: TimestampSet, rule: Optional[TimeRule]
    ) -> bytes:
        if not xml_bytes.strip():
            return xml_bytes
        parser = make_safe_xml_parser(recover=True)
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
        tmp_path = make_sibling_tmp_path(path)

        try:
            with zipfile.ZipFile(path, "r") as zin:
                orig_infos = zin.infolist()
                names = [zi.filename for zi in orig_infos]
                if _has_ooxml_signature(names):
                    raise ValueError("检测到 Office 数字签名，为避免签名失效已跳过内部修改")

                modified_entries: dict[str, bytes] = {}

                core_name = _find_entry_ci(names, "docprops/core.xml")
                core_existed = core_name is not None
                target_core_name = core_name if core_name is not None else "docProps/core.xml"
                orig_core_bytes = zin.read(core_name) if core_name is not None else None
                modified_entries[target_core_name] = self._update_core_xml(
                    orig_core_bytes, target
                )
                if not core_existed:
                    self._update_core_registration(zin, names, modified_entries)
                updated_layers.append("Office 元数据 (core.xml)")

                if options.shift_office_revisions:
                    rev_updated = False
                    for fname in names:
                        if _is_revision_xml(fname):
                            orig_xml = zin.read(fname)
                            new_xml = self._shift_revisions_xml(orig_xml, target, rule)
                            if new_xml != orig_xml:
                                modified_entries[fname] = new_xml
                                rev_updated = True
                    if rev_updated:
                        updated_layers.append("Office 批注/修订日期")

                ntfs_extra = build_ntfs_extra(target)
                dos_dt = dt_to_dos_tuple(target.modified)

                with zipfile.ZipFile(tmp_path, "w", allowZip64=True) as zout:
                    zout.comment = zin.comment
                    seen_names: set[str] = set()
                    for orig_zi in orig_infos:
                        name = orig_zi.filename
                        seen_names.add(name)
                        new_zi = zipfile.ZipInfo(name)
                        new_zi.compress_type = orig_zi.compress_type
                        new_zi.external_attr = orig_zi.external_attr
                        new_zi.internal_attr = orig_zi.internal_attr
                        new_zi.create_system = orig_zi.create_system
                        new_zi.create_version = orig_zi.create_version
                        new_zi.extract_version = orig_zi.extract_version
                        new_zi.comment = orig_zi.comment
                        if options.rewrite_ooxml_zip_times:
                            new_zi.date_time = dos_dt
                            new_zi.extra = (
                                strip_zip_extra_ids(orig_zi.extra, ZIP_TIME_AND_Z64_EXTRA_IDS)
                                + ntfs_extra
                            )
                        else:
                            new_zi.date_time = orig_zi.date_time
                            # Still strip stale 0x0001 ZIP64 extra field so repacked ZIP stays valid
                            new_zi.extra = strip_zip_extra_ids(orig_zi.extra, {ZIP_EXTRA_ZIP64})

                        if name in modified_entries:
                            zout.writestr(new_zi, modified_entries[name])
                        elif orig_zi.is_dir():
                            zout.writestr(new_zi, b"")
                        else:
                            with zin.open(orig_zi, "r") as src_f, zout.open(
                                new_zi,
                                "w",
                                force_zip64=orig_zi.file_size >= zipfile.ZIP64_LIMIT,
                            ) as dst_f:
                                shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)

                    if not core_existed and target_core_name not in seen_names:
                        new_zi = zipfile.ZipInfo(target_core_name, date_time=dos_dt)
                        new_zi.compress_type = zipfile.ZIP_DEFLATED
                        if options.rewrite_ooxml_zip_times:
                            new_zi.extra = ntfs_extra
                        zout.writestr(new_zi, modified_entries[target_core_name])

                if options.rewrite_ooxml_zip_times:
                    updated_layers.append("OOXML 内部 ZIP 条目时间")

            safe_atomic_replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp OOXML %s: %s", tmp_path, exc)

        return updated_layers
