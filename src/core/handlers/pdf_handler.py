"""Handler for PDF documents (/Info, XMP metadata, XMP history, and incremental revisions)."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pikepdf
from dateutil import parser as dt_parser
from lxml import etree

from src.core.handlers.base import MetadataHandler
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
    get_local_tz,
)

NS_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
NS_XMP = "http://ns.adobe.com/xap/1.0/"
NS_PDF = "http://ns.adobe.com/pdf/1.3/"
NS_PHOTOSHOP = "http://ns.adobe.com/photoshop/1.0/"
NS_XMPMM = "http://ns.adobe.com/xap/1.0/mm/"
NS_STEVT = "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#"
NS_DC = "http://purl.org/dc/elements/1.1/"

_PDF_DATE_RE = re.compile(
    r"^(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?(Z|[+-]\d{2}'?\d{2}'?)?"
)
_RAW_INFO_DATE_RE = re.compile(rb"/(CreationDate|ModDate)\s*\(([^)]{1,64})\)")


def parse_pdf_date(raw: str) -> Optional[datetime]:
    """Parse PDF date format D:YYYYMMDDHHmmSS+HH'mm' into a local datetime."""
    txt = (raw or "").strip()
    if not txt:
        return None
    m = _PDF_DATE_RE.match(txt)
    if not m:
        try:
            return ensure_local_dt(dt_parser.isoparse(txt))
        except Exception:
            return None
    year = int(m.group(1))
    month = int(m.group(2) or 1)
    day = int(m.group(3) or 1)
    hour = int(m.group(4) or 0)
    minute = int(m.group(5) or 0)
    second = int(m.group(6) or 0)
    tz_part = m.group(7)

    tzinfo = get_local_tz()
    if tz_part:
        if tz_part == "Z":
            tzinfo = timezone.utc
        else:
            cleaned = tz_part.replace("'", "")
            sign = 1 if cleaned[0] == "+" else -1
            digits = cleaned[1:]
            th = int(digits[:2]) if len(digits) >= 2 else 0
            tm = int(digits[2:4]) if len(digits) >= 4 else 0
            tzinfo = timezone(timedelta(hours=sign * th, minutes=sign * tm))
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=tzinfo)
        return ensure_local_dt(dt)
    except ValueError:
        return None


def format_pdf_date(dt: datetime) -> str:
    """Format a datetime into standard PDF date D:YYYYMMDDHHmmSS+HH'mm'."""
    local_dt = ensure_local_dt(dt)
    offset = local_dt.utcoffset() or timedelta(0)
    total_mins = int(offset.total_seconds() // 60)
    sign = "+" if total_mins >= 0 else "-"
    abs_mins = abs(total_mins)
    oh, om = divmod(abs_mins, 60)
    return "D:" + local_dt.strftime("%Y%m%d%H%M%S") + f"{sign}{oh:02d}'{om:02d}'"


def format_xmp_iso(dt: datetime) -> str:
    """Format a datetime into ISO-8601 with colon timezone offset for XMP."""
    local_dt = ensure_local_dt(dt)
    s = local_dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    if len(s) >= 5 and s[-5] in ("+", "-"):
        return s[:-2] + ":" + s[-2:]
    return s


def _parse_xmp_iso(raw: str) -> Optional[datetime]:
    txt = (raw or "").strip()
    if not txt:
        return None
    try:
        dt = dt_parser.isoparse(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=get_local_tz())
        return ensure_local_dt(dt)
    except Exception:
        return None


def update_xmp_packet_bytes(
    raw_xmp: Optional[bytes],
    target: TimestampSet,
    clean_history: bool = True,
    preserve_producer: Optional[str] = None,
    preserve_creator_tool: Optional[str] = None,
) -> bytes:
    """Update date fields (both elements and attributes) in an XMP packet and optionally strip history."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    xmp_c = format_xmp_iso(target.created)
    xmp_m = format_xmp_iso(target.modified)

    if raw_xmp and raw_xmp.strip():
        root = etree.fromstring(raw_xmp, parser=parser)
    else:
        root = None

    if root is None:
        rdf_ns = {"rdf": NS_RDF, "xmp": NS_XMP, "pdf": NS_PDF}
        xmpmeta = etree.Element("{adobe:ns:meta/}xmpmeta", nsmap={"x": "adobe:ns:meta/"})
        rdf_el = etree.SubElement(xmpmeta, f"{{{NS_RDF}}}RDF", nsmap=rdf_ns)
        desc = etree.SubElement(rdf_el, f"{{{NS_RDF}}}Description")
        desc.set(f"{{{NS_RDF}}}about", "")
        el_c = etree.SubElement(desc, f"{{{NS_XMP}}}CreateDate")
        el_c.text = xmp_c
        el_m = etree.SubElement(desc, f"{{{NS_XMP}}}ModifyDate")
        el_m.text = xmp_m
        el_md = etree.SubElement(desc, f"{{{NS_XMP}}}MetadataDate")
        el_md.text = xmp_m
        if preserve_producer:
            el_p = etree.SubElement(desc, f"{{{NS_PDF}}}Producer")
            el_p.text = preserve_producer
        if preserve_creator_tool:
            el_ct = etree.SubElement(desc, f"{{{NS_XMP}}}CreatorTool")
            el_ct.text = preserve_creator_tool
        xml_body = etree.tostring(xmpmeta, encoding="UTF-8").decode("utf-8")
        return (
            '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
            + xml_body
            + '\n<?xpacket end="w"?>'
        ).encode("utf-8")

    # Locate rdf:RDF -> rdf:Description
    descs = root.findall(f".//{{{NS_RDF}}}Description")
    if not descs:
        rdf_el = root.find(f".//{{{NS_RDF}}}RDF")
        if rdf_el is None:
            rdf_el = etree.SubElement(root, f"{{{NS_RDF}}}RDF")
        desc = etree.SubElement(rdf_el, f"{{{NS_RDF}}}Description")
        desc.set(f"{{{NS_RDF}}}about", "")
        descs = [desc]

    # Map of (namespace, localname) -> new_value
    replacements = {
        (NS_XMP, "CreateDate"): xmp_c,
        (NS_XMP, "ModifyDate"): xmp_m,
        (NS_XMP, "MetadataDate"): xmp_m,
        (NS_PDF, "CreationDate"): xmp_c,
        (NS_PHOTOSHOP, "DateCreated"): xmp_c,
    }

    found_keys: set[tuple[str, str]] = set()
    for desc in descs:
        # Update attributes on rdf:Description if present
        for (ns, tag), val in replacements.items():
            qname = f"{{{ns}}}{tag}"
            if qname in desc.attrib:
                desc.attrib[qname] = val
                found_keys.add((ns, tag))

        # Update child elements
        for (ns, tag), val in replacements.items():
            qname = f"{{{ns}}}{tag}"
            for el in desc.findall(qname):
                el.text = val
                found_keys.add((ns, tag))

        if clean_history:
            hist_attr = f"{{{NS_XMPMM}}}History"
            if hist_attr in desc.attrib:
                del desc.attrib[hist_attr]
            for hist_el in list(desc.findall(f"{{{NS_XMPMM}}}History")):
                desc.remove(hist_el)

    # Ensure primary xmp:CreateDate / ModifyDate / MetadataDate exist on first rdf:Description
    primary_desc = descs[0]
    for ns, tag in (
        (NS_XMP, "CreateDate"),
        (NS_XMP, "ModifyDate"),
        (NS_XMP, "MetadataDate"),
    ):
        if (ns, tag) not in found_keys:
            el = etree.SubElement(primary_desc, f"{{{ns}}}{tag}")
            el.text = replacements[(ns, tag)]

    # Preserve original Producer / CreatorTool if provided
    if preserve_producer is not None:
        prod_q = f"{{{NS_PDF}}}Producer"
        updated = False
        for desc in descs:
            if prod_q in desc.attrib:
                desc.attrib[prod_q] = preserve_producer
                updated = True
            for el in desc.findall(prod_q):
                el.text = preserve_producer
                updated = True
        if not updated:
            el = etree.SubElement(primary_desc, prod_q)
            el.text = preserve_producer

    if preserve_creator_tool is not None:
        ct_q = f"{{{NS_XMP}}}CreatorTool"
        for desc in descs:
            if ct_q in desc.attrib:
                desc.attrib[ct_q] = preserve_creator_tool
            for el in desc.findall(ct_q):
                el.text = preserve_creator_tool

    # Strip processing instructions from inner tree and re-wrap in clean xpacket
    xml_body = etree.tostring(root, encoding="UTF-8").decode("utf-8")
    if "<?xpacket" in xml_body:
        return xml_body.encode("utf-8")
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        + xml_body
        + '\n<?xpacket end="w"?>'
    ).encode("utf-8")


