"""Internal indexed page queries and lexical ranking."""
from ..search.tokenizer import tokens
from .database import Database


def pattern(value: str) -> str:
    return "%" + value.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def rank(store: Database, query: str, limit: int = 20, section_id: str | None = None,
           notebook_id: str | None = None, exclude: str = "", related: bool = False) -> dict:
    query = query.strip()
    if not query:
        raise ValueError("Enter a nonempty search query")
    terms = list(dict.fromkeys(tokens(query)))[:64]
    params = {"q": pattern(query), "limit": limit, "section": section_id, "book": notebook_id,
              "exclude": exclude}
    filters = """p.page_id != :exclude AND (:section IS NULL OR p.section_id=:section)
                 AND (:book IS NULL OR p.notebook_id=:book)"""
    literal = "(p.title LIKE :q ESCAPE '!' OR p.content_text LIKE :q ESCAPE '!')"
    hits = "SELECT NULL AS rid, 0 AS rank WHERE 0"
    if store.fts and terms:
        params["match"] = " OR ".join('"' + t + '"' for t in terms)
        hits = "SELECT rowid AS rid,bm25(page_fts,8,1) AS rank FROM page_fts WHERE page_fts MATCH :match"
    overlap = "0"
    if related and terms:
        scores = []
        for i, term in enumerate(terms):
            params[f"t{i}"] = pattern(term)
            scores.append(f"(2*(p.title LIKE :t{i} ESCAPE '!') + (p.content_text LIKE :t{i} ESCAPE '!'))")
        overlap = " + ".join(scores)
    sql = f"""WITH hits AS MATERIALIZED ({hits})
      SELECT p.page_id,p.section_id,p.notebook_id,p.title,p.page_link,
             p.content_text, (p.title LIKE :q ESCAPE '!') AS title_hit,
             ({overlap}) AS overlap, hits.rank
      FROM pages p LEFT JOIN hits ON p.rowid=hits.rid
      WHERE {filters} AND (hits.rid IS NOT NULL OR {literal} OR ({overlap})>0)
      ORDER BY title_hit DESC, overlap DESC, COALESCE(hits.rank,0), p.title, p.page_id LIMIT :limit"""
    with store.connect() as db:
        results = []
        for row in db.execute(sql, params):
            item = dict(row)
            body = item.pop("content_text")
            anchor = body.casefold().find(query.casefold())
            if anchor < 0:
                anchor = next((i for t in terms if (i := body.casefold().find(t)) >= 0), 0)
            start = max(0, anchor - 40)
            item["snippet"] = body[start:start + 220]
            results.append(item)
    return {"results": results, "index_status": store.status()["status"]}


def source_text(store, page_id):
    with store.connect() as db:
        return db.execute("SELECT title,content_text FROM pages WHERE page_id=?", (page_id,)).fetchone()
