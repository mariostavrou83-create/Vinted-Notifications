"""Bounded read-only check for reusable seller inquiry conversations."""
import logging
from contextlib import closing

from search_settings import connection
import vinted_seller as buyer

logger = logging.getLogger(__name__)


def probe_once():
    marker = "offer_inbox_read_probe_v3"
    with closing(connection()) as conn, conn:
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone():
            return
        conn.execute("INSERT INTO parameters(key,value) VALUES (?,?)", (marker, "started"))
        pairs = {(r[0], r[1]) for r in conn.execute(
            "SELECT item_id,recipient_id FROM vinted_offer_jobs WHERE status IN ('queued','ready') "
            "AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1)"
        )}
    client = None
    stage = "session_lock"
    try:
        with buyer.exclusive(wait_seconds=30):
            stage = "identity"
            client = buyer.connected_client(solve_challenges=False)
            stage = "inbox_read"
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
        reason = getattr(exc, "reason", "other")
        reason = reason if reason in {"busy", "saved_session", "credentials", "forbidden", "network", "cooldown", "account_changed"} else "other"
        logger.info("Vinted offer inbox probe stopped: stage=%s error_type=%s http=%s reason=%s", stage, type(exc).__name__, getattr(exc, "status", None), reason)
    finally:
        if client is not None:
            client.session.close()
