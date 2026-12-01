"""Live OneNote reads and local index operations for CLI and MCP clients."""
import json
from importlib.metadata import version
from typing import Literal

from .com.dispatcher import Dispatcher
from .models import hierarchy
from .parser.onenote_xml import markdown, parse_page
from .search.engine import search, with_access
from .search.related import RelatedProvider, _related
from .storage.acl_migration import maintain
from .storage.audit import local_status
from .storage.database import Database, default_database
from .storage.sync import refresh
from .writes import WriteService, writes_enabled


def window(items: list, offset: int, limit: int) -> dict:
    end = min(offset + limit, len(items))
    return {"items": items[offset:end], "total": len(items),
            "next_offset": end if end < len(items) else None}


class Bridge:
    def __init__(self, store: Database | None = None, dispatcher: Dispatcher | None = None,
                 related: RelatedProvider = _related) -> None:
        self.store = store or Database()
        self.dispatcher = dispatcher or Dispatcher()
        self._related = related
        self.writes = WriteService(self.store, self.dispatcher)

    @staticmethod
    def storage_permissions(action, *, apply=False, backup_id=None):
        # Administrative metadata only, including when ordinary startup is blocked.
        return maintain(default_database(), action, apply=apply, backup_id=backup_id)

    def unresolved_operations(self):
        return {"items": self.writes.audit.unresolved()}

    def inspect_operation(self, record_id):
        return self.writes.audit.show(record_id)

    def resolve_operation(self, record_id, outcome, reason, *, confirm):
        return self.writes.audit.resolve(record_id, outcome, reason, confirm=confirm)

    @staticmethod
    def local_operation_status(token):
        return local_status(default_database(), token)

    def get_operation_status(self, token):
        return self.writes.audit.status(token)

    def health(self) -> dict:
        try:
            self.tree(2)
            connected, error = True, None
        except Exception as exc:  # noqa: BLE001 - doctor reports dispatcher and parser failures
            connected, error = False, str(exc)
        return {"onenote_connected": connected, "error": error, "sqlite": self.store.sqlite_version,
                "pywin32": version("pywin32"), "mcp": version("mcp"), "fts5": self.store.fts,
                "write_enabled": writes_enabled()}

    def tree(self, scope: int):
        return hierarchy(self.dispatcher.call(lambda app: app.hierarchy("", scope)))

    def index_status(self):
        status = self.store.status()
        if status["page_count"]:
            return with_access(self.store, self.dispatcher, self.store.status)
        return status

    def search(self, query, limit=20, section_id=None, notebook_id=None):
        if not 1 <= limit <= 100 or not 1 <= len(query) <= 512:
            raise ValueError("Use a query of 1 to 512 characters and a limit of 1 to 100.")
        return search(self.store, query, limit, section_id, notebook_id, dispatcher=self.dispatcher)

    def refresh_index(self, rebuild=False):
        return refresh(self.store, self.dispatcher, rebuild)

    def related(self, page_id, limit):
        return with_access(self.store, self.dispatcher, lambda: self._related(self.store, page_id, limit))

    def link(self, page_id, web=False):
        def checked(app):
            hierarchy(app.hierarchy()).require_page(page_id)
            link = app.link(page_id, web)
            hierarchy(app.hierarchy()).require_page(page_id)
            return link
        return self.dispatcher.call(checked)

    def read(self, page_id: str, fmt: Literal["markdown", "structured"], offset: int,
             max_chars: int) -> dict:
        if offset < 0 or not 1 <= max_chars <= 50000:
            raise ValueError("Use a nonnegative offset and 1 to 50000 characters.")

        def checked(app):
            hierarchy(app.hierarchy()).require_page(page_id)
            xml, link = app.page(page_id), app.link(page_id)
            hierarchy(app.hierarchy()).require_page(page_id)
            return xml, link
        xml, link = self.dispatcher.call(checked)
        page = parse_page(xml)
        if page["page_id"] != page_id:
            raise ValueError("Page identity changed during read")
        content = markdown(page) if fmt == "markdown" else json.dumps(
            page, ensure_ascii=False, separators=(",", ":"))
        end = min(len(content), offset + max_chars)
        return {"page_id": page_id, "page_link": link, "format": fmt,
                "last_modified": page["last_modified"], "offset": offset, "total_chars": len(content),
                "content": content[offset:end], "truncated": end < len(content),
                "next_offset": end if end < len(content) else None}
