-- Original v0 schema. All operation evidence below is synthetic.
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
INSERT INTO write_audit VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','create',NULL,'old',NULL,NULL,'started',NULL);
INSERT INTO write_audit VALUES(NULL,'create',NULL,'older',NULL,NULL,NULL,NULL);
INSERT INTO write_audit VALUES('completed','append','P','2026-01-01T00:00:00+00:00',
    'a7937b64b8caa58f03721bb6bacf5c78cb235febe0e70b1b84cd99541461a08e',
    '3547cb112ac4489af2310c0626cdba6f3097a2ad5a3b42ddd3b59c76c7a079a3','verified',NULL);
