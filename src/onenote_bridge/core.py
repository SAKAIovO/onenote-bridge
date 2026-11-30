"""Live OneNote reads and local index operations for CLI and MCP clients."""
import json
import sqlite3
from importlib.metadata import version
from typing import Literal

from .com.dispatcher import Dispatcher
from .models import hierarchy
from .parser.onenote_xml import markdown, parse_page
from .search.related import RelatedProvider, lexical_related
from .storage.database import Database
from .writes import WriteService, writes_enabled


def window(items: list, offset: int, limit: int) -> dict:
    end = min(offset + limit, len(items))
    return {"items": items[offset:end], "total": len(items),
            "next_offset": end if end < len(items) else None}


class Bridge:
    def __init__(self, store: Database | None = None, dispatcher: Dispatcher | None = None,
                 related: RelatedProvider = lexical_related) -> None:
        self.store = store or Database()
        self.dispatcher = dispatcher or Dispatcher()
        self.related = related
        self.writes = WriteService(self.store, self.dispatcher)

    def health(self) -> dict:
        try:
            self.tree(2)
            connected, error = True, None
        except Exception as exc:  # noqa: BLE001 - doctor reports dispatcher and parser failures
            connected, error = False, str(exc)
        return {"onenote_connected": connected, "error": error, "sqlite": sqlite3.sqlite_version,
                "pywin32": version("pywin32"), "mcp": version("mcp"), "fts5": self.store.fts,
                "write_enabled": writes_enabled()}

    def tree(self, scope: int):
        return hierarchy(self.dispatcher.call(lambda app: app.hierarchy("", scope)))

    def read(self, page_id: str, fmt: Literal["markdown", "structured"], offset: int,
             max_chars: int) -> dict:
        xml, link = self.dispatcher.call(lambda app: (app.page(page_id), app.link(page_id)))
        page = parse_page(xml)
        content = markdown(page) if fmt == "markdown" else json.dumps(
            page, ensure_ascii=False, separators=(",", ":"))
        end = min(len(content), offset + max_chars)
        return {"page_id": page_id, "page_link": link, "format": fmt,
                "last_modified": page["last_modified"], "offset": offset, "total_chars": len(content),
                "content": content[offset:end], "truncated": end < len(content),
                "next_offset": end if end < len(content) else None}
