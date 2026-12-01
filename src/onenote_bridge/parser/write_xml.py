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


class PageIdentityError(ValueError):
    """The response identifies a different page or schema."""


def page_root(xml: str, page_id: str) -> ET.Element:
    try:
        page = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("Invalid OneNote page XML.") from exc
    if page.tag != Q + "Page" or page.get("ID") != page_id:
        raise PageIdentityError("Unexpected OneNote page identity or schema.")
    try:
        stamp = datetime.fromisoformat(page.get("lastModifiedTime", ""))
        if stamp.tzinfo is None or stamp <= datetime(1899, 12, 30, tzinfo=UTC):
            raise ValueError
    except ValueError:
        raise ValueError("Missing or invalid OneNote modification time.") from None
    return page


def same_body(before: ET.Element, after: ET.Element, *, creating: bool) -> bool:
    """Compare the existing body independently of edits to the page heading."""
    ignored = {"name", "lastModifiedTime"}
    if creating and "lang" not in before.attrib:
        ignored.add("lang")  # Office initializes the language on the first edit.
    office_styles_and_title = {Q + tag for tag in ("Title", "QuickStyleDef", "TagDef")}

    def snapshot(page):
        attrs = {k: v for k, v in page.attrib.items() if k not in ignored}
        objects = [ET.tostring(obj) for obj in page if obj.tag not in office_styles_and_title]
        return attrs, objects

    return snapshot(before) == snapshot(after)


def change_xml(page_id: str, body: str, original: ET.Element | None,
               operation_id: str | None = None) -> str:
    page = ET.Element(Q + "Page", ID=page_id)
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
    if operation_id:
        ET.SubElement(outline, Q + "Meta", name="OneNoteBridgeOperation", content=operation_id)
    children = ET.SubElement(outline, Q + "OEChildren")
    for line in body.split("\n"):
        oe = ET.SubElement(children, Q + "OE")
        ET.SubElement(oe, Q + "T").text = escape(line)
    return ET.tostring(page, encoding="unicode")


def outline_text(outline: ET.Element) -> str:
    return "\n".join("".join(inline(t.text or "").plain)
                     for t in outline.findall(f"{Q}OEChildren/{Q}OE/{Q}T"))