class PDFHandler(MetadataHandler):
    """Inspect and modify PDF /Info, XMP packet, and strip incremental history revisions."""

    format_name = "PDF 文档"

    def can_handle(self, path: Path, magic: bytes) -> bool:
        return magic.startswith(b"%PDF-") or path.suffix.lower() == ".pdf"

    def inspect(
        self, path: Path
    ) -> tuple[Optional[datetime], Optional[datetime], list[TraceFinding], int]:
        findings: list[TraceFinding] = []
        internal_created: Optional[datetime] = None
        internal_modified: Optional[datetime] = None
        revision_count = 0

        raw_bytes = path.read_bytes()
        eof_count = raw_bytes.count(b"%%EOF")
        if eof_count > 1:
            findings.append(
                TraceFinding(
                    layer="PDF 增量修订历史",
                    field="%%EOF 版本数量",
                    raw_value=f"检测到 {eof_count} 个增量修订版本（可能残留旧版日期）",
                    parsed_dt=None,
                )
            )
        for m in _RAW_INFO_DATE_RE.finditer(raw_bytes):
            key = m.group(1).decode("latin1", errors="replace")
            val = m.group(2).decode("latin1", errors="replace")
            parsed = parse_pdf_date(val)
            findings.append(
                TraceFinding(
                    layer="PDF 原始字节扫描",
                    field=f"/{key}",
                    raw_value=val,
                    parsed_dt=parsed,
                )
            )

        with pikepdf.open(path) as pdf:
            docinfo = pdf.docinfo
            if "/CreationDate" in docinfo:
                raw_c = str(docinfo["/CreationDate"])
                internal_created = parse_pdf_date(raw_c)
                findings.append(
                    TraceFinding(
                        layer="PDF /Info 字典",
                        field="/CreationDate",
                        raw_value=raw_c,
                        parsed_dt=internal_created,
                    )
                )
            if "/ModDate" in docinfo:
                raw_m = str(docinfo["/ModDate"])
                internal_modified = parse_pdf_date(raw_m)
                findings.append(
                    TraceFinding(
                        layer="PDF /Info 字典",
                        field="/ModDate",
                        raw_value=raw_m,
                        parsed_dt=internal_modified,
                    )
                )

            if "/Metadata" in pdf.Root:
                try:
                    xmp_bytes = bytes(pdf.Root.Metadata.read_bytes())
                    parser = etree.XMLParser(
                        resolve_entities=False, no_network=True, recover=True
                    )
                    xroot = etree.fromstring(xmp_bytes, parser=parser)
                    if xroot is not None:
                        tag_checks = [
                            (NS_XMP, "CreateDate", "xmp:CreateDate"),
                            (NS_XMP, "ModifyDate", "xmp:ModifyDate"),
                            (NS_XMP, "MetadataDate", "xmp:MetadataDate"),
                            (NS_PDF, "CreationDate", "pdf:CreationDate"),
                            (NS_PHOTOSHOP, "DateCreated", "photoshop:DateCreated"),
                        ]
                        for desc in xroot.findall(f".//{{{NS_RDF}}}Description"):
                            for ns, tag, label in tag_checks:
                                qn = f"{{{ns}}}{tag}"
                                if qn in desc.attrib and desc.attrib[qn].strip():
                                    raw_v = desc.attrib[qn].strip()
                                    dt_v = _parse_xmp_iso(raw_v)
                                    if label == "xmp:CreateDate" and internal_created is None:
                                        internal_created = dt_v
                                    if label == "xmp:ModifyDate" and internal_modified is None:
                                        internal_modified = dt_v
                                    findings.append(
                                        TraceFinding(
                                            layer="PDF XMP 元数据",
                                            field=label,
                                            raw_value=raw_v,
                                            parsed_dt=dt_v,
                                        )
                                    )
                                for el in desc.findall(qn):
                                    if (el.text or "").strip():
                                        raw_v = el.text.strip()
                                        dt_v = _parse_xmp_iso(raw_v)
                                        if label == "xmp:CreateDate" and internal_created is None:
                                            internal_created = dt_v
                                        if label == "xmp:ModifyDate" and internal_modified is None:
                                            internal_modified = dt_v
                                        findings.append(
                                            TraceFinding(
                                                layer="PDF XMP 元数据",
                                                field=label,
                                                raw_value=raw_v,
                                                parsed_dt=dt_v,
                                            )
                                        )

                        # Inspect xmpMM:History stEvt:when entries
                        for ev_el in xroot.iter(f"{{{NS_STEVT}}}when"):
                            if (ev_el.text or "").strip():
                                revision_count += 1
                                raw_v = ev_el.text.strip()
                                findings.append(
                                    TraceFinding(
                                        layer="PDF XMP 历史记录",
                                        field="xmpMM:History/stEvt:when",
                                        raw_value=raw_v,
                                        parsed_dt=_parse_xmp_iso(raw_v),
                                    )
                                )
                        for el in xroot.iter():
                            when_attr = f"{{{NS_STEVT}}}when"
                            if when_attr in el.attrib:
                                revision_count += 1
                                raw_v = el.attrib[when_attr].strip()
                                findings.append(
                                    TraceFinding(
                                        layer="PDF XMP 历史记录",
                                        field="xmpMM:History/@stEvt:when",
                                        raw_value=raw_v,
                                        parsed_dt=_parse_xmp_iso(raw_v),
                                    )
                                )
                except Exception:
                    pass

        return (internal_created, internal_modified, findings, revision_count)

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
            with pikepdf.open(path) as pdf:
                orig_producer = (
                    str(pdf.docinfo["/Producer"]) if "/Producer" in pdf.docinfo else None
                )
                orig_creator = (
                    str(pdf.docinfo["/Creator"]) if "/Creator" in pdf.docinfo else None
                )

                pdf.docinfo["/CreationDate"] = format_pdf_date(target.created)
                pdf.docinfo["/ModDate"] = format_pdf_date(target.modified)
                if orig_producer is not None:
                    pdf.docinfo["/Producer"] = orig_producer
                if orig_creator is not None:
                    pdf.docinfo["/Creator"] = orig_creator
                updated_layers.append("PDF /Info 字典")

                raw_xmp: Optional[bytes] = None
                if "/Metadata" in pdf.Root:
                    try:
                        raw_xmp = bytes(pdf.Root.Metadata.read_bytes())
                    except Exception:
                        raw_xmp = None

                new_xmp = update_xmp_packet_bytes(
                    raw_xmp,
                    target=target,
                    clean_history=options.clean_pdf_history,
                    preserve_producer=orig_producer,
                    preserve_creator_tool=orig_creator,
                )
                meta_stream = pikepdf.Stream(pdf, new_xmp)
                meta_stream["/Type"] = pikepdf.Name("/Metadata")
                meta_stream["/Subtype"] = pikepdf.Name("/XML")
                pdf.Root.Metadata = meta_stream
                updated_layers.append("PDF XMP 元数据")
                if options.clean_pdf_history:
                    updated_layers.append("清除 PDF 增量旧版与 XMP 历史")

                # Re-assert Producer right before saving
                if orig_producer is not None:
                    pdf.docinfo["/Producer"] = orig_producer

                pdf.save(tmp_path, linearize=False)

            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return updated_layers
