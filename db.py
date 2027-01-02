import sqlite3
import threading
import time
from contextlib import contextmanager
from traceback import print_exc

from sqlite_write_audit import AuditedConnection, enabled as write_audit_enabled

DB_PATH = "./data/vinted_notifications.db"
_batch_connections = threading.local()
_UNSENT_HOME_OUTBOX = """alert_outbox.platform='vinted'
    AND alert_outbox.telegram_message_id IS NULL
    AND alert_outbox.user_status NOT IN ('pass','bought')
    AND alert_outbox.status IN ('cancelled','failed') AND alert_outbox.leased_until<=?"""


class _BatchConnection(AuditedConnection):
    """Helper-owned closes defer to the enclosing batch's final close."""

    held = False

    def close(self):
        if not self.held:
            super().close()


def _connect(*, timeout=5, factory=None):
    if factory is None:
        factory = AuditedConnection if write_audit_enabled() else sqlite3.Connection
    return sqlite3.connect(DB_PATH, timeout=timeout, factory=factory)


@contextmanager
def connection_scope():
    """Reuse one connection for a short batch, with each helper's own commits.

    No connection survives the batch, crosses threads, or wraps the batch in a
    write transaction. Existing per-item atomic writes and error handling remain
    in place. Unfinished work is rolled back before the connection is closed.
    """
    existing = getattr(_batch_connections, "connection", None)
    if existing is not None:
        yield existing
        return
    conn = _connect(timeout=15, factory=_BatchConnection)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.held = True
    _batch_connections.connection = conn
    try:
        yield conn
    finally:
        del _batch_connections.connection
        conn.held = False
        try:
            if conn.in_transaction:
                conn.rollback()
        finally:
            conn.close()


def get_db_connection():
    conn = getattr(_batch_connections, "connection", None)
    if conn is not None:
        # Match the default tuple rows expected by legacy database helpers.
        # search_settings.connection() explicitly requests Row objects as usual.
        conn.row_factory = None
        return conn
    conn = _connect(timeout=15)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def create_or_update_sqlite_db(db_path):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        # Using the sql script
        with open(db_path, "r", encoding="utf-8") as sql_file:
            sql_script = sql_file.read()
            cursor.executescript(sql_script)

        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def is_item_in_db_by_id(id):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT() FROM items WHERE item=?", (id,))
        return bool(cursor.fetchone()[0])
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def get_seen_item_ids(item_ids):
    if not item_ids:
        return set()
    conn = get_db_connection()
    try:
        marks = ",".join("?" for _ in item_ids)
        return {
            str(row[0])
            for row in conn.execute(
                f"SELECT item FROM items WHERE item IN ({marks})", tuple(item_ids)
            )
        }
    finally:
        conn.close()


def get_last_timestamp(query_id):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT last_item FROM queries WHERE id=?", (query_id,))
        result = cursor.fetchone()
        if result:
            return result[0]
        return None
    except (sqlite3.Error, OSError):
        print_exc()
        return None
    finally:
        if conn:
            conn.close()


