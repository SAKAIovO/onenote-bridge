"""Build additive OneNote 2013 page changes from plain text."""
import re
from datetime import UTC, datetime
from html import escape
from math import isfinite
from xml.etree import ElementTree as ET

from ..models import Q
from .onenote_xml import inline


def identifier(value: str, field: str) -> str:
    # OneNote IDs are opaque and can contain several braced components.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9{}_.:-]{1,1024}", value):
        raise ValueError(f"Invalid {field}. Use the ID returned by OneNote.")
    return value


def plain_text(value: str, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{field} must contain 1 to {maximum} characters and some visible text.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value):
        raise ValueError(f"{field} contains characters forbidden in XML.")
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    if len(text) > maximum:
        raise ValueError(f"{field} exceeds {maximum} characters after tab expansion.")
    return text


def page_root(xml: str, page_id: str) -> ET.Element:
    try:
        page = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("Invalid OneNote page XML.") from exc
    if page.tag != Q + "Page" or page.get("ID") != page_id:
        raise ValueError("Unexpected OneNote page identity or schema.")
    try:
        stamp = datetime.fromisoformat(page.get("lastModifiedTime", ""))
        if stamp.tzinfo is None or stamp <= datetime(1899, 12, 30, tzinfo=UTC):
            raise ValueError
    except ValueError:
        raise ValueError("Missing or invalid OneNote modification time.") from None
    return page


def change_xml(page_id: str, body: str, title: str | None, original: ET.Element | None) -> str:
    page = ET.Element(Q + "Page", ID=page_id)
    if title is not None:
        heading = ET.SubElement(ET.SubElement(page, Q + "Title"), Q + "OE")
        ET.SubElement(heading, Q + "T").text = escape(title)
    bottom = 80.0
    if original is not None:
        for obj in original:
            pos, size = obj.find(Q + "Position"), obj.find(Q + "Size")
            if pos is not None:
                try:
                    edge = float(pos.attrib["y"]) + (float(size.attrib["height"]) if size is not None else 0)
                    if not isfinite(edge):
                        raise ValueError
                except (KeyError, ValueError):
                    raise ValueError("Cannot build change XML with invalid page geometry.") from None
                bottom = max(bottom, edge)
    outline = ET.SubElement(page, Q + "Outline")
    ET.SubElement(outline, Q + "Position", x="36", y=f"{bottom + 24:.2f}")
    children = ET.SubElement(outline, Q + "OEChildren")
    for line in body.split("\n"):
        oe = ET.SubElement(children, Q + "OE")
        ET.SubElement(oe, Q + "T").text = escape(line)
    return ET.tostring(page, encoding="unicode")


def outline_text(outline: ET.Element) -> str:
    return "\n".join("".join(inline(t.text or "").plain)
                     for t in outline.findall(f"{Q}OEChildren/{Q}OE/{Q}T"))
