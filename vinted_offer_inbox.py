"""Bounded read-only check for reusable seller inquiry conversations."""
import logging
from contextlib import closing

from search_settings import connection
import vinted_seller as buyer

logger = logging.getLogger(__name__)


def probe_once():
    marker = "offer_inbox_read_probe_v1"
    with closing(connection()) as conn, conn:
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone():
            return
        conn.execute("INSERT INTO parameters(key,value) VALUES (?,?)", (marker, "started"))
        pairs = {(r[0], r[1]) for r in conn.execute(
            "SELECT item_id,recipient_id FROM vinted_offer_jobs WHERE status IN ('queued','ready') "
            "AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1)"
        )}
    client = None
    try:
        with buyer.exclusive():
            client = buyer.connected_client(solve_challenges=False)
            data = client.request("GET", "/messaging/main/inbox")
            rows = data.get("conversations") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) > 100:
                logger.info("Vinted offer inbox probe: valid_rows=False")
                return
            matches = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                info = row.get("data") or {}
                users = row.get("opposite_users") or []
                items = info.get("items") or [] if isinstance(info, dict) else []
                if len(users) == 1 and len(items) == 1:
                    user = users[0].get("data", {}) if isinstance(users[0], dict) else {}
                    item = items[0] if isinstance(items[0], dict) else {}
                    matches += (str(item.get("inventory_item_id")), str(user.get("id"))) in pairs
            first = rows[0] if rows and isinstance(rows[0], dict) else {}
            info = first.get("data") or {}
            logger.info("Vinted offer inbox probe: rows=%s matching_pairs=%s row_fields=%s data_fields=%s has_next=%s",
                        len(rows), matches, ",".join(sorted(first)),
                        ",".join(sorted(info)) if isinstance(info, dict) else "other",
                        (data.get("pagination") or {}).get("has_next") is True)
    except Exception as exc:
        logger.info("Vinted offer inbox probe stopped: error_type=%s http=%s", type(exc).__name__, getattr(exc, "status", None))
    finally:
        if client is not None:
            client.session.close()
