"""Read existing chats for queued favourites. Never create chats or send offers."""
import logging
import time
from collections import Counter, defaultdict
from contextlib import closing

from search_settings import connection
from vinted_accounts import seller_table
from vinted_offer_inquiries import checked_inquiry, conversation_id
import vinted_seller as buyer

logger = logging.getLogger(__name__)
RECENT_GAP = 90
HISTORY_GAP = 30
HISTORY_PAGES = 50


def _page(client, cursor=None):
    from vinted_offers import OfferCheck

    options = {"params": {"next_cursor": cursor}} if cursor else {}
    data = client.request("GET", "/messaging/main/inbox", **options)
    rows = data.get("conversations") if isinstance(data, dict) else None
    pagination = data.get("pagination", {}) if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > 100 or not isinstance(pagination, dict):
        raise OfferCheck("shape", pause=True)
    return rows, pagination


def _next(pagination):
    cursor = pagination.get("next_cursor")
    if (pagination.get("has_next") is True and isinstance(cursor, str)
            and 0 < len(cursor) <= 4096 and cursor.isprintable()):
        return cursor
    return None


def read_inbox(client, max_pages=25):
    """Bounded diagnostic helper. The running worker reads one page per tick."""
    rows, cursors, pagination = [], set(), {}
    cursor = None
    deadline = time.monotonic() + 60
    for page in range(min(max_pages, 25)):
        batch, pagination = _page(client, cursor)
        rows.extend(batch[:500-len(rows)])
        cursor = _next(pagination)
        if not cursor or cursor in cursors or len(rows) >= 500 or time.monotonic() >= deadline:
            break
        cursors.add(cursor)
        if page + 1 < min(max_pages, 25):
            time.sleep(1)
    return {"conversations": rows, "pagination": pagination}


def _candidates(rows):
    """Yield only a one-to-one match. A summary alone never authorizes a send."""
    from vinted_offers import identifier

    by_pair, by_chat = defaultdict(set), defaultdict(set)
    excluded = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        info, users = row.get("data"), row.get("opposite_users")
        items = info.get("inventory_items") if isinstance(info, dict) else None
        if not (isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
                and isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict)
                and isinstance(users[0].get("data"), dict)):
            continue
        pair = (identifier(items[0].get("id")), identifier(users[0]["data"].get("id")))
        if not all(pair):
            continue
        cid = conversation_id(row.get("id"))
        last = row.get("last_message")
        if last is None:
            last = {}
        content = last.get("data", {}) if isinstance(last, dict) else None
        if (not cid or row.get("conversation_type") != "inquiry"
                or info.get("current_user_side", "seller") != "seller"
                or row.get("allow_reply", True) is not True
                or items[0].get("is_deleted", False) is not False
                or not isinstance(content, dict)
                or content.get("entity_type") in ("offer_message", "offer_request_message")):
            excluded.add(pair)
        by_pair[pair].add(cid)
        by_chat[cid].add(pair)
    for pair, ids in by_pair.items():
        if pair not in excluded and len(ids) == 1:
            cid = next(iter(ids))
            if len(by_chat[cid]) == 1:
                yield pair, cid


def _require_account(client, account):
    if not account or not client._verified_session or client._verified_session[0] != account:
        raise buyer.BuyerError("The selling account changed", reason="account_changed")


def _store(conn, job, cid, transaction, config, now):
    """Compare the job and settings again after the read, including owner pauses."""
    result = conn.execute(
        f"""UPDATE vinted_offer_jobs SET conversation_id=?,transaction_id=?
        WHERE id=? AND item_id=? AND recipient_id=? AND account_id=? AND recipient_id<>account_id
        AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1 AND mode=? AND revision=?)
        AND account_id=(SELECT user_id FROM {seller_table('vinted_buyer', conn)} WHERE id=1 AND length(session)>0)
        AND status IN ('queued','ready') AND conversation_id IS NULL AND transaction_id IS NULL
        AND offer_id IS NULL AND sent_at IS NULL AND reason NOT IN ('vinted_handoff','cancelled')
        AND NOT EXISTS (SELECT 1 FROM vinted_offer_events WHERE job_id=?
            AND action IN ('sending','uncertain','sent','opened_on_vinted'))
        AND NOT EXISTS (SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND conversation_id=?)""",
        (cid, transaction, job["id"], job["item_id"], job["recipient_id"], config["account_id"],
         config["mode"], config["revision"], job["id"], config["account_id"], cid))
    if result.rowcount:
        reason = "verified_existing_inquiry" if transaction else "existing_inquiry_candidate"
        conn.execute("INSERT INTO vinted_offer_events(happened,action,reason,job_id) VALUES (?,'inbox_recovery',?,?)",
                     (now, reason, job["id"]))
    return result.rowcount


def cache_existing(client, rows, jobs):
    """Check full details for a bounded manual recovery before linking an inquiry."""
    from vinted_offers import OfferCheck, state

    config = state()
    outcomes = Counter()
    for pair, cid in _candidates(rows):
        job = jobs.get(pair)
        if not job or config["mode"] == "paused" or config["account_id"] != job["account_id"]:
            continue
        _require_account(client, job["account_id"])
        try:
            _, transaction = checked_inquiry(client.request("GET", "/messaging/main/conversations/" + cid), cid, job)
        except OfferCheck as exc:
            outcomes[exc.reason] += 1
            continue
        with closing(connection()) as conn, conn:
            if _store(conn, job, cid, transaction, config, time.time()):
                outcomes["cached"] += 1
    return dict(outcomes)


class InboxScan:
    """Check recent chats regularly, interleaving one bounded pass through older pages."""
    def __init__(self):
        self.key = None
        self.recent_at = self.history_at = 0
        self.cursor = None
        self.seen = set()

    def due(self, config, now):
        return config["mode"] == "inbox" and (
            self.key != (config["account_id"], config["revision"])
            or now >= self.recent_at or (self.cursor is not None and now >= self.history_at)
        )

    def scan(self, client, config, now):
        from vinted_offers import history_cutoff

        if not self.due(config, now):
            return 0
        account = config["account_id"]
        _require_account(client, account)
        key = (account, config["revision"])
        first = self.key != key
        recent = first or now >= self.recent_at
        cursor = None if recent else self.cursor
        with closing(connection()) as conn:
            jobs = {(row["item_id"], row["recipient_id"]): row for row in conn.execute(
                """SELECT id,item_id,recipient_id FROM vinted_offer_jobs
                WHERE account_id=? AND status IN ('queued','ready') AND liked_at>=?
                AND conversation_id IS NULL AND transaction_id IS NULL AND sent_at IS NULL AND offer_id IS NULL""",
                (account, history_cutoff(config, now)))}
        if jobs:
            rows, pagination = _page(client, cursor)
        else:
            rows, pagination = [], {}
        _require_account(client, account)
        cached = 0
        with closing(connection()) as conn, conn:
            for pair, cid in _candidates(rows):
                if pair in jobs:
                    cached += _store(conn, jobs[pair], cid, None, config, now)
        if first:
            self.key = key
            self.seen.clear()
        if recent:
            self.recent_at = now + RECENT_GAP
        if first or not recent:
            following = _next(pagination)
            self.cursor = following if following not in self.seen and len(self.seen) < HISTORY_PAGES - 1 else None
            if self.cursor:
                self.seen.add(self.cursor)
            self.history_at = now + HISTORY_GAP
        if rows:
            logger.info("Vinted offer inbox: recent=%s rows=%s linked=%s", recent, len(rows), cached)
        return cached
