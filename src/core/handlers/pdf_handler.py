"""Handler for PDF documents (/Info, XMP metadata, XMP history, and incremental revisions)."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pikepdf
from lxml import etree

from src.core.handlers.base import (
    MetadataHandler,
    make_sibling_tmp_path,
    safe_atomic_replace,
)
from src.core.handlers.xmp_utils import (
    NS_DC,
    NS_PDF,
    NS_PHOTOSHOP,
    NS_RDF,
    NS_STEVT,
    NS_XMP,
    NS_XMPMM,
    format_xmp_iso,
    make_safe_xml_parser,
    parse_xmp_iso,
    update_xmp_packet_bytes,
)
from src.core.models import (
    ProcessOptions,
    TimeRule,
    TimestampSet,
    TraceFinding,
    ensure_local_dt,
    get_local_tz,
)

logger = logging.getLogger(__name__)

# Re-export XMP constants/helpers for backward compatibility
__all__ = [
    "NS_RDF",
    "NS_XMP",
    "NS_PDF",
    "NS_PHOTOSHOP",
    "NS_XMPMM",
    "NS_STEVT",
    "NS_DC",
    "parse_pdf_date",
    "format_pdf_date",
    "format_xmp_iso",
    "update_xmp_packet_bytes",
    "PDFHandler",
]

_PDF_DATE_RE = re.compile(
    r"^(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?(Z|[+-]\d{2}(?:'?\d{2}'?|'?))?$"
)
_RAW_INFO_DATE_RE = re.compile(rb"/(CreationDate|ModDate)\s*\(([^)]{1,64})\)")
_MAX_FULL_RAW_SCAN_BYTES = 20 * 1024 * 1024  # 20 MB threshold for full raw-byte scan
_LARGE_PDF_EDGE_BYTES = 2 * 1024 * 1024      # 2 MB head + 2 MB tail scan for giant PDFs


def _scan_raw_pdf_bytes(path: Path) -> tuple[int, list[tuple[str, str]]]:
    """Scan PDF raw bytes for %%EOF count and /CreationDate|/ModDate without OOM on huge PDFs."""
    file_size = path.stat().st_size
    if file_size <= _MAX_FULL_RAW_SCAN_BYTES:
        raw_bytes = path.read_bytes()
        eof_count = raw_bytes.count(b"%%EOF")
        matches = [
            (
                m.group(1).decode("latin1", errors="replace"),
                m.group(2).decode("latin1", errors="replace"),
            )
            for m in _RAW_INFO_DATE_RE.finditer(raw_bytes)
        ]
        return eof_count, matches

    logger.info(
        "Large PDF (%d bytes > %d): scanning bounded head/tail chunks instead of full RAM read",
        file_size,
        _MAX_FULL_RAW_SCAN_BYTES,
    )
    with open(path, "rb") as fh:
        head = fh.read(_LARGE_PDF_EDGE_BYTES)
        fh.seek(max(0, file_size - _LARGE_PDF_EDGE_BYTES))
        tail = fh.read(_LARGE_PDF_EDGE_BYTES)

    eof_count = head.count(b"%%EOF") + tail.count(b"%%EOF")
    seen: set[tuple[str, str]] = set()
    matches: list[tuple[str, str]] = []
    for chunk in (head, tail):
        for m in _RAW_INFO_DATE_RE.finditer(chunk):
            pair = (
                m.group(1).decode("latin1", errors="replace"),
                m.group(2).decode("latin1", errors="replace"),
            )
            if pair not in seen:
                seen.add(pair)
                matches.append(pair)
    return eof_count, matches


def parse_pdf_date(raw: str) -> Optional[datetime]:
    """Parse PDF date format D:YYYYMMDDHHmmSS+HH'mm' (or ISO fallback) into a local datetime."""
    txt = (raw or "").strip()
    if not txt:
        return None
    m = _PDF_DATE_RE.match(txt)
    if not m:
        return parse_xmp_iso(txt)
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


def _is_sig_dict(obj: object) -> bool:
    if not isinstance(obj, pikepdf.Dictionary):
        return False
    if "/ByteRange" in obj:
        return True
    sig_type = obj.get("/Type")
    if sig_type == pikepdf.Name("/Sig"):
        return True
    return False


def _field_has_signature(field: object, visited: set[tuple[int, int]]) -> bool:
    if not isinstance(field, pikepdf.Dictionary):
        return False
    objgen = getattr(field, "objgen", (0, 0))
    if objgen != (0, 0):
        if objgen in visited:
            return False
        visited.add(objgen)

    v = field.get("/V")
    if v is not None and _is_sig_dict(v):
        return True
    if field.get("/FT") == pikepdf.Name("/Sig") and v is not None:
        return True

    kids = field.get("/Kids")
    if isinstance(kids, pikepdf.Array):
        for kid in kids:
            if _field_has_signature(kid, visited):
                return True
    return False


def _has_pdf_digital_signature(pdf: pikepdf.Pdf) -> bool:
    """Detect whether a PDF contains digital signatures (/Perms, /AcroForm /Sig, /ByteRange)."""
    try:
        perms = pdf.Root.get("/Perms")
        if isinstance(perms, pikepdf.Dictionary):
            if any(k in perms for k in ("/DocMDP", "/UR", "/UR3")):
                return True

        visited: set[tuple[int, int]] = set()
        acroform = pdf.Root.get("/AcroForm")
        if isinstance(acroform, pikepdf.Dictionary):
            fields = acroform.get("/Fields")
            if isinstance(fields, pikepdf.Array):
                for fld in fields:
                    if _field_has_signature(fld, visited):
                        return True

        for page in pdf.pages:
            annots = page.obj.get("/Annots")
            if isinstance(annots, pikepdf.Array):
                for annot in annots:
                    if _field_has_signature(annot, visited):
                        return True
    except Exception as exc:
        logger.debug("Error while checking PDF digital signatures: %s", exc)
    return False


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

        eof_count, raw_date_matches = _scan_raw_pdf_bytes(path)
        if eof_count > 1:
            findings.append(
                TraceFinding(
                    layer="PDF 增量修订历史",
                    field="%%EOF 版本数量",
                    raw_value=f"检测到 {eof_count} 个增量修订版本（可能残留旧版日期）",
                    parsed_dt=None,
                )
            )
        for key, val in raw_date_matches:
            parsed = parse_pdf_date(val)
            findings.append(
                TraceFinding(
                    layer="PDF 原始字节扫描",
                    field=f"/{key}",
                    raw_value=val,
                    parsed_dt=parsed,
                )
            )

        try:
            pdf_ctx = pikepdf.open(path)
        except pikepdf.PasswordError as exc:
            raise ValueError("PDF 文件已加密或受密码保护，无法读取内部元数据") from exc

        with pdf_ctx as pdf:
            if _has_pdf_digital_signature(pdf):
                findings.append(
                    TraceFinding(
                        layer="PDF 数字签名",
                        field="数字签名保护",
                        raw_value="检测到 PDF 数字签名（如电子发票/电子合同），为防止签名失效将拒绝修改内部元数据",
                        parsed_dt=None,
                        severity="warning",
                        editable=False,
                    )
                )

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
                    parser = make_safe_xml_parser(recover=True)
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
                                    dt_v = parse_xmp_iso(raw_v)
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
                                        dt_v = parse_xmp_iso(raw_v)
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
                                        parsed_dt=parse_xmp_iso(raw_v),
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
                                        parsed_dt=parse_xmp_iso(raw_v),
                                    )
                                )
                except Exception as exc:
                    logger.warning("Failed to inspect XMP metadata in PDF %s: %s", path, exc)

        return (internal_created, internal_modified, findings, revision_count)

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
            try:
                pdf_ctx = pikepdf.open(path)
            except pikepdf.PasswordError as exc:
                raise ValueError("PDF 文件已加密或受密码保护，无法修改内部元数据") from exc

            with pdf_ctx as pdf:
                if _has_pdf_digital_signature(pdf):
                    raise ValueError(
                        "检测到 PDF 数字签名（如电子发票/电子合同），为避免签名失效已跳过内部修改"
                    )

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

                xmp_readable = True
                raw_xmp: Optional[bytes] = None
                if "/Metadata" in pdf.Root:
                    try:
                        raw_xmp = bytes(pdf.Root.Metadata.read_bytes())
                    except Exception as exc:
                        # Preserve existing XMP stream untouched rather than wiping it
                        xmp_readable = False
                        logger.warning(
                            "Could not read existing PDF XMP stream on %s; keeping original stream to prevent metadata loss: %s",
                            path,
                            exc,
                        )

                if xmp_readable:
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

            safe_atomic_replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    logger.debug("Failed to clean temp PDF %s: %s", tmp_path, exc)

        return updated_layers
