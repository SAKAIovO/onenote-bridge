"""Incremental sync with in-memory staging and atomic publication."""
import hashlib
from datetime import UTC, datetime

from ..com.mutex import named_mutex
from ..models import Hierarchy, hierarchy
from ..parser.onenote_xml import parse_page, render
from .database import Database


def now() -> str:
    return datetime.now(UTC).isoformat()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def accessible_tree(store, dispatcher, previous=None):
    try:
        tree = hierarchy(dispatcher.call(lambda app: app.hierarchy()))
    except Exception:
        store.restrict_index(Hierarchy(complete=False))
        raise
    if previous != tree:
        store.restrict_index(tree)
    return tree


def refresh(store: Database, dispatcher, rebuild: bool = False) -> dict:
    # Coordinate publication with authorized index reads across processes/sessions.
    with named_mutex(store.index_mutex, 15000):
        try:
            return _scan(store, dispatcher, rebuild)
        except Exception:
            with store.connect() as db:
                db.execute("UPDATE sync_state SET status='failed',full_scan=0 WHERE id=1")
            raise


def _scan(store: Database, dispatcher, rebuild: bool) -> dict:
    with store.connect() as db:
        db.execute("UPDATE sync_state SET status='scanning', full_scan=0 WHERE id=1")
        db.commit()
        tree = accessible_tree(store, dispatcher)
        previous = {r["page_id"]: r for r in db.execute(
            "SELECT page_id,section_id,notebook_id,title,last_modified FROM pages")}
        dirty = dict(db.execute("SELECT page_id,operation_id FROM dirty_pages"))
        db.execute("CREATE TEMP TABLE staged AS SELECT * FROM pages WHERE 0")
        updated = 0
        for meta in tree.pages:
            pid = meta["page_id"]
            if (not rebuild and pid not in dirty and meta["last_modified"]
                    and pid in previous and dict(previous[pid]) == meta):
                continue
            xml, link = dispatcher.call(lambda app, pid=pid: (app.page(pid), app.link(pid)))
            page = parse_page(xml)
            if page["page_id"] != pid:
                raise ValueError("Page identity changed during scan")
            body = render(page["content"], markdown=False)
            db.execute("INSERT INTO staged VALUES(?,?,?,?,?,?,?,?,?)",
                       (pid, meta["section_id"], meta["notebook_id"], meta["title"], body,
                        meta["last_modified"], link, digest(xml), now()))
            updated += 1
        db.commit()
        latest = accessible_tree(store, dispatcher, tree)
        if latest != tree:
            raise RuntimeError("OneNote hierarchy changed during scan. Refresh again.")
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT OR REPLACE INTO notebooks VALUES(:notebook_id,:name,:path,:last_modified)",
                       tree.notebooks)
        db.executemany("INSERT OR REPLACE INTO sections VALUES(:section_id,:notebook_id,:parent_id,:name,:path,:kind)",
                       tree.sections)
        if store.has_fts(db):
            db.execute("DELETE FROM page_fts WHERE rowid IN (SELECT rowid FROM pages WHERE page_id IN (SELECT page_id FROM staged))")
        db.execute("INSERT OR REPLACE INTO pages SELECT * FROM staged")
        # A concurrent writer may have issued a newer marker while this scan ran.
        db.executemany("DELETE FROM dirty_pages WHERE page_id=? AND operation_id=? "
                       "AND (? OR page_id IN (SELECT page_id FROM staged))",
                       ((pid, op, tree.complete) for pid, op in dirty.items()))
        if store.has_fts(db):
            # Also backfill pages created when this SQLite build had no FTS5.
            store.fill_fts(db)
        db.execute("UPDATE sync_state SET last_sync=?,status=?,full_scan=? WHERE id=1",
                   (now(), "ready" if tree.complete else "partial", int(tree.complete)))
    return {**store.status(), "updated": updated, "skipped": len(tree.pages) - updated}
