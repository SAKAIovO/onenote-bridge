"""Schema names and the hierarchy shared by live reads and indexing."""
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

NS = "http://schemas.microsoft.com/office/onenote/2013/onenote"
Q = "{" + NS + "}"


@dataclass
class Hierarchy:
    notebooks: list[dict] = field(default_factory=list)
    sections: list[dict] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)
    complete: bool = True


def hierarchy(xml: str) -> Hierarchy:
    root = ET.fromstring(xml)
    if root.tag != Q + "Notebooks":
        raise ValueError("Expected a OneNote 2013 notebook hierarchy")
    result = Hierarchy()

    def visit(node: ET.Element, book: str, section: str, parent: str) -> None:
        kind = node.tag.removeprefix(Q)
        if kind not in {"Notebook", "SectionGroup", "Section", "Page"}:
            return
        if node.get("isRecycleBin") == "true" or node.get("isInRecycleBin") == "true":
            return
        if node.get("locked") == "true" or node.get("isLocked") == "true":
            result.complete = False
        ident = node.attrib["ID"]
        name = node.get("name", "")
        modified = node.get("lastModifiedTime", "")
        if kind == "Notebook":
            book = ident
            result.notebooks.append({"notebook_id": book, "name": name, "path": node.get("path", ""),
                                         "last_modified": modified})
        elif kind in {"Section", "SectionGroup"}:
            section = ident
            result.sections.append({"section_id": ident, "notebook_id": book, "parent_id": parent,
                                        "name": name, "path": node.get("path", ""), "kind": kind})
        else:
            result.pages.append({"page_id": ident, "section_id": section, "notebook_id": book,
                                     "title": name, "last_modified": modified})
        for child in node:
            visit(child, book, section, ident)

    for child in root:
        visit(child, "", "", "")
    return result
