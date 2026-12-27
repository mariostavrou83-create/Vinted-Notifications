"""Additive search preferences. No changes to URLs, watermarks or seen items."""

import json
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import db

SCHEMA_VERSION = "41"


def connection():
    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema():
    """Back up the real database before a one-time, transactional migration.

    Called in the parent before any child processes start. A failed backup or
    integrity check aborts startup; an existing deployment can be rolled back.
    """
    with closing(connection()) as conn:
        # Configure before child processes start, even when no schema upgrade
        # is needed. WAL lets pollers/dashboard reads continue while another
        # worker commits a short write; keep SQLite's FULL durability setting.
        journal = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if journal.lower() != "wal":
            raise RuntimeError("Database does not support concurrent WAL reads")
        version = conn.execute(
            "SELECT value FROM parameters WHERE key='msj_search_schema'"
        ).fetchone()
        if version and version[0] == SCHEMA_VERSION:
            from home_routing_store import install_schema
            install_schema(conn)
            return None
        directory = Path(db.DB_PATH).resolve().parent / "backups"
        directory.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = directory / f"before-search-controls-{stamp}.sqlite3"
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(backup)) as destination:
            conn.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Database backup failed integrity check")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            from home_routing_store import migrate as migrate_home_routing
            migrate_home_routing(conn)
            from vinted_offers import migrate as migrate_offers
            from vinted_order_messages import migrate as migrate_order_messages

            migrate_offers(conn)
            migrate_order_messages(conn)
            if version and version[0] == "40":
                conn.execute("UPDATE parameters SET value=? WHERE key='msj_search_schema'", (SCHEMA_VERSION,))
                return str(backup)
            if version and version[0] in {"37", "38", "39"}:
                from vinted_accounts import account_scope
                from vinted_connection_notices import migrate as migrate_notices

                if version[0] == "37":
                    from vinted_buyer import migrate_payment_watch

                    migrate_payment_watch(conn)
                for role in ("buyer", "seller"):
                    with account_scope(role):
                        migrate_notices(conn)
                from finder_connections import migrate as migrate_connections
                migrate_connections(conn)
                conn.execute("UPDATE parameters SET value=? WHERE key='msj_search_schema'", (SCHEMA_VERSION,))
                return str(backup)
            conn.execute("""CREATE TABLE IF NOT EXISTS search_preferences (
                query_id INTEGER PRIMARY KEY REFERENCES queries(id) ON DELETE CASCADE,
                reminder TEXT NOT NULL DEFAULT '',
                exclusions TEXT NOT NULL DEFAULT '[]'
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS search_filtered_items (
                query_id INTEGER NOT NULL REFERENCES queries(id) ON DELETE CASCADE,
                item TEXT NOT NULL,
                PRIMARY KEY(query_id, item)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS search_health (
                query_id INTEGER PRIMARY KEY REFERENCES queries(id) ON DELETE CASCADE,
                last_attempt REAL, last_success REAL, duration REAL,
                actual_interval REAL, failures INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT ''
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_items_item ON items(item)")
            conn.execute("""CREATE TABLE IF NOT EXISTS search_dashboard (
                query_id INTEGER PRIMARY KEY REFERENCES queries(id) ON DELETE CASCADE,
                paused INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
                reference_id TEXT, revision INTEGER NOT NULL DEFAULT 0,
                rebaseline INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_media (
                id TEXT PRIMARY KEY, image BLOB NOT NULL, telegram_file_id TEXT,
                created REAL NOT NULL)""")
            # Widen the existing table's CHECK constraint without altering
            # saved photo order or search identifiers. This runs inside the
            # backed-up migration transaction, before workers can read it.
            conn.execute("""CREATE TABLE search_reference_photos_v24 (
                query_id INTEGER NOT NULL REFERENCES queries(id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK(position BETWEEN 0 AND 7),
                media_id TEXT NOT NULL REFERENCES dashboard_media(id),
                PRIMARY KEY(query_id, position))""")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_reference_photos'"
            ).fetchone():
                conn.execute("""INSERT INTO search_reference_photos_v24
                    SELECT query_id,position,media_id FROM search_reference_photos""")
                conn.execute("DROP TABLE search_reference_photos")
            conn.execute(
                "ALTER TABLE search_reference_photos_v24 RENAME TO search_reference_photos"
            )
            # A sent alert keeps an immutable first/second collage pair even
            # when its search is edited later. The first page stays in the
            # existing dashboard_media image for legacy callers.
            conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_reference_pages (
                reference_id TEXT NOT NULL REFERENCES dashboard_media(id) ON DELETE CASCADE,
                page INTEGER NOT NULL CHECK(page=1),
                media_id TEXT NOT NULL REFERENCES dashboard_media(id),
                PRIMARY KEY(reference_id,page))""")
            # Earlier uploads only kept a flattened image. Preserve it as one
            # editable slot; future uploads retain each original separately.
            conn.execute("""INSERT INTO search_reference_photos
                SELECT d.query_id,0,d.reference_id FROM search_dashboard d
                JOIN dashboard_media m ON m.id=d.reference_id
                WHERE NOT EXISTS (SELECT 1 FROM search_reference_photos p
                    WHERE p.query_id=d.query_id)""")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS dashboard_auth (
                id INTEGER PRIMARY KEY CHECK(id=1), password_hash TEXT,
                setup_hash TEXT NOT NULL, session_key TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, window_start REAL NOT NULL DEFAULT 0)"""
            )
            conn.execute("""CREATE TABLE IF NOT EXISTS search_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS search_buying_guide (
                query_id INTEGER PRIMARY KEY REFERENCES queries(id) ON DELETE CASCADE,
                max_buy INTEGER, resale_low INTEGER, resale_high INTEGER,
                must_have TEXT NOT NULL DEFAULT '',
                folder_id INTEGER REFERENCES search_folders(id) ON DELETE SET NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS alert_outbox (
                item_id TEXT PRIMARY KEY,
                query_id INTEGER REFERENCES queries(id) ON DELETE SET NULL,
                search_name TEXT NOT NULL, content TEXT NOT NULL, url TEXT NOT NULL,
                title TEXT NOT NULL, price TEXT NOT NULL, currency TEXT NOT NULL,
                photo_url TEXT, reference_id TEXT, found_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0, telegram_message_id INTEGER,
                sent_at REAL, error TEXT NOT NULL DEFAULT '',
                photo_status TEXT NOT NULL DEFAULT 'none',
                photo_attempts INTEGER NOT NULL DEFAULT 0,
                photo_next_attempt REAL NOT NULL DEFAULT 0, photo_error TEXT NOT NULL DEFAULT '',
                lease_token TEXT, leased_until REAL NOT NULL DEFAULT 0,
                user_status TEXT NOT NULL DEFAULT 'new')""")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_delivery ON alert_outbox(status,next_attempt)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_photo ON alert_outbox(photo_status,photo_next_attempt)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_found ON alert_outbox(found_at DESC)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS delivery_runtime (key TEXT PRIMARY KEY,value REAL NOT NULL)"
            )
            conn.execute("""CREATE TABLE IF NOT EXISTS listing_frontiers (
                query_id INTEGER PRIMARY KEY REFERENCES queries(id) ON DELETE CASCADE,
                max_item_id INTEGER NOT NULL, last_check REAL NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS listing_checkpoints (
                minute INTEGER PRIMARY KEY, max_item_id INTEGER NOT NULL)""")
            # Seed the cutoff from existing history without rewriting any item.
            import time

            conn.execute(
                """INSERT OR IGNORE INTO listing_checkpoints
                SELECT ?,COALESCE(MAX(CAST(item AS INTEGER)),0) FROM items
                WHERE NOT EXISTS(SELECT 1 FROM listing_checkpoints)""",
                (int(time.time() / 60) - 21,),
            )
            from ebay_schema import migrate

            migrate(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS vinted_alert_details (
                item_id TEXT PRIMARY KEY REFERENCES alert_outbox(item_id) ON DELETE CASCADE,
                payload TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS telegram_photo_cards (
                platform TEXT NOT NULL, message_id INTEGER NOT NULL,
                item_id TEXT NOT NULL REFERENCES alert_outbox(item_id) ON DELETE CASCADE,
                reference_id TEXT, details TEXT NOT NULL,
                listing_file_id TEXT, example_file_id TEXT,
                view TEXT NOT NULL DEFAULT 'listing',
                PRIMARY KEY(platform,message_id))""")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_photo_cards_item ON telegram_photo_cards(item_id)"
            )
            conn.execute("""CREATE TABLE IF NOT EXISTS telegram_example_cache (
                bot_key TEXT NOT NULL, reference_id TEXT NOT NULL
                    REFERENCES dashboard_media(id) ON DELETE CASCADE,
                file_id TEXT NOT NULL,
                PRIMARY KEY(bot_key,reference_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS telegram_control_health (
                platform TEXT PRIMARY KEY, last_poll REAL, last_click REAL,
                last_success REAL, error TEXT NOT NULL DEFAULT '')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS ebay_photo_lookups (
                item_id TEXT PRIMARY KEY REFERENCES alert_outbox(item_id) ON DELETE CASCADE,
                attempted REAL NOT NULL)""")
            from keyword_candidates import migrate as migrate_candidates

            migrate_candidates(conn)
            from search_match_audit import migrate as migrate_match_audit

            migrate_match_audit(conn)
            from vinted_keywords import migrate

            migrate(conn)
            from vinted_buyer import migrate as migrate_buyer

            migrate_buyer(conn)
            from vinted_connection_notices import migrate as migrate_connection_notices

            migrate_connection_notices(conn)
            from finder_buy_guides import migrate as migrate_visual_guides

            migrate_visual_guides(conn)
            from vinted_home_activity import migrate as migrate_home_activity

            migrate_home_activity(conn)
            from vinted_home_guides import migrate as migrate_home_guides

            migrate_home_guides(conn)
            from vinted_accounts import migrate as migrate_accounts

            migrate_accounts(conn)
            from vinted_accounts import account_scope

            with account_scope("seller"):
                migrate_connection_notices(conn)
            from finder_connections import migrate as migrate_connections
            migrate_connections(conn)
            from vinted_budget import migrate as migrate_budgets

            migrate_budgets(conn)
            from vinted_offer_notices import migrate as migrate_offer_notices

            migrate_offer_notices(conn)
            conn.execute("""INSERT OR IGNORE INTO parameters
                VALUES ('vinted_single_message_alerts', '0')""")
            conn.execute(
                "INSERT OR REPLACE INTO parameters VALUES ('msj_search_schema', ?)",
                (SCHEMA_VERSION,),
            )
            # Mario requested faster checking. Upgrade the previous three-second
            # setting once, keeping intentionally slower intervals untouched.
            if not version or int(version[0]) <= 3:
                conn.execute(
                    "UPDATE parameters SET value='1' WHERE key='query_refresh_delay' AND value='3'"
                )
        from keyword_candidates import log_pending_boundary

        log_pending_boundary(conn)
        return str(backup)


def get_search(query_id):
    with closing(connection()) as conn:
        row = conn.execute(
            """SELECT q.id, q.query, q.last_item, q.query_name,
            COALESCE(p.reminder, '') AS reminder,
            COALESCE(p.exclusions, '[]') AS exclusions,
            COALESCE(d.paused, 0) AS paused, COALESCE(d.archived, 0) AS archived,
            COALESCE(d.rebaseline, 0) AS rebaseline, COALESCE(d.reference_id,vg.reference_id) reference_id,
            vg.guidance AS buying_advice, vg.display_name AS visual_guide_name, vg.style_alert_cap, hg.style_key AS home_style,
            COALESCE(d.revision, 0) AS revision,
            g.max_buy, g.resale_low, g.resale_high, COALESCE(g.must_have,'') AS must_have,
            g.folder_id, f.name AS folder_name, b.max_total AS vinted_max_total,
            COALESCE(b.postage_estimate,220) AS vinted_postage_estimate
            FROM queries q LEFT JOIN search_preferences p ON p.query_id=q.id
            LEFT JOIN search_dashboard d ON d.query_id=q.id
            LEFT JOIN search_buying_guide g ON g.query_id=q.id
            LEFT JOIN search_folders f ON f.id=g.folder_id
            LEFT JOIN vinted_search_budgets b ON b.query_id=q.id
            LEFT JOIN finder_buy_guides vg ON vg.query_id=q.id
            LEFT JOIN vinted_home_guides hg ON hg.query_id=q.id
            WHERE q.id=?""",
            (query_id,),
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["exclusions"] = json.loads(result["exclusions"])
    from vinted_keywords import rows

    result["vinted_variants"] = rows(query_id)
    result["vinted_keywords"] = [r["keyword"] for r in result["vinted_variants"]]
    from ebay_store import platform_details

    result.update(platform_details(query_id))
    return result


def active_queries(*, include_home=False):
    with closing(connection()) as conn:
        return [tuple(row) for row in conn.execute("""SELECT q.* FROM queries q
            LEFT JOIN search_dashboard d ON d.query_id=q.id
            LEFT JOIN search_platforms s ON s.query_id=q.id
            WHERE COALESCE(d.paused,0)=0 AND COALESCE(d.archived,0)=0
            AND COALESCE(s.vinted_enabled,1)=1 AND (? OR NOT EXISTS
                (SELECT 1 FROM vinted_home_guides hg WHERE hg.query_id=q.id))""", (include_home,))]


def processing_states(scheduler_ids=None):
    """Committed per-search frontiers for reusing unchanged catalogue pages.

    A frontier is written only after every item transaction succeeds. Unprimed
    searches and keyword alternatives must still reach the item extractor.
    """
    # A negative key identifies one keyword variant, never its parent.
    # Larger unbounded callers keep the original two complete queries.
    selected = scheduler_ids is not None and len(scheduler_ids) <= 800
    if selected and not scheduler_ids:
        return {}
    ordinary_ids = [q for q in scheduler_ids if q > 0] if selected else []
    variant_ids = [-q for q in scheduler_ids if q < 0] if selected else []

    def fetch(sql, key, ids):
        if not selected:
            return conn.execute(sql).fetchall()
        if not ids:
            return []
        return conn.execute(sql + " WHERE " + key + " IN (" + ",".join("?" for _ in ids) + ")", ids).fetchall()

    with closing(connection()) as conn:
        ordinary = fetch("""SELECT q.id AS scheduler_id, q.query AS url,
            COALESCE(d.revision,0) AS revision,
            (q.last_item IS NOT NULL AND COALESCE(d.rebaseline,0)=0
                AND f.query_id IS NOT NULL) AS primed,
            COALESCE(f.max_item_id,0) AS max_item_id
            FROM queries q LEFT JOIN search_dashboard d ON d.query_id=q.id
            LEFT JOIN listing_frontiers f ON f.query_id=q.id""", "q.id", ordinary_ids)
        variants = fetch("""SELECT -v.id AS scheduler_id, v.url,
            COALESCE(d.revision,0) AS revision, v.primed, v.max_item_id
            FROM vinted_keyword_variants v
            LEFT JOIN search_dashboard d ON d.query_id=v.query_id""", "v.id", variant_ids)
    return {row["scheduler_id"]: dict(row) for row in (*ordinary, *variants)}


def finish_baseline(query_id, url):
    with closing(connection()) as conn, conn:
        conn.execute(
            """UPDATE search_dashboard SET rebaseline=0 WHERE query_id=?
            AND EXISTS(SELECT 1 FROM queries WHERE id=? AND query=?)""",
            (query_id, query_id, url),
        )


def update_search(query_id, field, value):
    limits = {"query_name": 100, "reminder": 800}
    if field in limits:
        value = value.strip()
        if len(value) > limits[field]:
            raise ValueError(f"Please use at most {limits[field]} characters.")
    elif field == "exclusions":
        value = json.dumps(parse_exclusions(value), ensure_ascii=False)
    else:
        raise ValueError("Unknown search field")
    with closing(connection()) as conn, conn:
        if not conn.execute("SELECT 1 FROM queries WHERE id=?", (query_id,)).fetchone():
            raise ValueError("That search no longer exists. Use /queries.")
        if field == "query_name":
            conn.execute(
                "UPDATE queries SET query_name=? WHERE id=?", (value, query_id)
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO search_preferences(query_id) VALUES (?)",
                (query_id,),
            )
            conn.execute(
                f"UPDATE search_preferences SET {field}=? WHERE query_id=?",
                (value, query_id),
            )


def parse_exclusions(text):
    phrases = list(
        dict.fromkeys(
            phrase.strip()
            for phrase in re.split(r"[;\n]|\|\|\|", text)
            if phrase.strip()
        )
    )
    if len(phrases) > 60 or any(len(p) > 60 for p in phrases):
        raise ValueError("Use up to 60 phrases, each at most 60 characters.")
    if any(not tokens(p) for p in phrases):
        raise ValueError("Each exclusion must contain a word.")
    return phrases


def tokens(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())


def excluded_by(title, phrases):
    """Case-insensitive whole words/phrases; hyphens act like spaces."""
    words = tokens(title)
    for phrase in phrases:
        needle = tokens(phrase)
        if needle and any(
            words[i : i + len(needle)] == needle
            for i in range(len(words) - len(needle) + 1)
        ):
            return phrase
    return None


def filtered_ids(query_id, item_ids=None):
    if item_ids is not None and not item_ids:
        return set()
    with closing(connection()) as conn:
        sql = "SELECT item FROM search_filtered_items WHERE query_id=?"
        params = [query_id]
        if item_ids is not None:
            sql += " AND item IN (" + ",".join("?" for _ in item_ids) + ")"
            params.extend(str(item) for item in item_ids)
        return {row[0] for row in conn.execute(sql, params)}


def remember_filtered(query_id, item_ids, *, conn=None):
    if not item_ids:
        return
    if conn is None:
        with closing(connection()) as opened, opened:
            return remember_filtered(query_id, item_ids, conn=opened)
    identities = tuple(dict.fromkeys(str(item_id) for item_id in item_ids))
    present = set()
    # Keep every query bounded even if a larger catalogue batch is supplied.
    for start in range(0, len(identities), 500):
        chunk = identities[start:start + 500]
        present.update(
            row[0] for row in conn.execute(
                "SELECT item FROM search_filtered_items WHERE query_id=? AND item IN ("
                + ",".join("?" for _ in chunk) + ")",
                (query_id, *chunk),
            )
        )
    missing = [(query_id, identity) for identity in identities if identity not in present]
    # An unchanged heartbeat must not reserve SQLite's writer for repeated
    # INSERT OR IGNOREs. Races remain safe: new inserts are still idempotent.
    if missing and conn.execute("SELECT 1 FROM queries WHERE id=?", (query_id,)).fetchone():
        conn.executemany(
            """INSERT OR IGNORE INTO search_filtered_items
            SELECT ?,? WHERE EXISTS(SELECT 1 FROM queries WHERE id=?)""",
            [(owner, identity, owner) for owner, identity in missing],
        )


def record_health(
    query_id, attempted, duration, actual_interval, error="", *, conn=None
):
    if conn is None:
        with closing(connection()) as opened, opened:
            return record_health(
                query_id, attempted, duration, actual_interval, error, conn=opened
            )
    if not conn.execute("SELECT 1 FROM queries WHERE id=?", (query_id,)).fetchone():
        return
    conn.execute(
        """INSERT INTO search_health
            (query_id, last_attempt, last_success, duration, actual_interval, failures, error)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(query_id) DO UPDATE SET
            last_attempt=excluded.last_attempt,
            last_success=COALESCE(excluded.last_success, search_health.last_success),
            duration=excluded.duration, actual_interval=excluded.actual_interval,
            failures=CASE WHEN excluded.error='' THEN 0 ELSE search_health.failures+1 END,
            error=excluded.error""",
        (
            query_id,
            attempted,
            None if error else attempted + duration,
            duration,
            actual_interval,
            int(bool(error)),
            error,
        ),
    )


def health_rows():
    with closing(connection()) as conn:
        return [dict(row) for row in conn.execute("""SELECT q.id, h.* FROM queries q
            LEFT JOIN search_health h ON q.id=h.query_id ORDER BY q.id""")]


def listing_cutoff(query_id, item_ids, now):
    """Conservative ID-order heuristic when Vinted omits creation dates.

    Existing IDs do not become new when the price changes. The per-search
    frontier rejects resurfaced lower IDs; a shared twenty-minute frontier
    catches old IDs entering a quiet search's price range for the first time.
    After a long search outage, its first page is quiet to avoid stale alerts.
    """
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT * FROM listing_frontiers WHERE query_id=?", (query_id,)
        ).fetchone()
        global_floor = conn.execute(
            "SELECT COALESCE(MAX(max_item_id),0) FROM listing_checkpoints WHERE minute<=?",
            (int((now - 1200) / 60),),
        ).fetchone()[0]
    floor = max(global_floor, row["max_item_id"] if row else 0)
    if row and now - row["last_check"] > 1200:
        floor = max([floor] + [int(i) for i in item_ids if str(i).isdigit()])
    return floor


def remember_listing_frontier(query_id, item_ids, now, *, conn=None):
    """Only advance after the whole batch's alert transactions succeeded."""
    if conn is None:
        with closing(connection()) as opened, opened:
            return remember_listing_frontier(query_id, item_ids, now, conn=opened)
    maximum = max([0] + [int(i) for i in item_ids if str(i).isdigit()])
    conn.execute(
        """INSERT INTO listing_frontiers VALUES (?,?,?) ON CONFLICT(query_id)
        DO UPDATE SET max_item_id=MAX(max_item_id,excluded.max_item_id),last_check=excluded.last_check""",
        (query_id, maximum, now),
    )
    global_max = conn.execute(
        "SELECT COALESCE(MAX(max_item_id),0) FROM listing_checkpoints"
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO listing_checkpoints VALUES (?,?) ON CONFLICT(minute)
        DO UPDATE SET max_item_id=excluded.max_item_id
        WHERE listing_checkpoints.max_item_id<excluded.max_item_id""",
        (int(now / 60), max(maximum, global_max)),
    )
    # Retain the last old checkpoint as the boundary, plus the recent window.
    conn.execute(
        """DELETE FROM listing_checkpoints WHERE minute <
        (SELECT MAX(minute) FROM listing_checkpoints WHERE minute<=?)""",
        (int((now - 1200) / 60),),
    )
