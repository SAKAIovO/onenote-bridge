"""Lexical ranking using weighted FTS5 and literal substring matches."""
from ..com.dispatcher import Dispatcher
from ..com.mutex import named_mutex
from ..storage.search import rank
from ..storage.sync import accessible_tree


def with_access(store, dispatcher, read):
    own = dispatcher is None
    dispatcher = dispatcher or Dispatcher()
    try:
        with named_mutex(store.index_mutex, 15000):
            tree = accessible_tree(store, dispatcher)
            result = read()
            if accessible_tree(store, dispatcher, tree) != tree:
                raise PermissionError("Hierarchy changed during index access. Retry the read.")
            return result
    finally:
        if own:
            dispatcher.close()


def search(store, query, limit=20, section_id=None, notebook_id=None, *, dispatcher=None):
    return with_access(store, dispatcher, lambda: rank(store, query, limit, section_id, notebook_id))
