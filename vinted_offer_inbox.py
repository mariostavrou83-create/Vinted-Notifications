"""Recover verified existing inquiries without creating chats or sending offers."""
import logging
import time
from collections import Counter
from contextlib import closing

from search_settings import connection
import vinted_seller as buyer

logger = logging.getLogger(__name__)


def read_inbox(client, max_pages=25):
    rows, cursors = [], set()
    cursor = None
    deadline = time.monotonic() + 60
    for page in range(min(max_pages, 25)):
        data = client.request("GET", "/messaging/main/inbox", **({"params": {"next_cursor": cursor}} if cursor else {}))
        batch = data.get("conversations") if isinstance(data, dict) else None
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError("Unexpected inbox page")
        rows.extend(batch[:500-len(rows)])
        pagination = data.get("pagination") or {}
        if not isinstance(pagination, dict):
            raise ValueError("Unexpected inbox pagination")
        cursor = pagination.get("next_cursor")
        if pagination.get("has_next") is not True or len(rows) >= 500 or time.monotonic() >= deadline:
            break
        if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in cursors:
            break
        cursors.add(cursor)
        if page + 1 < min(max_pages, 25):
            time.sleep(1)
    logger.info("Vinted existing inbox scan: pages=%s rows=%s", page + 1, len(rows))
    return {"conversations": rows, "pagination": pagination}


def cache_existing(client, rows, jobs):
    from vinted_offer_inquiries import checked_inquiry, conversation_id
    from vinted_offers import OfferCheck, identifier
    outcomes = Counter()
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("conversation_type") != "inquiry":
            continue
        info, users = row.get("data"), row.get("opposite_users")
        items = info.get("inventory_items") if isinstance(info, dict) else None
        if not (isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
                and isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict)
                and isinstance(users[0].get("data"), dict)):
            continue
        pair = (identifier(items[0].get("id")), identifier(users[0]["data"].get("id")))
        job, cid = jobs.get(pair), conversation_id(row.get("id"))
        if not job or not cid or job["id"] in seen:
            continue
        seen.add(job["id"])
        if not client._verified_session or client._verified_session[0] != job["account_id"]:
            raise buyer.BuyerError("The selling account changed", reason="account_changed")
        try:
            _, transaction = checked_inquiry(client.request("GET", "/messaging/main/conversations/" + cid), cid, job)
        except OfferCheck as exc:
            outcomes[exc.reason if exc.reason in {"existing_offer", "closed_conversation", "recipient", "shape"} else "other"] += 1
            continue
        with closing(connection()) as conn, conn:
            result = conn.execute(
                "UPDATE vinted_offer_jobs SET conversation_id=?,transaction_id=? WHERE id=? "
                "AND account_id=? AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1) "
                "AND status IN ('queued','ready') AND conversation_id IS NULL AND offer_id IS NULL AND sent_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events WHERE job_id=? AND action='sending')",
                (cid, transaction, job["id"], job["account_id"], job["id"]))
            if result.rowcount:
                conn.execute("INSERT INTO vinted_offer_events(happened,action,reason,job_id) VALUES (?,'inbox_recovery','verified_existing_inquiry',?)",
                             (time.time(), job["id"]))
                outcomes["cached"] += 1
    return dict(outcomes)


def probe_once():
    marker = "offer_inbox_recovery_v2"
    with closing(connection()) as conn, conn:
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone():
            return
        conn.execute("INSERT INTO parameters(key,value) VALUES (?,?)", (marker, "started"))
        jobs = {(r["item_id"], r["recipient_id"]): dict(r) for r in conn.execute(
            "SELECT * FROM vinted_offer_jobs WHERE status IN ('queued','ready') AND conversation_id IS NULL "
            "AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1)"
        )}
        pairs = set(jobs)
    client = None
    stage = "session_lock"
    try:
        with buyer.exclusive(wait_seconds=30):
            stage = "identity"
            client = buyer.connected_client(solve_challenges=False)
            stage = "inbox_read"
            data = read_inbox(client)
            rows = data.get("conversations") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) > 500:
                logger.info("Vinted offer inbox probe: valid_rows=False")
                return
            logger.info("Vinted existing inquiry recovery: outcomes=%s", cache_existing(client, rows, jobs))
            matches = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                info = row.get("data") or {}
                users = row.get("opposite_users") or []
                items = info.get("inventory_items") or [] if isinstance(info, dict) else []
                if len(users) == 1 and len(items) == 1:
                    user = users[0].get("data", {}) if isinstance(users[0], dict) else {}
                    item = items[0] if isinstance(items[0], dict) else {}
                    matches += (str(item.get("id")), str(user.get("id"))) in pairs
            first = rows[0] if rows and isinstance(rows[0], dict) else {}
            info = first.get("data") or {}
            inventory = info.get("inventory_items", []) if isinstance(info, dict) else []
            first_item = inventory[0] if isinstance(inventory, list) and inventory else None
            users = first.get("opposite_users", [])
            first_user = users[0] if isinstance(users, list) and users else None
            user_data = first_user.get("data") if isinstance(first_user, dict) else None
            logger.info("Vinted inbox shape: inventory_type=%s item_fields=%s user_fields=%s user_data_fields=%s cursor_type=%s",
                        type(inventory).__name__, ",".join(sorted(first_item)) if isinstance(first_item, dict) else type(first_item).__name__,
                        ",".join(sorted(first_user)) if isinstance(first_user, dict) else type(first_user).__name__,
                        ",".join(sorted(user_data)) if isinstance(user_data, dict) else type(user_data).__name__,
                        type((data.get("pagination") or {}).get("next_cursor")).__name__)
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
