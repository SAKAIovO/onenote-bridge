"""SQLite connections, local paths and schema."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS notebooks(
 notebook_id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT, last_modified TEXT);
CREATE TABLE IF NOT EXISTS sections(
 section_id TEXT PRIMARY KEY, notebook_id TEXT NOT NULL, parent_id TEXT, name TEXT,
 path TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS pages(
 page_id TEXT PRIMARY KEY, section_id TEXT NOT NULL, notebook_id TEXT NOT NULL, title TEXT,
 content_text TEXT, last_modified TEXT, page_link TEXT, content_hash TEXT, indexed_at TEXT);
CREATE INDEX IF NOT EXISTS pages_section ON pages(section_id);
CREATE INDEX IF NOT EXISTS pages_notebook ON pages(notebook_id);
CREATE TABLE IF NOT EXISTS sync_state(
 id INTEGER PRIMARY KEY CHECK(id=1), last_sync TEXT, status TEXT, full_scan INTEGER);
INSERT OR IGNORE INTO sync_state VALUES(1,NULL,'never',0);
CREATE TABLE IF NOT EXISTS write_audit(
 operation_id TEXT PRIMARY KEY, operation_type TEXT, page_id TEXT, timestamp TEXT,
 before_hash TEXT, after_hash TEXT, result TEXT, error_message TEXT);
CREATE TABLE IF NOT EXISTS write_previews(
 preview_id TEXT PRIMARY KEY, request_hash TEXT NOT NULL, revision TEXT NOT NULL,
 expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS dirty_pages(page_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL);
"""


def local_root() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "OneNoteBridge"


class Database:
    def __init__(self, path: Path | None = None, *, enable_fts: bool = True) -> None:
        self.path = path or local_root() / "index.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            self.fts = False
            if enable_fts:
                try:
                    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5(title, body)")
                    db.execute("SELECT rowid FROM page_fts LIMIT 0")
                    self.fts = True
                except sqlite3.OperationalError as exc:
                    if "no such module: fts5" not in str(exc):
                        raise

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def status(self) -> dict:
        with self.connect() as db:
            state = dict(db.execute("SELECT * FROM sync_state").fetchone())
            state.pop("id")
            return {**state, "page_count": db.execute("SELECT count(*) FROM pages").fetchone()[0],
                    "fts5": self.fts}
