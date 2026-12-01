"""Synthetic OneNote adapter with the same page-level merge boundary as Office."""
from xml.etree import ElementTree as ET

import pytest

from onenote_bridge.com.client import OneNoteError, PageConflict
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.core import Bridge
from onenote_bridge.models import NS, Q
from onenote_bridge.parser.onenote_xml import parse_page
from onenote_bridge.parser.write_xml import same_body
from onenote_bridge.storage.database import Database

STAMP = "2026-01-01T08:00:00.000Z"
PAGE = f'''<Page xmlns="{NS}" ID="P" name="合成页面" lastModifiedTime="{STAMP}">
<Title><OE><T>合成页面</T></OE></Title>
<Outline objectID="O"><Position x="10" y="35"/><Size width="100" height="90"/>
<OEChildren><OE><T><![CDATA[研究 <a href="https://example.org/">source</a>]]></T></OE>
<OE><List><Bullet/></List><T>进度</T></OE></OEChildren></Outline>
<Image objectID="I" alt="示例"><Data>AQID</Data></Image>
</Page>'''


class FakeOneNote:
    def __init__(self):
        self.pages = {"P": PAGE}
        self.updates = []
        self.creates = 0

    def close(self):
        pass

    def hierarchy(self, start="", scope=4):
        root = ET.Element(Q + "Notebooks")
        book = ET.SubElement(root, Q + "Notebook", ID="B", name="Synthetic")
        group = ET.SubElement(book, Q + "SectionGroup", ID="G", name="Group")
        section = ET.SubElement(group, Q + "Section", ID="S", name="Samples")
        for pid, xml in self.pages.items():
            page = ET.fromstring(xml)
            ET.SubElement(section, Q + "Page", ID=pid, name=page.get("name", ""),
                          lastModifiedTime=page.attrib["lastModifiedTime"])
        return ET.tostring(root, encoding="unicode")

    def page(self, page_id, binary=False):
        if page_id not in self.pages:
            raise OneNoteError("GetPageContent", 0x80042005)
        return self.pages[page_id]

    def link(self, page_id, web=False):
        return "onenote:synthetic/" + page_id

    def create(self, section_id):
        assert section_id == "S"
        self.creates += 1
        pid = f"NEW-{self.creates}"
        self.pages[pid] = f'<Page xmlns="{NS}" ID="{pid}" lastModifiedTime="{STAMP}"/>'
        return pid

    def update(self, delta, last_modified, *, expected_xml=None):
        change = ET.fromstring(delta)
        pid = change.attrib["ID"]
        if expected_xml is not None and not same_body(
                ET.fromstring(expected_xml), ET.fromstring(self.pages[pid]), creating=True):
            raise PageConflict("Conflict: new page changed immediately before the native update.")
        self.updates.append((delta, last_modified))
        page = ET.fromstring(self.pages[pid])
        if last_modified != page.attrib["lastModifiedTime"]:
            raise OneNoteError("UpdatePageContent", 0x80042010)
        assert set(change.attrib) == {"ID"} and len(change) == 1
        child = change[0]
        assert child.tag == Q + "Outline" and "objectID" not in child.attrib
        child.set("objectID", f"added-{len(self.updates)}")
        page.append(child)
        page.set("lastModifiedTime", f"2026-01-02T08:00:{len(self.updates):02}.000Z")
        page.set("name", parse_page(ET.tostring(page, encoding="unicode"))["title"])
        self.pages[pid] = ET.tostring(page, encoding="unicode")


@pytest.fixture
def app():
    return FakeOneNote()


@pytest.fixture
def bridge(app, tmp_path, monkeypatch):
    monkeypatch.delenv("ONENOTE_WRITE_ENABLED", raising=False)
    dispatcher = Dispatcher(factory=lambda: app)
    try:
        yield Bridge(Database(tmp_path / "private" / "index.sqlite3"), dispatcher)
    finally:
        dispatcher.close()


@pytest.fixture
def enabled(bridge, monkeypatch):
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    return bridge.writes
