"""Parse OneNote XML and the HTML fragments inside one:T elements."""
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

from ..models import Q


class InlineText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.plain: list[str] = []
        self.markdown: list[str] = []
        self.links: list[str] = []
        self.active_link = ""

    def handle_data(self, data: str) -> None:
        self.plain.append(data)
        self.markdown.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple]) -> None:
        if tag == "a":
            self.active_link = dict(attrs).get("href") or ""
            if self.active_link:
                self.links.append(self.active_link)
                self.markdown.append("[")
        elif tag == "br":
            self.handle_data("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.active_link:
            self.markdown.append("](" + self.active_link.replace(")", "%29") + ")")
            self.active_link = ""
        elif tag in {"p", "div"}:
            self.handle_data("\n")


def inline(value: str) -> InlineText:
    parsed = InlineText()
    parsed.feed(value)
    parsed.close()
    return parsed


def local(node: ET.Element) -> str:
    return node.tag.rsplit("}", 1)[-1]


def placeholder(node: ET.Element, oid: str) -> dict:
    name = local(node)
    kind = {"Image": "image", "InsertedFile": "attachment"}.get(name, "unsupported")
    label = node.get("preferredName") or node.get("alt") or name
    return {"type": kind, "object_id": node.get("objectID", oid), "element": name,
                "text": f"[{kind}: {label}]"}


def blocks(node: ET.Element, depth: int = 0, oid: str = "") -> list[dict]:
    out = []
    oid = node.get("objectID", oid)
    kind = local(node)
    if kind == "T":
        text = inline(node.text or "")
        return [{"type": "paragraph", "object_id": oid, "text": "".join(text.plain),
                     "markdown": "".join(text.markdown), "links": text.links, "depth": depth}]
    if kind == "Table":
        rows = [[blocks(cell, depth, oid) for cell in row.findall(Q + "Cell")]
                for row in node.findall(Q + "Row")]
        return [{"type": "table", "object_id": oid, "rows": rows}]
    if kind in {"Outline", "OEChildren", "OE", "Cell"}:
        list_info = node.find(Q + "List")
        number = list_info is not None and list_info.find(Q + "Number") is not None
        for child in node:
            tag = local(child)
            if tag in {"Position", "Size", "List", "Meta", "Tag"}:
                continue
            nested = depth + int(kind == "OE" and tag == "OEChildren")
            items = blocks(child, nested, oid)
            if tag == "T" and list_info is not None:
                items[0].update(type="list_item", ordered=number)
            out.extend(items)
        return out
    return [placeholder(node, oid)]


def parse_page(xml: str) -> dict:
    page = ET.fromstring(xml)
    if page.tag != Q + "Page":
        raise ValueError("Expected a OneNote 2013 Page")
    title = "".join("".join(inline(t.text or "").plain)
                    for t in page.findall(f"{Q}Title//{Q}T")) or page.get("name", "")
    content = []
    for child in page:
        kind = local(child)
        if kind in {"Title", "QuickStyleDef", "TagDef", "Meta", "PageSettings", "MediaPlaylist"}:
            continue
        if kind == "Outline":
            content.append({"type": "outline", "object_id": child.get("objectID", ""),
                                "children": blocks(child)})
        else:
            content.extend(blocks(child))
    return {"page_id": page.attrib["ID"], "title": title,
                "last_modified": page.get("lastModifiedTime", ""), "content": content}


def render(items: list[dict], markdown: bool = True) -> str:
    lines = []
    for item in items:
        kind = item["type"]
        if kind == "outline":
            lines.append(render(item["children"], markdown))
        elif kind == "table":
            rows = [[render(cell, markdown).replace("\n", " ") for cell in row]
                    for row in item["rows"]]
            for i, row in enumerate(rows):
                if markdown:
                    lines.append("| " + " | ".join(c.replace("|", "\\|") for c in row) + " |")
                    if i == 0:
                        lines.append("| " + " | ".join("---" for _ in row) + " |")
                else:
                    lines.append("\t".join(row))
        else:
            text = item.get("markdown", item["text"]) if markdown else item["text"]
            prefix = ""
            if kind == "list_item" and markdown:
                prefix = "1. " if item["ordered"] else "- "
            lines.append("  " * item.get("depth", 0) + prefix + text)
    return "\n".join(lines)


def markdown(page: dict) -> str:
    return f"# {page['title']}\n\n" + render(page["content"])
