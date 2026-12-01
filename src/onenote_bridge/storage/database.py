"""SQLite connections, local paths and schema."""
import hashlib
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..com.mutex import named_mutex
from ..search.tokenizer import tokens
from .permissions import secure_storage

FTS_SCHEMA = "CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5(title, body)"
AUDIT_FIELDS = ("request_hash", "body_hash", "section_id", "requested_title", "prior_ids",
                "phase", "backup", "receipt", "candidate_ids", "notebook_id", "review_id",
                "legacy_result", "legacy_phase", "submit_owner", "intent_hash", "revision")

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
CREATE TABLE IF NOT EXISTS backup_events(
 event_id INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, timestamp TEXT NOT NULL,
 event TEXT NOT NULL, path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operation_resolutions(
 record_id TEXT PRIMARY KEY NOT NULL, resolved_at TEXT NOT NULL, actor TEXT NOT NULL,
 reason TEXT NOT NULL, outcome TEXT NOT NULL, before_state TEXT NOT NULL, after_state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cache_cleanup(id INTEGER PRIMARY KEY CHECK(id=1));
CREATE TABLE IF NOT EXISTS dirty_pages(page_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL);
"""


def local_root() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "OneNoteBridge"


def default_database() -> Path:
    return local_root() / "index.sqlite3"


def storage_mutexes(path: Path):
    key = hashlib.sha256(str(path.resolve()).casefold().encode()).hexdigest()
    return r"Global\OneNoteBridge_Index_" + key, r"Global\OneNoteBridge_Write_" + key


class Database:
    sqlite_version = sqlite3.sqlite_version

    def __init__(self, path: Path | None = None, *, enable_fts: bool = True) -> None:
        from .snapshots import discard_startup_orphan

        self.path = path or default_database()
        self.index_mutex, self.write_mutex = storage_mutexes(self.path)
        with named_mutex(self.index_mutex, 15000):
            secure_storage(self.path, lambda path, cause: discard_startup_orphan(self, path, cause))
            self._initialize(enable_fts)

    def _initialize(self, enable_fts):
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise ValueError("Unsupported Bridge schema version.")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(write_audit)")}
            for field in AUDIT_FIELDS:
                if field not in columns:
                    db.execute(f"ALTER TABLE write_audit ADD COLUMN {field} TEXT")
            if version < 2:
                db.execute("""UPDATE write_audit SET legacy_result=result, legacy_phase=phase,
                    review_id=CASE WHEN nullif(trim(operation_id),'') IS NULL
                    THEN 'legacy-' || lower(hex(randomblob(16))) ELSE operation_id END""")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS audit_review_id ON write_audit(review_id)")
            if version == 0:
                if "phase" not in columns:
                    # The eight-column writer only persisted 'verified' on success.
                    # Preserve the raw result and its provenance through normalization.
                    db.execute("UPDATE write_audit SET phase='invalid_v0_success' WHERE result='succeeded'")
                # Legacy index rows have no access provenance. Keep operation evidence.
                for table in ("pages", "sections", "notebooks", "dirty_pages"):
                    db.execute(f"DELETE FROM {table}")
                db.execute("DROP TABLE IF EXISTS page_fts")
                db.execute("UPDATE sync_state SET last_sync=NULL,status='never',full_scan=0")
                db.execute("UPDATE write_audit SET result='succeeded' WHERE result='verified'")
                db.execute("""UPDATE write_audit SET result='unknown', phase='legacy_manual_review'
                              WHERE result='started' OR (result='failed' AND
                              error_message IN ('creating page','submitting page update',
                                                'verifying submitted update'))""")
                db.execute("INSERT OR IGNORE INTO cache_cleanup VALUES(1)")
            if version < 2:
                # Evidence-poor failures from early journals cannot prove absence of effects.
                db.execute("""UPDATE write_audit SET result='unknown',phase='legacy_manual_review'
                    WHERE result='failed' AND request_hash IS NULL AND
                    (coalesce(operation_type,'') NOT IN ('create','append') OR
                     (operation_type='create' AND page_id IS NULL) OR
                     coalesce(error_message,'') NOT IN ('reading newly created page','backing up page',
                                                       'rechecking page after backup'))""")
                for field in ("notebook_id", "section_id", "intent_hash"):
                    db.execute(f"ALTER TABLE write_previews ADD COLUMN {field} TEXT")
            db.execute("PRAGMA user_version=2")
            self.fts = False
            if enable_fts:
                try:
                    db.execute(FTS_SCHEMA)
                    db.execute("SELECT rowid FROM page_fts LIMIT 0")
                    self.fts = True
                except sqlite3.OperationalError as exc:
                    if "no such module: fts5" not in str(exc):
                        raise
            self.finish_cleanup(db)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        try:
            db = sqlite3.connect(self.path, timeout=15)
        except sqlite3.Error as exc:
            raise RuntimeError("Cannot open the local Bridge index. Check storage permissions and space.") from exc
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        except sqlite3.Error as exc:
            raise RuntimeError("Local Bridge transaction failed. Check space, locks and storage integrity.") from exc
        finally:
            db.close()

    @staticmethod
    def finish_cleanup(db):
        if db.execute("SELECT 1 FROM cache_cleanup").fetchone():
            db.commit()
            db.execute("VACUUM")
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("Index cleanup pending. Close other SQLite readers and retry.")
            db.execute("DELETE FROM cache_cleanup")
        db.commit()

    @staticmethod
    def has_fts(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE name='page_fts'").fetchone() is not None

    @staticmethod
    def fill_fts(db):
        rows = db.execute("""SELECT rowid,title,content_text FROM pages
                             WHERE rowid NOT IN (SELECT rowid FROM page_fts)""")
        db.executemany("INSERT INTO page_fts(rowid,title,body) VALUES(?,?,?)",
                       ((r[0], " ".join(tokens(r[1])), " ".join(tokens(r[2]))) for r in rows))

    def restrict_index(self, tree):
        """Evict inaccessible or moved pages, even when the rest of a scan fails."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TEMP TABLE allowed(p,s,b, PRIMARY KEY(p,s,b)) WITHOUT ROWID")
            db.executemany("INSERT INTO allowed VALUES(:page_id,:section_id,:notebook_id)", tree.pages)
            changed = db.execute("""DELETE FROM pages WHERE NOT EXISTS
                (SELECT 1 FROM allowed WHERE (p,s,b)=(page_id,section_id,notebook_id))""").rowcount
            changed += db.execute("DELETE FROM dirty_pages WHERE page_id NOT IN (SELECT p FROM allowed)").rowcount
            for table, key, rows in (("sections", "section_id", tree.sections),
                                     ("notebooks", "notebook_id", tree.notebooks)):
                db.execute("CREATE TEMP TABLE keep_id(id PRIMARY KEY)")
                db.executemany("INSERT INTO keep_id VALUES(?)", ((r[key],) for r in rows))
                changed += db.execute(f"DELETE FROM {table} WHERE {key} NOT IN (SELECT id FROM keep_id)").rowcount
                if table == "sections":
                    changed += db.execute("""UPDATE write_audit SET requested_title=NULL
                        WHERE requested_title IS NOT NULL AND section_id NOT IN
                        (SELECT id FROM keep_id)""").rowcount
                db.execute("DROP TABLE keep_id")
            if changed:
                if self.has_fts(db):
                    # Dropping the virtual table also discards old FTS segments and orphan terms.
                    db.execute("DROP TABLE page_fts")
                    db.execute(FTS_SCHEMA)
                    self.fill_fts(db)
                db.execute("INSERT OR IGNORE INTO cache_cleanup VALUES(1)")
            self.finish_cleanup(db)

    def status(self) -> dict:
        with self.connect() as db:
            state = dict(db.execute("SELECT * FROM sync_state").fetchone())
            state.pop("id")
            return {**state, "page_count": db.execute("SELECT count(*) FROM pages").fetchone()[0],
                    "fts5": self.fts}
