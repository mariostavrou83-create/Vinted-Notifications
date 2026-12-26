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


def _original_selection(conn=None):
    if conn is None:
        with closing(search_settings.connection()) as opened:
            return _original_selection(opened)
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


def _cohort_scope(conn):
    row = conn.execute("SELECT value FROM parameters WHERE key='vinted_search_cohort_home_scope_v1'").fetchone()
    if not row:
        return {}, set()
    try:
        saved = json.loads(row[0])
        keep, exclude = saved["keep"], saved["exclude"]
        if (set(saved) != {"version","keep","exclude"} or saved["version"] != 1
                or not isinstance(keep,list) or len(keep) > 40
                or not isinstance(exclude,list) or len(exclude) != 100
                or any(type(q) is not int or q <= 0 for q in exclude)
                or len(set(exclude)) != len(exclude)):
            raise ValueError
        retained = {}
        for query_id, revision, ebay in keep:
            if (type(query_id) is not int or query_id <= 0 or query_id in retained
                    or type(revision) is not int or revision < 0
                    or type(ebay) is not int or ebay not in (0,1) or query_id in exclude):
                raise ValueError
            retained[query_id] = (revision,ebay)
        return retained, set(exclude)
    except (TypeError, ValueError, KeyError):
        # A damaged saved-only marker must not silently broaden Home guidance.
        raise ValueError("The saved Home cohort scope requires review.") from None


def selection(conn=None):
    if conn is None:
        with closing(search_settings.connection()) as opened:
            return selection(opened)
    result = _original_selection(conn)
    keep, _ = _cohort_scope(conn)
    if any(q in result and result[q] != value for q,value in keep.items()):
        raise ValueError("Conflicting automatic Home pause records.")
    return result | keep


def cohort_exclusions(conn=None):
    if conn is None:
        with closing(search_settings.connection()) as opened:
            return cohort_exclusions(opened)
    return _cohort_scope(conn)[1]


def for_home(search, *, selected=None, excluded=None, conn=None):
    if search is None:
        return None
    excluded = cohort_exclusions(conn) if excluded is None else excluded
    if search.get("id") in excluded:
        return dict(search, paused=1)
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
        excluded = cohort_exclusions()
        ids = {row[0] for row in search_settings.active_queries(include_home=True)}
        searches = []
        restored = 0
        for query_id in sorted(ids | selected.keys()):
            current = search_settings.get_search(query_id)
            search = for_home(current, selected=selected, excluded=excluded)
            if (search and not search.get("paused") and not search.get("archived")
                    and search.get("vinted_enabled", 1)):
                searches.append(search)
                restored += query_id not in ids
        logger.info("Home buying guides loaded: eligible=%s restored=%s", len(searches), restored)
        return searches
