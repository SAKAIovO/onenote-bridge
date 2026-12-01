"""OneNote 2013 dual interface, as registered by desktop Office 16.

Use its typed vtable because Click-to-Run can return TYPE_E_LIBNOTREGISTERED
from IDispatch.Invoke even when the native interface is available.
"""
import ctypes as ct
import winreg
from contextlib import ExitStack
from datetime import UTC, datetime
from uuid import UUID
from xml.etree import ElementTree as ET

import pythoncom

from ..models import Q
from ..parser.write_xml import page_root, same_body

TYPELIB = "{0EA692EE-BB50-4E3C-AEF0-356D91732725}"
INTERFACE = "{452AC71A-B655-4967-A208-A4CC39DD7949}"
SCHEMA = 2  # xs2013
BSTR = ct.c_void_p
OUT = ct.POINTER(BSTR)
I4 = ct.c_int32
DATE = ct.c_double
BOOL = ct.c_short
ole = ct.WinDLL("ole32")
auto = ct.WinDLL("oleaut32")
ole.CoCreateInstance.argtypes = [ct.c_char_p, ct.c_void_p, I4, ct.c_char_p, OUT]
ole.CoCreateInstance.restype = I4
auto.SysAllocString.argtypes = [ct.c_wchar_p]
auto.SysAllocString.restype = BSTR
auto.SysFreeString.argtypes = [BSTR]
auto.SysFreeString.restype = None
auto.SysStringLen.argtypes = [BSTR]
auto.SysStringLen.restype = ct.c_uint


class OneNoteError(RuntimeError):
    """Contains only the method and native HRESULT, never page content."""

    def __init__(self, method: str, code: int):
        self.hresult = code & 0xFFFFFFFF
        detail = {
            0x80042000: "malformed OneNote XML",
            0x80042001: "invalid OneNote XML",
            0x80042004: "target section does not exist",
            0x80042005: "target page does not exist",
            0x80042010: "page changed since it was read",
            0x80042014: "target OneNote object does not exist",
        }.get(self.hresult, "OneNote COM call failed")
        super().__init__(f"{method}: {detail} (HRESULT 0x{self.hresult:08X})")


class PageConflict(ValueError):
    """A final native preflight detected a changed page before submission."""


class OneNote:
    """Owned and released by a single initialized STA."""

    def __init__(self) -> None:
        typelib = pythoncom.LoadRegTypeLib(TYPELIB, 1, 1, 0)
        info = typelib.GetTypeInfoOfGuid(INTERFACE)
        self.slots = {}
        for i in range(info.GetTypeAttr().cFuncs):
            desc = info.GetFuncDesc(i)
            self.slots[info.GetNames(desc.memid)[0]] = desc.oVft // ct.sizeof(BSTR)
        clsid = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, r"OneNote.Application\CLSID")
        self.ptr = BSTR()
        hr = ole.CoCreateInstance(UUID(clsid).bytes_le, None, pythoncom.CLSCTX_LOCAL_SERVER,
                                  UUID(INTERFACE).bytes_le, ct.byref(self.ptr))
        if hr < 0:
            raise OneNoteError("CoCreateInstance", hr)
        self.vtable = ct.cast(self.ptr, ct.POINTER(ct.POINTER(BSTR))).contents

    def close(self) -> None:
        if self.ptr:
            ct.WINFUNCTYPE(ct.c_ulong, BSTR)(self.vtable[2])(self.ptr)
            self.ptr = BSTR()

    def _call(self, method: str, types: tuple, *values, before_invoke=None):
        func = ct.WINFUNCTYPE(I4, BSTR, *types)(self.vtable[self.slots[method]])
        args = []
        result = BSTR()
        with ExitStack() as cleanup:
            for argtype, value in zip(types, values, strict=True):
                if argtype is BSTR:
                    value = auto.SysAllocString(value)
                    if not value:
                        raise MemoryError("SysAllocString")
                    cleanup.callback(auto.SysFreeString, value)
                elif argtype is OUT:
                    value = ct.byref(result)
                args.append(value)
            try:
                if before_invoke is not None:
                    before_invoke()
                hr = func(self.ptr, *args)
                if hr < 0:
                    raise OneNoteError(method, hr)
                if OUT in types:
                    return ct.wstring_at(result, auto.SysStringLen(result)) if result else ""
            finally:
                if result:
                    auto.SysFreeString(result)

    def hierarchy(self, start: str = "", scope: int = 4) -> str:
        return self._call("GetHierarchy", (BSTR, I4, OUT, I4), start, scope, None, SCHEMA)

    def page(self, page_id: str, binary: bool = False) -> str:
        return self._call("GetPageContent", (BSTR, OUT, I4, I4), page_id, None, int(binary), SCHEMA)

    def link(self, page_id: str, web: bool = False) -> str:
        method = "GetWebHyperlinkToObject" if web else "GetHyperlinkToObject"
        return self._call(method, (BSTR, BSTR, OUT), page_id, "", None)

    def find(self, start: str, query: str) -> str:
        return self._call("FindPages", (BSTR, BSTR, OUT, BOOL, BOOL, I4),
                          start, query, None, 0, 0, SCHEMA)

    def create(self, section_id: str) -> str:
        return self._call("CreateNewPage", (BSTR, OUT, I4), section_id, None, 1)

    def update(self, delta: str, last_modified: str, *, expected_xml: str | None = None) -> None:
        change = ET.fromstring(delta)
        if (change.tag != Q + "Page" or set(change.attrib) != {"ID"} or len(change) != 1
                or change[0].tag != Q + "Outline" or change.find(".//" + Q + "Title") is not None
                or any("objectID" in node.attrib for node in change.iter())):
            raise ValueError("Bridge can only submit a new body outline.")
        page_id = change.attrib["ID"]
        stamp = datetime.fromisoformat(last_modified)
        if stamp.tzinfo is None:
            raise ValueError("Expected a UTC modification timestamp")
        days = (stamp - datetime(1899, 12, 30, tzinfo=UTC)).total_seconds() / 86400
        if days <= 0:
            raise ValueError("A positive expected modification date is required")
        def compare():
            if not same_body(page_root(expected_xml, page_id),
                             page_root(self.page(page_id, binary=True), page_id), creating=True):
                raise PageConflict("Conflict: new page body changed immediately before the native update.")

        self._call("UpdatePageContent", (BSTR, DATE, I4, BOOL), delta, days, SCHEMA, 0,
                   before_invoke=compare if expected_xml is not None else None)