def update_last_timestamp(query_id, timestamp):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        existing = cursor.execute(
            "SELECT last_item FROM queries WHERE id=?", (query_id,)
        ).fetchone()
        if existing is None or existing[0] == timestamp:
            return
        cursor.execute(
            "UPDATE queries SET last_item=? WHERE id=?", (timestamp, query_id)
        )
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def add_item_to_db(
    id, title, query_id, price, timestamp, photo_url, currency="EUR", alert=None,
    *, update_search_timestamp=True, alert_observed_at=None,
):
    conn = None
    try:
        conn = get_db_connection()
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        discovery = ((alert or {}).get("vinted_details") or {}).get("home_discovery") or {}
        if alert is not None:
            from alert_controls import state

            source = "home" if discovery else "search"
            evidence_at = discovery.get("observed_at") if discovery else alert_observed_at
            if not state(source, conn).allows(evidence_at):
                conn.rollback()
                return False
        if discovery:
            from home_routing_store import note_original
            native, recorded = note_original(conn, id, title, price, currency, photo_url, alert, time.time())
            if not native:
                conn.commit()
                return recorded
            # Keep an independently routed Home event even if the native row already exists.
            conn.execute("SAVEPOINT home_native_item")
        recommendation = query_id is None and discovery.get("reason") == "recommendation"
        known_item = not recommendation and cursor.execute(
            "SELECT 1 FROM items WHERE item=?", (id,),
        ).fetchone() is not None
        if known_item and not (
            discovery and cursor.execute(
                f"SELECT 1 FROM alert_outbox WHERE item_id=? AND {_UNSENT_HOME_OUTBOX}",
                (str(id), time.time()),
            ).fetchone()
        ):
            # A borrowed batch connection stays open after this helper returns.
            # End the duplicate's transaction before another item is recorded.
            from search_match_audit import record

            record(conn, id, query_id, (alert or {}).get("match_audit"))
            conn.commit()
            return False
        # Unguided Home recommendations are deduplicated by the outbox. A later
        # saved-search match can still attach its guide to that same listing.
        if not recommendation and not known_item:
            cursor.execute(
                "INSERT INTO items (item, title, price, currency, timestamp, photo_url, query_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (id, title, price, currency, timestamp, photo_url, query_id),
            )
        # Update the last item for the query
        if update_search_timestamp:
            cursor.execute(
                "UPDATE queries SET last_item=MAX(COALESCE(last_item,0),?) WHERE id=?",
                (timestamp, query_id),
            )
        if alert is not None:
            inserted = cursor.execute(
                f"""INSERT INTO alert_outbox
                (item_id,query_id,search_name,content,url,title,price,currency,photo_url,
                 reference_id,found_at,photo_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(item_id) DO UPDATE SET query_id=excluded.query_id, search_name=excluded.search_name,
                content=excluded.content,url=excluded.url,title=excluded.title,price=excluded.price,
                currency=excluded.currency,photo_url=excluded.photo_url,reference_id=excluded.reference_id,
                found_at=excluded.found_at,status='pending',attempts=0,next_attempt=0,error='',
                photo_status=excluded.photo_status,photo_attempts=0,photo_next_attempt=0,photo_error='',
                lease_token=NULL,leased_until=0
                WHERE ? AND {_UNSENT_HOME_OUTBOX}""",
                (
                    str(id),
                    query_id,
                    alert["search_name"],
                    alert["content"],
                    alert["url"],
                    title,
                    str(price),
                    currency,
                    photo_url,
                    alert.get("reference_id"),
                    time.time(),
                    (
                        "pending"
                        if alert.get("reference_id")
                        or (
                            alert.get("vinted_details", {}).get("single_message")
                            and (
                                alert.get("vinted_details", {}).get("photos")
                                or alert.get("vinted_details", {}).get(
                                    "description_pending"
                                )
                            )
                        )
                        else "none"
                    ),
                    bool(discovery),
                    time.time(),
                ),
            ).rowcount
            if not inserted:
                from vinted_home_activity import attach_guide

                if recommendation or not attach_guide(conn, str(id), query_id, alert, alert.get("vinted_details") or {}):
                    if discovery:
                        conn.execute("ROLLBACK TO home_native_item")
                        conn.commit()
                    else:
                        conn.rollback()
                    return False
            elif alert.get("vinted_details"):
                import json

                cursor.execute(
                    """INSERT INTO vinted_alert_details(item_id,payload) VALUES (?,?)
                    ON CONFLICT(item_id) DO UPDATE SET payload=excluded.payload""",
                    (str(id), json.dumps(alert["vinted_details"], ensure_ascii=False)),
                )
        if alert is not None:
            from search_match_audit import record

            record(conn, id, query_id, alert.get("match_audit"), canonical=True)
            from alert_taste import gate

            gate(conn, id)
        conn.commit()
        return True
    except (sqlite3.Error, OSError):
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def get_queries():
    """List saved catalogue searches for legacy bot views and pollers."""
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        sql = "SELECT id, query, last_item, query_name FROM queries"
        if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vinted_home_guides'").fetchone():
            sql += " WHERE NOT EXISTS (SELECT 1 FROM vinted_home_guides hg WHERE hg.query_id=queries.id)"
        cursor.execute(sql)
        return cursor.fetchall()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def is_query_in_db(processed_query):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        # replace spaces in searched_text by % to match any query containing the searched text

        cursor.execute(
            "SELECT COUNT() FROM queries WHERE query = ?", (processed_query,)
        )
        return bool(cursor.fetchone()[0])
    except (sqlite3.Error, OSError):
        print_exc()
        return False
    finally:
        if conn:
            conn.close()


def add_query_to_db(query, name=None):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        if name:
            cursor.execute(
                "INSERT INTO queries (query, last_item, query_name) VALUES (?, NULL, ?)",
                (query, name),
            )
        else:
            cursor.execute(
                "INSERT INTO queries (query, last_item) VALUES (?, NULL)", (query,)
            )
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def get_query_id_by_rowid(rowid):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        query = f"SELECT id FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY ROWID) rn FROM queries) t WHERE rn={rowid}"
        cursor.execute(query)
        result = cursor.fetchone()
        if result:
            return result[0]
        return None
    except (sqlite3.Error, OSError):
        print_exc()
        return None
    finally:
        if conn:
            conn.close()


