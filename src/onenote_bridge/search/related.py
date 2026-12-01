"""Provider boundary for future semantic search implementations."""
from collections import Counter
from typing import Protocol

from ..storage.database import Database
from ..storage.search import rank, source_text
from .engine import with_access
from .tokenizer import tokens


class RelatedProvider(Protocol):
    def __call__(self, store: Database, page_id: str, limit: int) -> dict: ...


def lexical_related(store: Database, page_id: str, limit: int, *, dispatcher=None) -> dict:
    return with_access(store, dispatcher, lambda: _related(store, page_id, limit))


def _related(store: Database, page_id: str, limit: int) -> dict:
    source = source_text(store, page_id)
    if source is None:
        raise ValueError("Source page is absent from the index. Run refresh_index first.")
    words = Counter(tokens(source["content_text"]))
    words.update(tokens(source["title"]) * 4)
    keywords = [term for term, _ in words.most_common(24)]
    result = rank(store, " ".join(keywords), limit, exclude=page_id, related=True) if keywords else {"results": []}
    return {**result, "relation_method": "lexical_fts", "keywords": keywords}
