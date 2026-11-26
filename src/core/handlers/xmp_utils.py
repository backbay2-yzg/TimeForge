"""Shared lightweight XMP metadata helpers (decoupled from pikepdf/Pillow)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from lxml import etree

from src.core.models import TimestampSet, ensure_local_dt, get_local_tz

logger = logging.getLogger(__name__)

NS_X = "adobe:ns:meta/"
NS_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
NS_XMP = "http://ns.adobe.com/xap/1.0/"
NS_PDF = "http://ns.adobe.com/pdf/1.3/"
NS_PHOTOSHOP = "http://ns.adobe.com/photoshop/1.0/"
NS_XMPMM = "http://ns.adobe.com/xap/1.0/mm/"
NS_STEVT = "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_EXIF_XMP = "http://ns.adobe.com/exif/1.0/"
NS_TIFF_XMP = "http://ns.adobe.com/tiff/1.0/"
NS_IPTC_CORE = "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/"

_CANONICAL_PREFIXES: dict[str, str] = {
    NS_X: "x",
    NS_RDF: "rdf",
    NS_XMP: "xmp",
    NS_PDF: "pdf",
    NS_PHOTOSHOP: "photoshop",
    NS_XMPMM: "xmpMM",
    NS_STEVT: "stEvt",
    NS_DC: "dc",
    NS_EXIF_XMP: "exif",
    NS_TIFF_XMP: "tiff",
    NS_IPTC_CORE: "Iptc4xmpCore",
}


def make_safe_xml_parser(recover: bool = True) -> etree.XMLParser:
    """Create a hardened lxml XMLParser resistant to XXE, DTD loading, and huge trees."""
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        recover=recover,
    )


def format_xmp_iso(dt: datetime) -> str:
    """Format a datetime into ISO-8601 with colon timezone offset for XMP."""
    local_dt = ensure_local_dt(dt)
    s = local_dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    if len(s) >= 5 and s[-5] in ("+", "-"):
        return s[:-2] + ":" + s[-2:]
    return s


def parse_xmp_iso(raw: str) -> Optional[datetime]:
    """Parse an ISO-8601 XMP timestamp into a local timezone-aware datetime."""
    txt = (raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=get_local_tz())
        return ensure_local_dt(dt)
    except ValueError:
        pass
    try:
        from dateutil import parser as dt_parser

        dt = dt_parser.isoparse(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=get_local_tz())
        return ensure_local_dt(dt)
    except Exception:
        return None


def _subelement_with_ns(parent: etree._Element, ns: str, tag: str) -> etree._Element:
    """Create a child element ensuring a clean canonical prefix (never ns0:) if ns is unbound."""
    in_scope_uris = set((parent.nsmap or {}).values())
    if ns not in in_scope_uris and ns in _CANONICAL_PREFIXES:
        prefix = _CANONICAL_PREFIXES[ns]
        return etree.SubElement(parent, f"{{{ns}}}{tag}", nsmap={prefix: ns})
    return etree.SubElement(parent, f"{{{ns}}}{tag}")


def update_xmp_packet_bytes(
    raw_xmp: Optional[bytes],
    target: TimestampSet,
    clean_history: bool = True,
    preserve_producer: Optional[str] = None,
    preserve_creator_tool: Optional[str] = None,
    extra_replacements: Optional[dict[tuple[str, str], str]] = None,
) -> bytes:
    """Update date fields (elements & attributes) in an XMP packet and optionally strip history."""
    parser = make_safe_xml_parser(recover=True)
    xmp_c = format_xmp_iso(target.created)
    xmp_m = format_xmp_iso(target.modified)

    if raw_xmp and raw_xmp.strip():
        root = etree.fromstring(raw_xmp, parser=parser)
    else:
        root = None

    if root is None:
        rdf_ns = {"rdf": NS_RDF, "xmp": NS_XMP, "pdf": NS_PDF}
        xmpmeta = etree.Element(f"{{{NS_X}}}xmpmeta", nsmap={"x": NS_X})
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
            rdf_el = _subelement_with_ns(root, NS_RDF, "RDF")
        desc = _subelement_with_ns(rdf_el, NS_RDF, "Description")
        desc.set(f"{{{NS_RDF}}}about", "")
        descs = [desc]

    # Map of (namespace, localname) -> new_value (updated only when already present,
    # except primary xmp:CreateDate/ModifyDate/MetadataDate which are ensured below)
    replacements: dict[tuple[str, str], str] = {
        (NS_XMP, "CreateDate"): xmp_c,
        (NS_XMP, "ModifyDate"): xmp_m,
        (NS_XMP, "MetadataDate"): xmp_m,
        (NS_PDF, "CreationDate"): xmp_c,
        (NS_PHOTOSHOP, "DateCreated"): xmp_c,
        (NS_TIFF_XMP, "DateTime"): xmp_m,
        (NS_EXIF_XMP, "DateTimeOriginal"): xmp_c,
        (NS_EXIF_XMP, "DateTimeDigitized"): xmp_c,
        (NS_IPTC_CORE, "DateCreated"): xmp_c,
    }
    if extra_replacements:
        replacements.update(extra_replacements)

    dc_date_q = f"{{{NS_DC}}}date"
    rdf_li_q = f"{{{NS_RDF}}}li"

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

        # Update dc:date (either attribute, direct text, or rdf:Seq/rdf:Bag/rdf:Alt -> rdf:li)
        if dc_date_q in desc.attrib and desc.attrib[dc_date_q].strip():
            desc.attrib[dc_date_q] = xmp_c
        for dc_el in desc.findall(dc_date_q):
            li_nodes = dc_el.findall(f".//{rdf_li_q}")
            if li_nodes:
                for li in li_nodes:
                    if (li.text or "").strip():
                        li.text = xmp_c
            elif (dc_el.text or "").strip():
                dc_el.text = xmp_c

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
            el = _subelement_with_ns(primary_desc, ns, tag)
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
            el = _subelement_with_ns(primary_desc, NS_PDF, "Producer")
            el.text = preserve_producer

    if preserve_creator_tool is not None:
        ct_q = f"{{{NS_XMP}}}CreatorTool"
        for desc in descs:
            if ct_q in desc.attrib:
                desc.attrib[ct_q] = preserve_creator_tool
            for el in desc.findall(ct_q):
                el.text = preserve_creator_tool

    xml_body = etree.tostring(root, encoding="UTF-8").decode("utf-8")
    if xml_body.lstrip().startswith("<?xpacket"):
        return xml_body.encode("utf-8")
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        + xml_body
        + '\n<?xpacket end="w"?>'
    ).encode("utf-8")
