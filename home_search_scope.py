"""Keep Home guidance available after the saved-search-only selection.

Only the recorded automatic pause is eligible. An archive, later dashboard edit or
owner pause supersedes it. Saved polling and database flags remain unchanged.
"""
import json
from contextlib import closing

import db
import search_settings
from logger import get_logger
from original_search_selection import MARKER

logger = get_logger(__name__)


def selection(conn=None):
    if conn is None:
        with closing(search_settings.connection()) as opened:
            return selection(opened)
    row = conn.execute("SELECT value FROM parameters WHERE key=?", (MARKER,)).fetchone()
    if not row:
        return {}
    try:
        saved = json.loads(row[0])
        changes = saved["changed"]
        if not isinstance(changes, list) or len(changes) > 1000:
            return {}
        result = {}
        for change in changes:
            query_id, revision, ebay = change
            if (type(query_id) is not int or query_id <= 0 or type(revision) is not int
                    or revision < 0 or type(ebay) is not int or ebay not in (0, 1)
                    or query_id in result):
                return {}
            result[query_id] = (revision, ebay)
        return result
    except (TypeError, ValueError, KeyError):
        return {}


def for_home(search, *, selected=None, conn=None):
    if search is None:
        return None
    selected = selection(conn) if selected is None else selected
    previous = selected.get(search.get("id"))
    if previous is None or search.get("archived"):
        return search
    revision, ebay = previous
    if (search.get("revision", 0) == revision + 1
            and search.get("paused", 0) == int(not ebay)
            and search.get("vinted_enabled", 1) == int(not ebay)):
        return dict(search, paused=0, vinted_enabled=1)
    return search


def get_search(query_id):
    with db.connection_scope():
        return for_home(search_settings.get_search(query_id))


def for_purchase(search, row):
    """Preserve existing Home guide limits using the server's stored origin."""
    if search is None or not row.get("item_id"):
        return search
    from vinted_home_controls import source_selected

    with closing(search_settings.connection()) as conn:
        adjusted = for_home(search, conn=conn)
        if adjusted is search:
            return search
        saved = conn.execute("""SELECT d.payload FROM alert_outbox o
            JOIN vinted_alert_details d ON d.item_id=o.item_id
            WHERE o.item_id=? AND o.query_id=? AND o.platform='vinted'""",
            (row["item_id"], search["id"])).fetchone()
        if not saved:
            return search
        try:
            origin = json.loads(saved[0]).get("home_discovery")
        except (ValueError, TypeError, AttributeError):
            return search
        if (isinstance(origin, dict) and origin.get("version") == 1
                and origin.get("womens_clothing") is True
                and source_selected(origin.get("source_role"), conn)):
            return adjusted
        return search


def active_searches():
    with db.connection_scope():
        selected = selection()
        ids = {row[0] for row in search_settings.active_queries(include_home=True)}
        searches = []
        restored = 0
        for query_id in sorted(ids | selected.keys()):
            current = search_settings.get_search(query_id)
            search = for_home(current, selected=selected)
            if (search and not search.get("paused") and not search.get("archived")
                    and search.get("vinted_enabled", 1)):
                searches.append(search)
                restored += query_id not in ids
        logger.info("Home buying guides loaded: eligible=%s restored=%s", len(searches), restored)
        return searches