def remove_query_from_db(query_number):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        # Delete items associated with this query using query_id
        cursor.execute("DELETE FROM items WHERE query_id=?", (query_number,))
        # Delete the query
        cursor.execute("DELETE FROM queries WHERE id=?", (query_number,))
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def remove_all_queries_from_db():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        # Delete all items first to maintain foreign key integrity
        cursor.execute("DELETE FROM items")
        # Then delete all queries
        cursor.execute("DELETE FROM queries")
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def update_query_in_db(query_id, query, name):
    """
    Update an existing query in the database.

    Args:
        query_id (int): The ID of the query to update
        query (str): The new query URL
        name (str, optional): The new name for the query

    Returns:
        bool: True if the query was updated successfully, False otherwise
    """
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE queries SET query=?, query_name=? WHERE id=?",
            (query, name, query_id),
        )
        conn.commit()
        return True
    except (sqlite3.Error, OSError):
        print_exc()
        return False
    finally:
        if conn:
            conn.close()


def add_to_allowlist(country):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO allowlist VALUES (?)", (country,))
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def remove_from_allowlist(country):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM allowlist WHERE country=?", (country,))
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def get_allowlist():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM allowlist")
        # Get list of countries
        countries = [country[0] for country in cursor.fetchall()]
        # Return 0 if there are no countries in the allowlist
        if not countries:
            return 0
        return countries
    finally:
        if conn:
            conn.close()


def clear_allowlist():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM allowlist")
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def get_parameter(key):
    """Return a saved setting; database failures are not missing settings.

    Process supervision must not stop a healthy worker merely because SQLite
    is temporarily unavailable. Let its next scheduled check retry the read.
    """
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM parameters WHERE key=?", (key,))
        result = cursor.fetchone()
        return result[0] if result else None
    finally:
        if conn:
            conn.close()


def set_parameter(key, value):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("UPDATE parameters SET value=? WHERE key=?", (value, key))
        conn.commit()
    except (sqlite3.Error, OSError):
        print_exc()
    finally:
        if conn:
            conn.close()


def get_all_parameters():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM parameters")
        return {row[0]: row[1] for row in cursor.fetchall()}
    except (sqlite3.Error, OSError):
        print_exc()
        return {}
    finally:
        if conn:
            conn.close()


def get_items(limit=50, query=None):
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        if query:
            # Get the query_id for the given query
            cursor.execute("SELECT id FROM queries WHERE query=?", (query,))
            result = cursor.fetchone()
            if result:
                query_id = result[0]
                # Get items with the matching query_id
                cursor.execute(
                    "SELECT i.item, i.title, i.price, i.currency, i.timestamp, q.query, i.photo_url, q.query_name FROM items i JOIN queries q ON i.query_id = q.id WHERE i.query_id=? ORDER BY i.timestamp DESC LIMIT ?",
                    (query_id, limit),
                )
            else:
                return []
        else:
            # Join with queries table to get the query text
            cursor.execute(
                "SELECT i.item, i.title, i.price, i.currency, i.timestamp, q.query, i.photo_url, q.query_name FROM items i JOIN queries q ON i.query_id = q.id ORDER BY i.timestamp DESC LIMIT ?",
                (limit,),
            )
        return cursor.fetchall()
    except (sqlite3.Error, OSError):
        print_exc()
        return []
    finally:
        if conn:
            conn.close()


def get_total_items_count():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM items")
        return cursor.fetchone()[0]
    except (sqlite3.Error, OSError):
        print_exc()
        return 0
    finally:
        if conn:
            conn.close()


def get_total_queries_count():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM queries")
        return cursor.fetchone()[0]
    except (sqlite3.Error, OSError):
        print_exc()
        return 0
    finally:
        if conn:
            conn.close()


def get_last_found_item():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT i.item, i.title, i.price, i.currency, i.timestamp, q.query, i.photo_url FROM items i JOIN queries q ON i.query_id = q.id ORDER BY i.timestamp DESC LIMIT 1"
        )
        return cursor.fetchone()
    except (sqlite3.Error, OSError):
        print_exc()
        return None
    finally:
        if conn:
            conn.close()


def get_items_per_day():
    conn = None
    try:
        conn = _connect()
        cursor = conn.cursor()

        # Get total items
        cursor.execute("SELECT COUNT(*) FROM items")
        total_items = cursor.fetchone()[0]

        if total_items == 0:
            return 0

        # Get earliest and latest timestamps
        cursor.execute("SELECT MIN(timestamp), MAX(timestamp) FROM items")
        min_timestamp, max_timestamp = cursor.fetchone()

        # Calculate number of days (add 1 to include both start and end days)
        import datetime

        min_date = datetime.datetime.fromtimestamp(
            min_timestamp, datetime.timezone.utc
        ).date()
        max_date = datetime.datetime.fromtimestamp(
            max_timestamp, datetime.timezone.utc
        ).date()
        days_diff = (max_date - min_date).days + 1

        # Ensure at least 1 day to avoid division by zero
        days_diff = max(1, days_diff)

        # Calculate items per day
        return round(total_items / days_diff, 1)
    except (sqlite3.Error, OSError):
        print_exc()
        return 0
    finally:
        if conn:
            conn.close()
