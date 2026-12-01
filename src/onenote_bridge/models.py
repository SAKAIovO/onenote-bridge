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

    def require_page(self, page_id):
        for page in self.pages:
            if page["page_id"] == page_id:
                return page
        # The same diagnostic covers an absent page and a page outside the allowed hierarchy.
        from .com.client import OneNoteError
        raise OneNoteError("GetHierarchy", 0x80042005)


def hierarchy(xml: str) -> Hierarchy:
    root = ET.fromstring(xml)
    if root.tag != Q + "Notebooks":
        raise ValueError("Expected a OneNote 2013 notebook hierarchy")
    result = Hierarchy()
    children = {"Notebooks": {"Notebook"}, "Notebook": {"SectionGroup", "Section"},
                "SectionGroup": {"SectionGroup", "Section"}, "Section": {"Page"}, "Page": set()}

    def visit(node: ET.Element, book: str, section: str, parent: str, parent_kind: str) -> None:
        if not node.tag.startswith(Q):
            return
        kind = node.tag[len(Q):]
        if kind not in children[parent_kind]:
            return
        # xs2013 defaults encrypted and locked to false. Unknown boolean values deny access.
        if any(node.get(flag, "false") not in {"false", "0"} for flag in
               ("isRecycleBin", "isInRecycleBin", "isDeletedPages")):
            return
        if (any(node.get(flag, "false") not in {"false", "0"} for flag in
                ("encrypted", "locked", "isEncrypted", "isLocked"))
                or node.get("areAllPagesAvailable", "true") not in {"true", "1"}):
            result.complete = False
            return
        ident = node.attrib["ID"]
        name = node.get("name", "")
        modified = node.get("lastModifiedTime", "")
        if kind == "Notebook":
            book = ident
            result.notebooks.append({"notebook_id": book, "name": name, "path": node.get("path", ""),
                                         "last_modified": modified})
        elif kind in {"Section", "SectionGroup"}:
            section = ident if kind == "Section" else ""
            result.sections.append({"section_id": ident, "notebook_id": book, "parent_id": parent,
                                        "name": name, "path": node.get("path", ""), "kind": kind})
        elif book and section and parent == section:
            result.pages.append({"page_id": ident, "section_id": section, "notebook_id": book,
                                     "title": name, "last_modified": modified})
        for child in node:
            visit(child, book, section, ident, kind)

    for child in root:
        visit(child, "", "", "", "Notebooks")
    return result
