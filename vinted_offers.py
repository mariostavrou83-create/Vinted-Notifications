"""Persistent, paced seller offers. Independent of catalogue polling and buying.

Only favourite notifications with explicit item/recipient IDs are eligible.
No free-text messages, purchases, offer acceptance, challenge solving or replay
of uncertain writes is performed here. Network calls never hold a SQLite write
transaction. The existing account lock protects encrypted session rotations.
"""

import calendar
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests

import vinted_seller as buyer
from search_settings import connection
from vinted_accounts import seller_role, seller_table as account_table, seller_verified_after
from vinted_buyer_priority import yield_to_purchase
from vinted_offer_inquiries import checked_inquiry, conversation_id
from vinted_home_handoff import InquiryGrace

logger = logging.getLogger(__name__)
SEND_GAP = 180
LIKE_DELAY = 300
CHAT_SETUP_MARGIN = 30
SCAN_GAP = 60
PAGE_GAP = 5
PAGE_SIZE = 20
LEASE_SECONDS = 120
SEND_MODES = {"live", "inbox"}
MODES = {"paused", "preview"} | SEND_MODES
ROUNDINGS = {"half_pound", "penny"}
HISTORIES = {"today", "new", "all", "three_months"}

MESSAGES = {
    "account": "Connect and verify your Vinted account in Connections.",
    "account_changed": "The connected account changed. Review Offers before restarting.",
    "auth": "Vinted needs account attention. Check Connections and Vinted before restarting.",
    "cookie_scope": "The saved access cookie does not apply to Vinted's offers service. Reconnect using the original browser cookie details in Connections.",
    "restricted": "Vinted refused this action. Offers are paused; check your account on Vinted.",
    "cooldown": "Waiting for Vinted's requested cooldown.",
    "network": "The connection failed before an offer was sent. The queue will check again later.",
    "shape": "Vinted returned an unfamiliar response. Offers are paused for review.",
    "uncertain": "Vinted did not confirm this offer. Check the conversation on Vinted; it will not be retried automatically.",
    "unavailable": "The item is sold, reserved, hidden or unavailable.",
    "not_owned": "Vinted did not confirm that this item belongs to your connected account.",
    "price": "A valid GBP price could not be confirmed, or the discounted price is below £1.",
    "browser_retry": "The cloud browser timed out before opening this chat. MSJ will check it again automatically.",
    "chat_timeout": "Skipped because this chat timed out before an offer was sent. Other offers will continue.",
    "inquiry_review": "Vinted did not confirm this chat. It is held for review so other offers can continue.",
    "incomplete_history": "Skipped because the full negotiation history was unavailable.",
    "existing_offer": "This conversation already contains an offer or negotiation.",
    "recipient": "The conversation did not confirm the expected item, seller and recipient.",
    "cancelled": "Removed from the queue by you.",
    "stale": "Settings changed while this item was being checked. It will be checked again.",
    "inventory": "Checking your wardrobe for this item.",
    "inventory_missing": "This item was not in the current wardrobe response. Active listings are checked again automatically.",
    "listing_check": "Waiting to verify this listing again. Other offers continue normally.",
    "closed_conversation": "This buyer's transaction is already paid, completed, cancelled or unavailable.",
    "crash": "The worker restarted during this send. Check Vinted; it will not be retried automatically.",
    "outside_history": "This favourite is outside your selected history period.",
}


class OfferCheck(ValueError):
    def __init__(self, reason, *, pause=False):
        self.reason = reason
        self.pause = pause
        super().__init__(MESSAGES.get(reason, MESSAGES["shape"]))


class InventoryPending(ValueError):
    """One wardrobe page per tick keeps account work bounded."""


def _storage_busy(exc):
    """Recognize only SQLite's transient lock errors, including extended codes."""
    code = getattr(exc, "sqlite_errorcode", None)
    if type(code) is int:
        return code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    # Synthetic exceptions and older Python versions may omit the numeric code.
    return str(exc) in ("database is locked", "database table is locked")


class SellerItems:
    """Use the current wardrobe API plus the existing verified listing parser.

    The former UK item-detail API returns 404. A wardrobe record confirms the
    item's active/closed state even when can_buy=False because we are its owner.
    The canonical listing page confirms seller and restrictions. Its current
    price takes precedence when present; seller views that omit it use the
    separately verified, at-most-60-second-old owned wardrobe price.
    No refusal causes a route switch, anonymous read, or challenge retry.
    """

    def __init__(self, clock):
        self.clock = clock
        self.account = None
        self.rows = {}
        self.page = 1
        self.complete = False
        self.expires = 0

    def read(self, client, job):
        now = self.clock()
        # An unfinished wardrobe is stale too. Otherwise a newly listed item
        # can be absent from an old first page plus a fresh final page forever.
        if self.account != job["account_id"] or self.expires < now:
            self.account, self.rows, self.page = job["account_id"], {}, 1
            self.complete = False
        if job["item_id"] not in self.rows and not self.complete:
            data = client.request(
                "GET",
                f"/api/v2/wardrobe/{self.account}/items?page={self.page}&per_page=96&order=relevance",
            )
            rows = data.get("items") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) > 96:
                raise OfferCheck("shape", pause=True)
            for item in rows:
                if isinstance(item, dict) and identifier(item.get("id")):
                    self.rows[identifier(item["id"])] = (item, now)
            if len(self.rows) > 10000 or self.page > 200:
                raise OfferCheck("shape", pause=True)
            self.page += 1
            self.complete = wardrobe_page_complete(data, rows, self.page - 1)
            self.expires = now + 60
        found = self.rows.get(job["item_id"])
        if not found:
            if self.complete:
                raise OfferCheck("inventory_missing")
            raise InventoryPending()
        record, checked = found
        if checked < now - 60:
            self.account = None
            raise InventoryPending()
        # Ownership must be explicit on both records. Do not infer it merely
        # because a recommendation appeared in the wardrobe response.
        checked_item({"item": record}, job, "penny")
        yield_to_purchase()
        data = client.listing_page(
            buyer.BASE + "/items/" + job["item_id"], job["item_id"], for_offer=True
        )
        current = data.get("item") if isinstance(data, dict) else None
        if (
            not isinstance(current, dict)
            or identifier(current.get("id")) != job["item_id"]
            or identifier(current.get("user_id")) != job["account_id"]
        ):
            raise OfferCheck("not_owned")
        if any(
            type(current.get(flag)) is not bool for flag in ("is_reserved", "is_hidden")
        ):
            raise OfferCheck("shape", pause=True)
        return {
            "item": {
                **record,
                **current,
                "user": {"id": job["account_id"]},
                "title": record.get("title", "Vinted item"),
            }
        }


def wardrobe_page_complete(data, rows, page):
    """Respect server pagination even when it caps the requested page size."""
    pagination = data.get("pagination")
    if isinstance(pagination, dict):
        total = pagination.get("total_pages")
        if type(total) is int and total >= 0:
            return not rows or page >= total
        per_page = pagination.get("per_page")
        if type(per_page) is int and 0 < per_page <= 96:
            return len(rows) < per_page
    return len(rows) < 96


def recover_available_items(rows, config, now):
    """Recheck availability skips only after a fresh, owned, sellable listing.

    This never sends. The normal worker must still validate the canonical
    listing, buyer and conversation. Each old skip is recovered at most once,
    and any previous send attempt permanently excludes it from recovery.
    """
    active = []
    for item in rows:
        item_id = identifier(item.get("id")) if isinstance(item, dict) else None
        if not item_id:
            continue
        try:
            checked_item({"item": item},
                         {"item_id": item_id, "account_id": config["account_id"]},
                         config["rounding"])
        except OfferCheck:
            continue
        active.append(item_id)
    if not active:
        return active, []
    recovered = []
    with closing(connection()) as conn, conn:
        fresh = conn.execute(
            "SELECT account_id,mode,revision FROM vinted_offer_settings WHERE id=1"
        ).fetchone()
        if (fresh["account_id"] != config["account_id"] or fresh["mode"] == "paused"
                or fresh["revision"] != config["revision"]):
            return active, []
        candidates = conn.execute(
            "SELECT id,item_id FROM vinted_offer_jobs WHERE account_id=? "
            "AND item_id IN (" + ",".join("?" for _ in active) + ") "
            "AND status='skipped' AND reason IN ('unavailable','inventory_missing') "
            "AND offer_id IS NULL AND sent_at IS NULL AND liked_at>=? "
            "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e "
            "WHERE e.job_id=vinted_offer_jobs.id "
            "AND e.action IN ('sending','availability_recheck'))",
            (config["account_id"], *active, history_cutoff(config, now)),
        ).fetchall()
        # No write transaction at all when there is nothing to recover.
        if candidates:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT account_id,mode,revision FROM vinted_offer_settings WHERE id=1"
            ).fetchone()
            if (fresh["account_id"] != config["account_id"] or fresh["mode"] == "paused"
                    or fresh["revision"] != config["revision"]):
                return active, []
            for row in candidates:
                changed = conn.execute(
                    "UPDATE vinted_offer_jobs SET status='queued',reason='',lease_until=0 "
                    "WHERE id=? AND status='skipped' "
                    "AND reason IN ('unavailable','inventory_missing') "
                    "AND offer_id IS NULL AND sent_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e "
                    "WHERE e.job_id=vinted_offer_jobs.id "
                    "AND e.action IN ('sending','availability_recheck'))", (row["id"],)
                ).rowcount
                if changed:
                    event(conn, "availability_recheck", job_id=row["id"], now=now)
                    recovered.append(dict(row))
    for row in recovered:
        logger.info("Vinted offers availability recovered: queue_id=%s item_id=%s",
                    row["id"], row["item_id"])
    return active, recovered


class WardrobeCoverage:
    """Check all wardrobe pages, with one read per tick and ten-minute cycles."""

    def __init__(self):
        self.account = None
        self.page = 1
        self.next_scan = 0
        self.seen = set()
        self.active = set()
        self.recovered = 0
        self.audit = True

    def scan(self, client, config, now):
        import os
        import json

        if self.account != config["account_id"]:
            self.__init__()
            self.account = config["account_id"]
        if now < self.next_scan:
            return
        if self.page == 1:
            self.seen, self.active, self.recovered = set(), set(), 0
        yield_to_purchase()
        data = client.request("GET", f"/api/v2/wardrobe/{self.account}/items"
                              f"?page={self.page}&per_page=96&order=relevance")
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > 96:
            raise OfferCheck("shape", pause=True)
        active, recovered = recover_available_items(rows, config, now)
        self.active.update(active)
        self.recovered += len(recovered)
        self.seen.update(identifier(r.get("id")) for r in rows if isinstance(r, dict)
                         and identifier(r.get("id")))
        if len(self.seen) > 10000 or self.page > 200:
            raise OfferCheck("shape", pause=True)
        if self.audit and os.environ.get("MSJ_OFFER_AUDIT_TITLE"):
            for item in rows:
                if not isinstance(item, dict) or identifier(item.get("id")) not in active:
                    continue
                evidence = {"item_id": identifier(item["id"]),
                            "title": str(item.get("title", ""))[:160]}
                for key in ("favourite_count", "favourites_count", "view_count"):
                    if type(item.get(key)) is int:
                        evidence[key] = item[key]
                logger.info("Vinted offer active listing: %s", json.dumps(evidence))
        complete = wardrobe_page_complete(data, rows, self.page)
        logger.info("Vinted offers wardrobe coverage: page=%s rows=%s complete=%s active=%s recovered=%s",
                    self.page, len(rows), complete, len(self.active), self.recovered)
        self.page = 1 if complete else self.page + 1
        self.next_scan = now + (600 if complete else PAGE_GAP)
        if complete:
            self.audit = False


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_offer_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL DEFAULT 'paused',
        rounding TEXT NOT NULL DEFAULT 'half_pound', history TEXT NOT NULL DEFAULT 'today',
        account_id TEXT, since REAL, revision INTEGER NOT NULL DEFAULT 0,
        next_send REAL NOT NULL DEFAULT 0, next_scan REAL NOT NULL DEFAULT 0,
        cooldown_until REAL NOT NULL DEFAULT 0,
        scan_page INTEGER NOT NULL DEFAULT 1, scan_latest REAL NOT NULL DEFAULT 0,
        scan_watermark REAL NOT NULL DEFAULT 0, last_scan REAL, last_sent REAL,
        heartbeat REAL, pause_reason TEXT NOT NULL DEFAULT '',
        unknown_notifications INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("INSERT OR IGNORE INTO vinted_offer_settings(id) VALUES (1)")
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(vinted_offer_settings)")
    }
    if "priority_since" not in columns:
        conn.execute("ALTER TABLE vinted_offer_settings ADD COLUMN priority_since REAL")
    if "cooldown_recovery_version" not in columns:
        conn.execute(
            "ALTER TABLE vinted_offer_settings ADD COLUMN cooldown_recovery_version INTEGER NOT NULL DEFAULT 0"
        )
    if "renewal_retry_until" not in columns:
        conn.execute(
            "ALTER TABLE vinted_offer_settings ADD COLUMN renewal_retry_until REAL NOT NULL DEFAULT 0"
        )
    if "renewal_wait_started" not in columns:
        conn.execute(
            "ALTER TABLE vinted_offer_settings ADD COLUMN renewal_wait_started REAL NOT NULL DEFAULT 0"
        )
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_offer_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL,
        item_id TEXT NOT NULL, recipient_id TEXT NOT NULL,
        notification_id TEXT NOT NULL, liked_at REAL NOT NULL, created REAL NOT NULL,
        title TEXT NOT NULL DEFAULT '', price INTEGER, offer_price INTEGER,
        status TEXT NOT NULL DEFAULT 'queued', reason TEXT NOT NULL DEFAULT '',
        conversation_id TEXT, transaction_id TEXT, offer_id TEXT,
        lease_until REAL NOT NULL DEFAULT 0, checked_at REAL, sent_at REAL,
        UNIQUE(account_id,item_id,recipient_id))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_offer_queue
        ON vinted_offer_jobs(account_id,status,liked_at,id)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_offer_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, happened REAL NOT NULL,
        job_id INTEGER REFERENCES vinted_offer_jobs(id),
        action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_offer_job_events
        ON vinted_offer_events(job_id,action)""")


def retry_deadline(config):
    return max(config["cooldown_until"], config["renewal_retry_until"])


def read_retry_unverified(config):
    """A retry deadline permits another read; only a later scan proves recovery."""
    deadline = retry_deadline(config)
    return bool(deadline > 0 and (config["last_scan"] is None or config["last_scan"] < deadline))


def state():
    with closing(connection()) as conn:
        return dict(
            conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone()
        )


def event(conn, action, reason="", job_id=None, now=None):
    conn.execute(
        "INSERT INTO vinted_offer_events(happened,job_id,action,reason) VALUES (?,?,?,?)",
        (time.time() if now is None else now, job_id, action, reason),
    )


def three_months_before(now):
    local = datetime.fromtimestamp(now, ZoneInfo("Europe/London"))
    year, month_index = divmod(local.year * 12 + local.month - 1 - 3, 12)
    month = month_index + 1
    return local.replace(
        year=year,
        month=month,
        day=min(local.day, calendar.monthrange(year, month)[1]),
    ).timestamp()


def history_cutoff(config, now):
    since = config["since"] or 0
    if config["history"] == "three_months":
        since = max(since, three_months_before(now))
    return since


def configure(mode, rounding, history, *, now=None):
    now = time.time() if now is None else now
    if mode not in MODES or rounding not in ROUNDINGS or history not in HISTORIES:
        raise ValueError("Choose the displayed offer settings.")
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        old = dict(
            conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone()
        )
        account = conn.execute(
            f"SELECT user_id,verified_at,session FROM {account_table('vinted_buyer')} WHERE id=1"
        ).fetchone()
        if mode != "paused" and not (
            account and account[0] and account[1] and account[2]
        ):
            raise ValueError(MESSAGES["account"])
        account_id = str(account[0]) if account and account[0] else old["account_id"]
        restart_scan = (
            old["since"] is None
            or history != old["history"]
            or account_id != old["account_id"]
        )
        since = old["since"]
        if restart_scan:
            since = (
                now
                if history == "new"
                else (
                    three_months_before(now)
                    if history == "three_months"
                    else (
                        0
                        if history == "all"
                        else datetime.fromtimestamp(now, ZoneInfo("Europe/London"))
                        .replace(hour=0, minute=0, second=0, microsecond=0)
                        .timestamp()
                    )
                )
            )
        conn.execute(
            """UPDATE vinted_offer_settings SET mode=?,rounding=?,history=?,
            account_id=?,since=?,priority_since=?,revision=revision+1,pause_reason='',next_scan=0,
            scan_page=1,scan_latest=0,scan_watermark=CASE WHEN ? THEN 0 ELSE scan_watermark END
            WHERE id=1""",
            (
                mode,
                rounding,
                history,
                account_id,
                since,
                (
                    now
                    if restart_scan or old["priority_since"] is None
                    else old["priority_since"]
                ),
                restart_scan,
            ),
        )
        conn.execute(
            """UPDATE vinted_offer_jobs SET status='skipped',reason='outside_history',lease_until=0
            WHERE account_id=? AND status IN ('queued','ready') AND liked_at<?""",
            (account_id, history_cutoff({"since": since, "history": history}, now)),
        )
        event(conn, mode, now=now)


def pause(reason):
    with closing(connection()) as conn, conn:
        conn.execute(
            "UPDATE vinted_offer_settings SET mode='paused',pause_reason=?,revision=revision+1 WHERE id=1",
            (reason,),
        )
        event(conn, "paused", reason)
    logger.warning("Vinted offers paused: reason=%s", reason or "manual")


def cancel(job_id):
    with closing(connection()) as conn, conn:
        changed = conn.execute(
            "UPDATE vinted_offer_jobs SET status='skipped',reason='cancelled' WHERE id=? AND status IN ('queued','ready')",
            (job_id,),
        ).rowcount
        if changed:
            event(conn, "skipped", "cancelled", job_id)
        return bool(changed)


def open_on_vinted(job_id, *, now=None):
    """Transfer an unattempted offer to the owner without recording a send."""
    now = time.time() if now is None else now
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        config = dict(conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone())
        job = conn.execute("SELECT * FROM vinted_offer_jobs WHERE id=?", (job_id,)).fetchone()
        saved = conn.execute(f"SELECT user_id FROM {account_table('vinted_buyer')} WHERE id=1").fetchone()
        if (config["mode"] != "paused" or config["next_send"] > now or not job
                or job["account_id"] != config["account_id"]
                or not saved or str(saved[0]) != job["account_id"]
                or job["status"] not in ("queued", "ready")
                or job["offer_id"] is not None or job["sent_at"] is not None
                or job["liked_at"] < history_cutoff(config, now)
                or job["liked_at"] + LIKE_DELAY > now
                or not identifier(job["item_id"]) or not identifier(job["recipient_id"])
                or conn.execute("SELECT 1 FROM vinted_offer_events WHERE job_id=? AND action='sending'", (job_id,)).fetchone()):
            return None
        # Removing it before redirecting prevents the background worker ever
        # sending a duplicate, even if the owner resumes it in another tab.
        conn.execute("UPDATE vinted_offer_jobs SET status='skipped',reason='vinted_handoff',lease_until=0 WHERE id=?", (job_id,))
        conn.execute("UPDATE vinted_offer_settings SET next_send=? WHERE id=1", (now + SEND_GAP,))
        event(conn, "opened_on_vinted", job_id=job_id, now=now)
        return (buyer.BASE + "/inbox/want_it?receiver_id=" + job["recipient_id"]
                + "&item_id=" + job["item_id"])


def recheck(job_id):
    """Owner-triggered recovery of a check failure, never an attempted send."""
    with closing(connection()) as conn, conn:
        changed = conn.execute(
            """UPDATE vinted_offer_jobs SET status='queued',reason='',lease_until=0
            WHERE id=? AND status='skipped' AND reason IN ('recipient','shape','inquiry_review')
            AND offer_id IS NULL AND sent_at IS NULL
            AND account_id=(SELECT account_id FROM vinted_offer_settings WHERE id=1)
            AND liked_at>=?
            AND NOT EXISTS (SELECT 1 FROM vinted_offer_events
                            WHERE job_id=vinted_offer_jobs.id AND action='sending')""",
            (job_id, history_cutoff(state(), time.time())),
        ).rowcount
        if changed:
            event(conn, "recheck", job_id=job_id)
        return bool(changed)


def identifier(value):
    text = str(value) if type(value) in (str, int) else ""
    return text if re.fullmatch(r"[1-9][0-9]{0,23}", text) else None


def timestamp(value):
    try:
        if type(value) in (float, int) or (isinstance(value, str) and value.isdigit()):
            result = float(value)
        elif isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return None
            result = parsed.timestamp()
        else:
            return None
        return result if math.isfinite(result) and 0 < result < 4102444800 else None
    except (ValueError, OverflowError, OSError):
        return None


def notification_time(notification):
    for field in ("created_at", "created_at_ts", "updated_at"):
        value = timestamp(notification.get(field))
        if value is not None:
            return value
    return None


def favourite(notification):
    """Use typed ItemFavourite metadata, or an explicit legacy action link.

    The current web client uses entry_type=20, subject_id for the item,
    offering_id from its action link for the liker, and updated_at for time.
    A notification's user_id is not a verified action recipient. Message,
    price reduction and sold-item notices must never become offer recipients.
    """
    if not isinstance(notification, dict):
        return None
    liked_at = notification_time(notification)
    if "entry_type" in notification:
        if (
            type(notification["entry_type"]) is not int
            or notification["entry_type"] != 20
        ):
            return None
        item_id = identifier(notification.get("subject_id"))
        recipient = None
        # The current web client builds favourite actions from offering_id.
        # Do not infer the liker from notification ownership metadata.
        # Never fetch the supplied link.
        link = notification.get("link")
        if isinstance(link, str) and "offering_id" in link:
            if len(link) > 2048:
                return None
            try:
                url = urlsplit(link)
                if not (
                    url.scheme in ("", "https")
                    and url.netloc in ("", "vinted.co.uk", "www.vinted.co.uk")
                    or url.scheme == "vinted"
                    and url.netloc == "messaging"
                ):
                    return None
                query = parse_qs(url.query)
                users = query.get("offering_id", [])
                action_recipient = identifier(users[0]) if len(users) == 1 else None
                items = query.get("item_id")
                if not action_recipient:
                    return None
                if items is not None and (
                    len(items) != 1 or identifier(items[0]) != item_id
                ):
                    return None
                recipient = action_recipient
            except ValueError:
                return None
        if not (item_id and recipient and liked_at):
            return None
        return {
            "item_id": item_id,
            "recipient_id": recipient,
            "notification_id": identifier(notification.get("id"))
            or f"{item_id}:{recipient}",
            "liked_at": liked_at,
        }
    link = notification.get("link")
    if not isinstance(link, str) or len(link) > 2048:
        return None
    try:
        url = urlsplit(link)
        if (url.scheme and url.scheme != "https") or url.netloc not in (
            "",
            "www.vinted.co.uk",
            "vinted.co.uk",
        ):
            return None
        query = parse_qs(url.query)
        values = query.get("offering_id", [])
        recipient = identifier(values[0]) if len(values) == 1 else None
        match = re.fullmatch(r"/items/([1-9][0-9]{0,23})/want_it/new/?", url.path)
        if match:
            item_id = match[1]
        elif url.path.rstrip("/") == "/inbox/want_it":
            items = query.get("item_id", [])
            item_id = identifier(items[0]) if len(items) == 1 else None
        else:
            return None
        if not (recipient and item_id and liked_at):
            return None
        return {
            "item_id": item_id,
            "recipient_id": recipient,
            "notification_id": identifier(notification.get("id"))
            or f"{item_id}:{recipient}",
            "liked_at": liked_at,
        }
    except (ValueError, TypeError):
        return None


def notification_shape(rows, page):
    """Only structural counts, never recipient IDs, links, bodies or credentials."""
    types, formats, keys = set(), set(), set()
    updated = 0
    favourite_subjects = favourite_actions = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        entry = row.get("entry_type")
        if type(entry) is int and entry == 20:
            favourite_subjects += identifier(row.get("subject_id")) is not None
            favourite_actions += "offering_id" in str(row.get("link") or "")
        if type(entry) is int and 0 <= entry <= 1000:
            types.add(entry)
        updated += timestamp(row.get("updated_at")) is not None
        try:
            url = urlsplit(str(row.get("link") or "")[:2048])
            if url.scheme in ("", "https") and url.netloc in (
                "",
                "vinted.co.uk",
                "www.vinted.co.uk",
            ):
                formats.add("web")
            elif url.scheme == "vinted" and url.netloc in ("messaging", "item"):
                formats.add(url.netloc)
            else:
                formats.add("other")
            keys.update(
                set(parse_qs(url.query))
                & {
                    "item_id",
                    "offering_id",
                    "opposite_user_id",
                    "user_id",
                    "portal",
                    "initiator",
                }
            )
        except ValueError:
            formats.add("invalid")
    logger.info(
        "Vinted offers notification format: page=%s rows=%s entry_types=%s links=%s query_fields=%s updated_dates=%s supported_favourites=%s favourite_subjects=%s favourite_actions=%s",
        page,
        len(rows),
        ",".join(map(str, sorted(types))) or "none",
        ",".join(sorted(formats)) or "none",
        ",".join(sorted(keys)) or "none",
        updated,
        sum(favourite(row) is not None for row in rows),
        favourite_subjects,
        favourite_actions,
    )


def offer_amount(price, rounding):
    """Integer pennies; 5% off, then the owner's selected downward rounding."""
    if (
        type(price) is not int
        or not 100 <= price <= 100_000_000
        or rounding not in ROUNDINGS
    ):
        raise OfferCheck("price")
    pennies = price * 95 // 100
    if rounding == "half_pound":
        pennies = pennies // 50 * 50
    if pennies < 100 or pennies >= price:
        raise OfferCheck("price")
    return pennies


def price_pennies(value):
    try:
        amount = Decimal(str(value))
        if (
            not amount.is_finite()
            or amount <= 0
            or amount > 1_000_000
            or amount * 100 != (amount * 100).to_integral_value()
        ):
            raise OfferCheck("price")
        return int((amount * 100).to_integral_value(rounding=ROUND_DOWN))
    except (InvalidOperation, ValueError, TypeError):
        raise OfferCheck("price") from None


def checked_item(data, job, rounding):
    item = data.get("item") if isinstance(data, dict) else None
    if not isinstance(item, dict) or identifier(item.get("id")) != job["item_id"]:
        raise OfferCheck("shape", pause=True)
    owner = item.get("user") or {}
    if (
        not isinstance(owner, dict)
        or identifier(owner.get("id") or item.get("user_id")) != job["account_id"]
    ):
        raise OfferCheck("not_owned")
    if not any(type(item.get(key)) is bool for key in ("is_closed", "is_sold")):
        raise OfferCheck("shape", pause=True)
    if any(
        item.get(key)
        for key in (
            "is_closed",
            "is_sold",
            "is_reserved",
            "is_hidden",
            "is_draft",
            "is_deleted",
        )
    ):
        raise OfferCheck("unavailable")
    if (
        item.get("can_be_sold") is False
        or item.get("can_buy") is False
        and item.get("is_visible") is False
    ):
        raise OfferCheck("unavailable")
    price = item.get("price")
    currency = item.get("currency")
    if isinstance(price, dict):
        currency = price.get("currency_code") or price.get("currency") or currency
        price = price.get("amount")
    if currency != "GBP":
        raise OfferCheck("price")
    pennies = price_pennies(price)
    return {
        "title": str(item.get("title") or "Vinted item")[:300],
        "price": pennies,
        "offer_price": offer_amount(pennies, rounding),
    }


def checked_conversation(data, job):
    conv = data.get("conversation") if isinstance(data, dict) else None
    if not isinstance(conv, dict):
        raise OfferCheck("shape", pause=True)
    transaction = conv.get("transaction") or {}
    opposite = conv.get("opposite_user") or {}
    item = conv.get("item") or transaction.get("item") or {}
    if not all(isinstance(v, dict) for v in (transaction, opposite, item)):
        raise OfferCheck("recipient", pause=True)
    recipient_id = identifier(opposite.get("id") or conv.get("opposite_user_id"))
    item_id = identifier(item.get("id") or transaction.get("item_id"))
    seller_id = identifier(transaction.get("seller_id"))
    user_side = transaction.get("user_side")

    def relation(value, expected):
        return (
            "missing"
            if value is None
            else "match" if value == expected else "different"
        )

    logger.info(
        "Vinted offers conversation format: conversation_id=%s transaction_id=%s recipient=%s item=%s seller=%s user_side=%s messages=%s",
        bool(identifier(conv.get("id"))),
        bool(identifier(transaction.get("id"))),
        relation(recipient_id, job["recipient_id"]),
        relation(item_id, job["item_id"]),
        relation(seller_id, job["account_id"]),
        (
            user_side
            if user_side in ("seller", "buyer")
            else "missing" if user_side is None else "other"
        ),
        isinstance(conv.get("messages"), list),
    )
    # Vinted may provide the seller ID or the explicit seller role. Either
    # confirms the role after independent item ownership checks, but an
    # explicitly contradictory field always stops the offer.
    seller_confirmed = (
        (seller_id == job["account_id"] or user_side == "seller")
        and (transaction.get("seller_id") is None or seller_id == job["account_id"])
        and user_side in (None, "seller")
    )
    if not (
        identifier(conv.get("id"))
        and identifier(transaction.get("id"))
        and recipient_id == job["recipient_id"]
        and item_id == job["item_id"]
        and seller_confirmed
    ):
        raise OfferCheck("recipient", pause=True)
    if any(transaction.get(key) for key in ("is_completed", "is_cancelled", "is_paid")):
        raise OfferCheck("closed_conversation")
    messages = conv.get("messages")
    if not isinstance(messages, list):
        raise OfferCheck("shape", pause=True)
    if any(
        isinstance(m, dict)
        and (
            m.get("entity_type") in ("offer_message", "offer_request_message")
            or m.get("type") in ("offer", "offer_request")
        )
        for m in messages
    ):
        raise OfferCheck("existing_offer")
    return str(conv["id"]), str(transaction["id"])


def snapshot():
    config = state()
    with closing(connection()) as conn:
        jobs = [
            dict(row)
            for row in conn.execute(
                """SELECT * FROM vinted_offer_jobs WHERE account_id=?
                ORDER BY CASE WHEN status='skipped' AND reason='inquiry_review' AND liked_at>=?
                    THEN 0 ELSE 1 END,created DESC,id DESC LIMIT 150""",
                (config["account_id"], history_cutoff(config, time.time())),
            )
        ]
        counts = dict(
            conn.execute(
                "SELECT status,COUNT(*) FROM vinted_offer_jobs WHERE account_id=? GROUP BY status",
                (config["account_id"],),
            )
        )
        linked = conn.execute(
            """SELECT COUNT(*) FROM vinted_offer_jobs WHERE account_id=?
            AND status IN ('queued','ready') AND conversation_id IS NOT NULL""",
            (config["account_id"],),
        ).fetchone()[0]
        events = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM vinted_offer_events ORDER BY id DESC LIMIT 20"
            )
        ]
    for job in jobs:
        job["message"] = MESSAGES.get(job["reason"], "")
        if job["reason"] == "vinted_handoff":
            job["message"] = "Opened on Vinted. Check the chat to confirm whether you sent it. MSJ will not send this offer automatically."
        job["item_url"] = buyer.BASE + "/items/" + job["item_id"]
        job["conversation_url"] = (
            buyer.BASE + "/inbox/" + job["conversation_id"]
            if job["conversation_id"]
            else None
        )
        if job["reason"] == "vinted_handoff" and identifier(job["item_id"]) and identifier(job["recipient_id"]):
            job["conversation_url"] = (buyer.BASE + "/inbox/want_it?receiver_id="
                                       + job["recipient_id"] + "&item_id=" + job["item_id"])
    return {
        "config": config,
        "jobs": jobs,
        "counts": counts,
        "linked": linked,
        "events": events,
        "pause_message": MESSAGES.get(config["pause_reason"], ""),
        "send_gap": SEND_GAP,
        "retry_deadline": retry_deadline(config),
        "worker_online": bool(
            config["heartbeat"] and config["heartbeat"] > time.time() - 60
        ),
        "cooling_down": config["mode"] in {"live", "inbox", "preview"}
        and retry_deadline(config) > time.time(),
        "retry_unverified": config["mode"] in {"live", "inbox", "preview"}
        and read_retry_unverified(config),
    }


def _continue_inquiries():
    return os.getenv("MSJ_OFFERS_CONTINUE") == "1"


def _restore_offer_spacing(conn, config, now):
    """Remove only a previous worker's cumulative declined-chat timer."""
    if (not _continue_inquiries() or config["mode"] != "live" or config["pause_reason"]
            or config["next_send"] <= now or retry_deadline(config) > now):
        return
    # An exact match to the generated timer AND its last recorded action
    # is required. Keep rate limits, manual holds, send leases and any other
    # reservation intact, including longer waits made during this read.
    row = conn.execute(
        """SELECT j.checked_at,j.id FROM vinted_offer_jobs j JOIN vinted_offer_events e
        ON j.id=e.job_id WHERE e.id=(SELECT MAX(id) FROM vinted_offer_events)
        AND e.action='skipped' AND e.reason='inquiry_review' AND e.happened=j.checked_at
        AND j.account_id=? AND j.status='skipped' AND j.reason='inquiry_review'
        AND j.conversation_id IS NULL AND j.transaction_id IS NULL AND j.offer_id IS NULL
        AND j.sent_at IS NULL AND j.checked_at<=? AND j.checked_at>COALESCE(?,0)
        AND NOT EXISTS (SELECT 1 FROM vinted_offer_jobs WHERE account_id=?
                        AND status IN ('sending','uncertain'))""",
        (config["account_id"], now, config["last_sent"], config["account_id"]),
    ).fetchone()
    if not row or config["next_send"] not in (row[0]+360, row[0]+720, row[0]+900):
        return
    if conn.execute(
        """UPDATE vinted_offer_settings SET next_send=?
        WHERE id=1 AND mode='live' AND revision=? AND next_send=? AND pause_reason=''
        AND cooldown_until<=? AND renewal_retry_until<=? AND account_id=?""",
        (row[0]+SEND_GAP, config["revision"], config["next_send"], now, now, config["account_id"]),
    ).rowcount:
        event(conn, "spacing_restored", "inquiry_review", row[1], now)
        logger.info("Vinted offers restored normal spacing after skipped chat")


def _skip_chat_timeout(job, now):
    """Close only the claimed item/buyer pair, without changing any queue controls."""
    with closing(connection()) as conn, conn:
        changed = conn.execute(
            """UPDATE vinted_offer_jobs SET status='skipped',reason='chat_timeout',
            checked_at=?,lease_until=0 WHERE id=? AND account_id=? AND item_id=? AND recipient_id=?
            AND status='checking' AND sent_at IS NULL AND offer_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM vinted_offer_events WHERE job_id=?
                            AND action IN ('sending','sent','uncertain','opened_on_vinted'))""",
            (now, job["id"], job["account_id"], job["item_id"], job["recipient_id"], job["id"]),
        ).rowcount
        if changed:
            event(conn, "skipped", "chat_timeout", job["id"], now)
    if changed:
        logger.info("Vinted offers skipped timed-out chat: queue_id=%s", job["id"])
    else:
        logger.warning("Vinted offers chat timeout left changed job untouched: queue_id=%s", job["id"])


def _hold_declined_inquiry(job, config, now):
    """Quarantine the exact denied chat, even across process restarts."""
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        held = conn.execute(
            """UPDATE vinted_offer_jobs SET status='skipped',reason='inquiry_review',
            lease_until=0,checked_at=? WHERE id=? AND account_id=? AND status='checking'
            AND conversation_id IS NULL AND transaction_id IS NULL AND offer_id IS NULL
            AND sent_at IS NULL AND NOT EXISTS (SELECT 1 FROM vinted_offer_events
            WHERE job_id=? AND action IN ('sending','sent','uncertain','opened_on_vinted'))""",
            (now, job["id"], config["account_id"], job["id"]),
        ).rowcount
        if held:
            event(conn, "skipped", "inquiry_review", job["id"], now)
            if _continue_inquiries():
                # Only this precise pre-offer rejection takes this path.
                # Account errors, challenges and server waits are separate.
                next_attempt = now + SEND_GAP
                conn.execute(
                    """UPDATE vinted_offer_settings SET next_send=MAX(next_send,?)
                    WHERE id=1 AND account_id=?""", (next_attempt, config["account_id"]),
                )
                logger.info("Vinted offers skipped declined inquiry; next eligible in %ds",
                            next_attempt - now)
                return
        # Do not replace a concurrent owner pause or an account switch.
        if conn.execute(
            """UPDATE vinted_offer_settings SET mode='paused',pause_reason='restricted',
            revision=revision+1 WHERE id=1 AND mode='live' AND account_id=? AND revision=?""",
            (config["account_id"], config["revision"]),
        ).rowcount:
            event(conn, "paused", "restricted", job["id"] if held else None, now)
            logger.warning("Vinted offers paused after a declined inquiry; held=%s", bool(held))


def _unrelated_after_renewal(conn, config, control, now):
    """An isolated rejected inquiry can never be replayed automatically.

    Wait for an independent successful seller renewal and subsequent identity
    verification. A heartbeat, service restart or elapsed time is insufficient.
    Other refusals still require the existing explicit reconnect.
    """
    at = control["happened"]
    if now < at + 900 or retry_deadline(config) > now:
        return None
    job_id = control["job_id"]
    if job_id is None:
        # Legacy events omitted the failure stage. Accept only a privately
        # reviewed job/time pair, never a general request to clear restrictions.
        reviewed = os.getenv("MSJ_OFFERS_REVIEWED_INQUIRY", "")
        if not re.fullmatch(r"[1-9][0-9]{0,17}:[0-9]{10}", reviewed):
            return None
        job_id, timestamp = map(int, reviewed.split(":"))
        if abs(timestamp - at) > 3 or now - at > 86400:
            return None
    renewal = buyer._stored_auth_event(conn, "buyer_auth_result_renewal")
    if not (renewal and renewal["kind"] == "renewal" and renewal["reason"] == "renewed"
            and renewal["http_status"] == 200 and at < renewal["checked"] <= now
            and seller_verified_after(conn, config["account_id"], renewal["checked"], now)):
        return None
    # Two refusals without a confirmed intervening send are not isolated.
    # Do not treat routine connection maintenance as permission to retry.
    previous = conn.execute(
        """SELECT MAX(happened) FROM vinted_offer_events
        WHERE id<? AND action='paused' AND reason='restricted'""", (control["id"],)
    ).fetchone()[0]
    if not conn.execute(
        """SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND status='sent'
        AND offer_id IS NOT NULL AND sent_at>? AND sent_at<=? LIMIT 1""",
        (config["account_id"], max(previous or 0, at - 3600), at),
    ).fetchone():
        return None
    status, reason = ("skipped", "inquiry_review") if control["job_id"] else ("queued", "restricted")
    if not conn.execute(
        """SELECT 1 FROM vinted_offer_jobs WHERE id=? AND account_id=? AND status=? AND reason=?
        AND created<=? AND lease_until<=? AND recipient_id<>account_id AND conversation_id IS NULL
        AND transaction_id IS NULL AND offer_id IS NULL AND sent_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM vinted_offer_events WHERE job_id=?
            AND action IN ('sending','sent','uncertain','opened_on_vinted','recheck'))""",
        (job_id, config["account_id"], status, reason, at, now, job_id),
    ).fetchone():
        return None
    return job_id


def _previous_inquiry(conn, config, control):
    """Recognise a paused chat from the old worker by its atomic audit pair."""
    if not (_continue_inquiries() and control["job_id"] and control["reason"] == "restricted"):
        return False
    return bool(conn.execute(
        """SELECT 1 FROM vinted_offer_jobs j JOIN vinted_offer_events e ON e.job_id=j.id
        WHERE j.id=? AND j.account_id=? AND j.status='skipped' AND j.reason='inquiry_review'
        AND j.lease_until=0 AND j.conversation_id IS NULL AND j.transaction_id IS NULL
        AND j.sent_at IS NULL AND j.offer_id IS NULL AND j.recipient_id<>j.account_id
        AND e.action='skipped' AND e.reason='inquiry_review' AND e.happened=? AND e.id=?
        AND j.checked_at=e.happened AND NOT EXISTS (SELECT 1 FROM vinted_offer_events
        WHERE job_id=j.id AND action IN ('sending','sent','uncertain','opened_on_vinted','recheck'))""",
        (control["job_id"], config["account_id"], control["happened"], control["id"] - 1),
    ).fetchone())


def _recover_auth(conn, now):
    """Restore a read pause using evidence newer than that exact pause.

    Authentication expiry can recover after a verified account check.
    General refusals require an explicit, verified owner reconnect.
    """
    config = conn.execute(
        "SELECT * FROM vinted_offer_settings WHERE id=1"
    ).fetchone()
    reason = config["pause_reason"]
    if config["mode"] != "paused" or reason not in ("auth", "restricted", "cookie_scope"):
        return
    control = conn.execute(
        "SELECT id,action,reason,happened,job_id FROM vinted_offer_events WHERE action IN ('live','inbox','preview','paused') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    active = conn.execute(
        "SELECT id,action FROM vinted_offer_events WHERE action IN ('live','inbox','preview') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    account = conn.execute(
        f"SELECT user_id,verified_at,session FROM {account_table('vinted_buyer')} WHERE id=1"
    ).fetchone()
    if not (
        control
        and control["action"] == "paused"
        and control["reason"] == reason
        and active
        and account
        and account["session"]
        and str(account["user_id"]) == config["account_id"]
        and account["verified_at"]
        and account["verified_at"] <= now
    ):
        return
    chat_only = active["action"] == "live" and _previous_inquiry(conn, config, control)
    if not chat_only and account["verified_at"] <= control["happened"]:
        return
    held = None
    if not chat_only and reason in ("restricted", "cookie_scope"):
        reconnect = conn.execute(
            f"SELECT buyer_id,checked FROM {account_table('vinted_buyer_event')} "
            "WHERE channel='connection' AND kind='reconnected'"
        ).fetchone()
        if not (
            reconnect
            and reconnect["buyer_id"] == config["account_id"]
            and control["happened"] < reconnect["checked"] <= now
        ):
            if reason != "restricted" or active["action"] != "live":
                return
            held = _unrelated_after_renewal(conn, config, control, now)
            if not held:
                return
    # Older uncertain jobs remain quarantined after an explicit owner resume.
    # A current/unrecorded uncertain write or any in-flight write blocks recovery.
    uncertain = conn.execute(
        """SELECT 1 FROM vinted_offer_jobs j WHERE account_id=? AND (
        status='sending' OR (status='uncertain' AND COALESCE(
            (SELECT MAX(e.id) FROM vinted_offer_events e
             WHERE e.job_id=j.id AND e.action='uncertain'), ?
        )>=?)) LIMIT 1""",
        (config["account_id"], active["id"], active["id"]),
    ).fetchone()
    if uncertain:
        return
    updated = conn.execute(
        f"""UPDATE vinted_offer_settings SET mode=?,pause_reason='',revision=revision+1
        WHERE id=1 AND revision=? AND mode='paused' AND pause_reason=?
        AND EXISTS (SELECT 1 FROM {account_table('vinted_buyer')} WHERE id=1
                    AND user_id=? AND session=? AND verified_at=?)""",
        (
            active["action"], config["revision"], reason,
            account["user_id"], account["session"], account["verified_at"],
        ),
    ).rowcount
    if updated:
        if chat_only:
            # Normal session verification must still succeed for this seller
            # before the live worker may claim the next eligible job.
            next_attempt = control["happened"] + SEND_GAP
            conn.execute(
                """UPDATE vinted_offer_settings SET next_send=MAX(next_send,?),
                next_scan=0,scan_page=1,scan_latest=0 WHERE id=1""", (next_attempt,),
            )
            event(conn, "resumed", "other_favourites", control["job_id"], now)
            logger.info("Vinted offers resumed for other favourites; declined chat remains skipped")
            return
        if held:
            if not control["job_id"]:
                changed = conn.execute(
                    """UPDATE vinted_offer_jobs SET status='skipped',reason='inquiry_review',
                    lease_until=0 WHERE id=? AND status='queued' AND reason='restricted'""",
                    (held,),
                ).rowcount
                if not changed:
                    raise sqlite3.OperationalError("Reviewed inquiry changed during recovery")
                event(conn, "skipped", "inquiry_review", held, now)
            conn.execute(
                "UPDATE vinted_offer_settings SET next_scan=0,scan_page=1,scan_latest=0 WHERE id=1"
            )
            event(conn, "resumed", "other_favourites", held, now)
            logger.info("Vinted offers resumed for other favourites after verified seller renewal")
            return
        event(conn, "resumed", reason, now=now)
        logger.info(
            "Vinted offers resumed after verified same-account session recovery: mode=%s reason=%s",
            active["action"],
            reason,
        )


def _recover(now):
    with closing(connection()) as conn, conn:
        config = conn.execute(
            "SELECT * FROM vinted_offer_settings WHERE id=1"
        ).fetchone()
        _restore_offer_spacing(conn, config, now)
        if config["cooldown_recovery_version"] < 1:
            # Upgrade only an automatic legacy cooldown with a recorded active
            # mode. A manual pause, account change or uncertain write stays put.
            control = conn.execute(
                "SELECT action,reason FROM vinted_offer_events WHERE action IN ('live','inbox','preview','paused') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            active = conn.execute(
                "SELECT action FROM vinted_offer_events WHERE action IN ('live','inbox','preview') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            account = conn.execute(
                f"SELECT user_id,verified_at,session FROM {account_table('vinted_buyer')} WHERE id=1"
            ).fetchone()
            uncertain = conn.execute(
                "SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND status IN ('uncertain','sending') LIMIT 1",
                (config["account_id"],),
            ).fetchone()
            if (
                config["mode"] == "paused"
                and config["pause_reason"] == "cooldown"
                and config["cooldown_until"] > 0
                and control
                and control["action"] == "paused"
                and control["reason"] == "cooldown"
                and active
                and account
                and account["verified_at"]
                and account["session"]
                and str(account["user_id"]) == config["account_id"]
                and not uncertain
            ):
                conn.execute(
                    "UPDATE vinted_offer_settings SET mode=?,revision=revision+1 WHERE id=1",
                    (active["action"],),
                )
                event(conn, "cooldown_recovery", now=now)
                logger.info(
                    "Vinted offers restored legacy cooldown: mode=%s deadline=%s",
                    active["action"],
                    config["cooldown_until"],
                )
            conn.execute(
                "UPDATE vinted_offer_settings SET cooldown_recovery_version=1 WHERE id=1"
            )
        heartbeat = config["heartbeat"]
        if heartbeat is None or heartbeat < now - 30:
            conn.execute(
                "UPDATE vinted_offer_settings SET heartbeat=? WHERE id=1 AND (heartbeat IS NULL OR heartbeat<?)",
                (now, now - 30),
            )
        expired_check = conn.execute(
            "SELECT 1 FROM vinted_offer_jobs WHERE status='checking' AND lease_until<=? LIMIT 1",
            (now,),
        ).fetchone()
        if expired_check:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='queued',lease_until=0 WHERE status='checking' AND lease_until<=?",
                (now,),
            )
        rows = conn.execute(
            "SELECT id FROM vinted_offer_jobs WHERE status='sending' AND lease_until<=?",
            (now,),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='uncertain',reason='crash',lease_until=0 WHERE id=?",
                (row[0],),
            )
            event(conn, "uncertain", "crash", row[0], now)
        if rows:
            conn.execute(
                "UPDATE vinted_offer_settings SET mode='paused',pause_reason='uncertain',revision=revision+1 WHERE id=1"
            )
            event(conn, "paused", "uncertain", now=now)
        if config["mode"] == "paused" and config["pause_reason"] in ("auth", "restricted", "cookie_scope"):
            _recover_auth(conn, now)
        if (
            config["renewal_retry_until"] > now
            and config["mode"] in ("live", "inbox", "preview")
            and seller_verified_after(conn, config["account_id"], config["renewal_wait_started"], now)
        ):
            # Only the local wait for the old session can end early. Leave
            # upstream deadlines and the queue's original send spacing intact.
            conn.execute(
                "UPDATE vinted_offer_settings SET renewal_retry_until=0,renewal_wait_started=0 "
                "WHERE id=1 AND revision=? AND renewal_wait_started=?",
                (config["revision"], config["renewal_wait_started"]),
            )
        if config["pause_reason"] == "cooldown":
            current = conn.execute(
                "SELECT mode,pause_reason,cooldown_until,renewal_retry_until FROM vinted_offer_settings WHERE id=1"
            ).fetchone()
            if (
                current["mode"] in {"live", "inbox", "preview"}
                and current["pause_reason"] == "cooldown"
                and retry_deadline(current) <= now
            ):
                conn.execute(
                    "UPDATE vinted_offer_settings SET pause_reason='' WHERE id=1"
                )
                event(conn, "resumed", "cooldown", now=now)
                logger.info(
                    "Vinted offers resumed after cooldown: mode=%s", current["mode"]
                )


def _finish(job_id, status, reason="", **fields):
    allowed = {
        "title",
        "price",
        "offer_price",
        "conversation_id",
        "transaction_id",
        "offer_id",
        "checked_at",
        "sent_at",
    }
    if not set(fields) <= allowed:
        raise ValueError("Unexpected offer update")
    assignments = ",".join(f"{key}=?" for key in fields)
    with closing(connection()) as conn, conn:
        conn.execute(
            f"UPDATE vinted_offer_jobs SET status=?,reason=?,lease_until=0{',' if fields else ''}{assignments} WHERE id=?",
            (status, reason, *fields.values(), job_id),
        )
        if status not in ("ready", "queued"):
            event(conn, status, reason, job_id)


def _error_reason(exc):
    if exc.reason == "api_cookie_scope":
        return "cookie_scope"
    if exc.reason == "account_changed":
        return "account_changed"
    if exc.status == 429 or exc.reason in ("rate_limited", "renewal_cooldown"):
        return "cooldown"
    if exc.status == 403 or exc.reason in (
        "security_challenge",
        "account_restricted",
        "renewal_blocked",
    ):
        return "restricted"
    if exc.reason == "network" or exc.status in (408, 500, 502, 503, 504):
        return "network"
    return (
        "auth"
        if exc.status == 401 or exc.stage in ("identity", "saved_session", "renewal")
        else "shape"
    )


def defer_listing(job, now):
    """A failed listing read cannot block other items or authorize an offer."""
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        failures = conn.execute(
            "SELECT COUNT(*) FROM vinted_offer_events WHERE job_id=? AND action='listing_retry'",
            (job["id"],),
        ).fetchone()[0]
        retry_at = now + min(1800, 60 * (2 ** min(failures, 5)))
        changed = conn.execute(
            "UPDATE vinted_offer_jobs SET status='queued',reason='listing_check',lease_until=?,checked_at=? "
            "WHERE id=? AND status='checking' AND offer_id IS NULL AND sent_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events WHERE job_id=? AND action='sending')",
            (retry_at, now, job["id"], job["id"]),
        ).rowcount
        if changed:
            event(conn, "listing_retry", "listing_check", job["id"], now=now)
    if changed:
        logger.info("Vinted offers listing deferred: queue_id=%s item_id=%s retry_at=%s",
                    job["id"], job["item_id"], retry_at)


def defer_browser_start(job, now):
    """Only for a health/startup timeout known to precede any inquiry."""
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        recent = conn.execute(
            """SELECT COUNT(*) FROM vinted_offer_events e JOIN vinted_offer_jobs j ON e.job_id=j.id
            WHERE j.account_id=? AND e.action='browser_retry' AND e.happened>?
            AND e.happened>COALESCE((SELECT last_sent FROM vinted_offer_settings WHERE id=1),0)""",
            (job["account_id"], now - 3600),
        ).fetchone()[0]
        delay = min(900, SCAN_GAP * 2 ** min(recent, 4))
        changed = conn.execute(
            """UPDATE vinted_offer_jobs SET status='queued',reason='browser_retry',lease_until=?
            WHERE id=? AND account_id=? AND status='checking' AND conversation_id IS NULL
            AND transaction_id IS NULL AND offer_id IS NULL AND sent_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM vinted_offer_events WHERE job_id=vinted_offer_jobs.id
                AND action IN ('sending','uncertain','sent','opened_on_vinted'))""",
            (now + delay, job["id"], job["account_id"]),
        )
        if not changed.rowcount:
            return
        event(conn, "browser_retry", "startup", job["id"], now)
        # Keep discovering likes while the private browser recovers. Never
        # shorten an existing cooldown or change an owner's selected mode.
        conn.execute(
            """UPDATE vinted_offer_settings SET next_send=MAX(next_send,?)
            WHERE id=1 AND account_id=? AND mode='live'""",
            (now + delay, job["account_id"]),
        )
    logger.warning("Vinted offers browser unavailable before inquiry: queue_id=%s retry_in=%ss",
                   job["id"], delay)


def _wait_after_failure(exc, now):
    delay = getattr(exc, "retry_after", 0)
    if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
        delay = 0
    if exc.status == 429 or exc.reason == "rate_limited":
        delay = max(delay, 900)
    elif exc.reason == "renewal_cooldown":
        # The renewal guard belongs to the rejected session. Keep its wait
        # separate from marketplace cooldowns and the queue's schedule.
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET renewal_retry_until=MAX(renewal_retry_until,?), "
                "renewal_wait_started=? WHERE id=1",
                (now + (delay or 900), now),
            )
        return
    elif _error_reason(exc) == "network":
        delay = max(delay, SCAN_GAP)
        logger.warning(
            "Vinted offers waiting after temporary service failure: http=%s stage=%s retry_in=%ss",
            exc.status,
            exc.stage,
            delay,
        )
    if delay:
        with closing(connection()) as conn, conn:
            conn.execute(
                """UPDATE vinted_offer_settings SET
                cooldown_until=MAX(cooldown_until,?),next_send=MAX(next_send,?),
                next_scan=MAX(next_scan,?) WHERE id=1""",
                (now + delay,) * 3,
            )


def _read_cooldown(now):
    """Keep the owner's active mode; tick's persisted deadline blocks reads."""
    with closing(connection()) as conn, conn:
        row = conn.execute(
            "SELECT mode,cooldown_until,renewal_retry_until FROM vinted_offer_settings WHERE id=1"
        ).fetchone()
        if row["mode"] in {"live", "inbox", "preview"}:
            conn.execute(
                "UPDATE vinted_offer_settings SET pause_reason='cooldown' WHERE id=1"
            )
            event(conn, "cooldown", "read", now=now)
            logger.info(
                "Vinted offers cooling down after read: until=%s mode=%s",
                retry_deadline(row),
                row["mode"],
            )


def _initialise_live_priority(config, now):
    """Separate the existing backlog once, without moving the boundary on restarts."""
    key = "offer_new_like_priority_v2"
    if config["mode"] not in SEND_MODES:
        return config
    with closing(connection()) as conn, conn:
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (key,)).fetchone():
            return config
        conn.execute("BEGIN IMMEDIATE")
        current = dict(conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone())
        if (current["revision"] != config["revision"] or current["mode"] != config["mode"]
                or current["account_id"] != config["account_id"]):
            return current
        if not conn.execute("INSERT OR IGNORE INTO parameters(key,value) VALUES (?,?)",
                            (key, str(now))).rowcount:
            return current
        # Include likes still maturing or just due during deployment. Likes
        # arriving after this fixed boundary stay ahead even across a restart.
        cutoff = max(current["priority_since"] or 0, now - 2 * LIKE_DELAY)
        conn.execute("UPDATE vinted_offer_settings SET priority_since=? WHERE id=1", (cutoff,))
        current["priority_since"] = cutoff
        return current


def _fresh_cutoff(config, now):
    # A new like gets its first available send slot. Once a whole slot has
    # passed, keep it ahead of history without delaying the next five-minute offer.
    return max(config["priority_since"] or now, now - LIKE_DELAY - SEND_GAP)


def _reserved_slot(conn, config, now, margin):
    """Return the earliest five-minute deadline an older send would block."""
    latest_send = now + SEND_GAP + margin
    return conn.execute(
        """SELECT MIN(MAX(liked_at+?,lease_until)) FROM vinted_offer_jobs j WHERE account_id=?
        AND status IN ('queued','ready') AND liked_at>=? AND liked_at<=?
        AND lease_until<=? AND (? != 'inbox' OR conversation_id IS NOT NULL)
        AND offer_id IS NULL AND sent_at IS NULL AND reason NOT IN ('shape','restricted')
        AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e WHERE e.job_id=j.id
            AND e.action IN ('availability_recheck','inquiry_recheck','sending',
                             'uncertain','sent','opened_on_vinted'))""",
        (LIKE_DELAY, config["account_id"], max(_fresh_cutoff(config, now), history_cutoff(config, now)),
         latest_send - LIKE_DELAY, latest_send, config["mode"]),
    ).fetchone()[0]


@contextmanager
def _offer_account_slot(wait_seconds, *, home_grace=None, account_id=None):
    """Measure the unchanged exclusive account boundary; never weaken it."""
    while True:
        if home_grace is not None:
            home_grace.wait(account_id, yield_to_purchase)
        waiting = time.monotonic()
        with buyer.exclusive(wait_seconds=wait_seconds):
            acquired = time.monotonic()
            try:
                yield_to_purchase()
                if home_grace is not None and home_grace.remaining(account_id):
                    # Home may have started while we acquired the account.
                    # Release it now; all grace waiting happens outside it.
                    continue
                yield
                return
            finally:
                try:
                    logger.info("Vinted offer account slot: wait_seconds=%.3f hold_seconds=%.3f",
                                acquired-waiting, time.monotonic()-acquired)
                except Exception:
                    pass


class OfferWorker:
    def __init__(self, *, client_factory=None, clock=None, item_reader=None):
        self.client_factory = client_factory or (
            lambda: buyer.connected_client(solve_challenges=False)
        )
        self.clock = clock or time.time
        self.inventory = SellerItems(self.clock)
        from vinted_offer_inbox import InboxScan
        self.inbox = InboxScan()
        self.coverage = WardrobeCoverage()
        self.item_reader = item_reader or self.inventory.read
        self.storage_notice_after = 0
        self.queue_log_after = 0
        self.recent_key = None
        self.front_due = 0
        self.browser_readiness = None
        self.browser_preparation_attempted = None
        self.home_grace = InquiryGrace()
        self.recent_scan = {"page": 1, "latest": 0, "watermark": 0, "next_scan": 0}

    def scan(self, client, config, *, recent=False):
        now = self.clock()
        page = self.recent_scan["page"] if recent else config["scan_page"]
        # During a long catch-up, check the first page independently of both
        # pagination cursors. Do not advance the watermark past unread pages.
        front_only = recent and page > 1 and now >= self.front_due
        if front_only:
            page = 1
        data = client.request(
            "GET",
            buyer.NOTIFICATIONS_PATH,
            params={"page": page, "per_page": PAGE_SIZE},
        )
        rows = data.get("notifications") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > 100:
            raise OfferCheck("shape", pause=True)
        notification_shape(rows, page)
        watermark = (
            self.recent_scan["watermark"] if recent else config["scan_watermark"]
        )
        if watermark > now + 60:
            watermark = 0
        cutoff = max(history_cutoff(config, now), watermark - LIKE_DELAY)
        if recent:
            cutoff = max(cutoff, config["priority_since"] or 0)
        times = [notification_time(n) for n in rows if isinstance(n, dict)]
        valid_times = [t for t in times if t is not None]
        previous = self.recent_scan["latest"] if recent else config["scan_latest"]
        latest = max((stamp for stamp in [previous, *valid_times] if stamp <= now + 60), default=0)
        pagination = data.get("pagination") or {}
        total_pages = (
            pagination.get("total_pages") if isinstance(pagination, dict) else None
        )
        more = type(total_pages) is int and page < total_pages
        finished = (len(rows) < PAGE_SIZE and not more) or bool(
            rows and len(valid_times) == len(rows) and max(valid_times) < cutoff
        )
        unknown = added = 0
        with closing(connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT revision,mode FROM vinted_offer_settings WHERE id=1"
            ).fetchone()
            if fresh[0] != config["revision"] or fresh[1] == "paused":
                return
            for notification in rows:
                match = favourite(notification)
                if (
                    match
                    and cutoff <= match["liked_at"] <= now + 60
                    and match["recipient_id"] != config["account_id"]
                ):
                    inserted = conn.execute(
                        """INSERT OR IGNORE INTO vinted_offer_jobs
                        (account_id,item_id,recipient_id,notification_id,liked_at,created)
                        VALUES (?,?,?,?,?,?)""",
                        (
                            config["account_id"],
                            match["item_id"],
                            match["recipient_id"],
                            match["notification_id"],
                            match["liked_at"],
                            now,
                        ),
                    )
                    added += inserted.rowcount
                elif (
                    not match
                    and isinstance(notification, dict)
                    and (
                        notification.get("entry_type") == 20
                        or "offering_id" in str(notification.get("link", ""))
                    )
                ):
                    unknown += 1
            if added or unknown or (not recent and finished and page > 2):
                logger.info("Vinted favourites page: page=%s recent=%s added=%s unsupported=%s complete=%s",
                            page, recent, added, unknown, finished)
            if page == 1:
                self.front_due = now + SCAN_GAP
            if front_only:
                self.recent_scan["next_scan"] = now + PAGE_GAP
                conn.execute(
                    "UPDATE vinted_offer_settings SET last_scan=? WHERE id=1", (now,)
                )
                return
            if recent:
                self.recent_scan = {
                    "page": 1 if finished else page + 1,
                    "latest": 0 if finished else latest,
                    "watermark": max(watermark, latest) if finished else watermark,
                    "next_scan": now + (SCAN_GAP if finished else PAGE_GAP),
                }
                conn.execute(
                    "UPDATE vinted_offer_settings SET last_scan=? WHERE id=1", (now,)
                )
                return
            conn.execute(
                """UPDATE vinted_offer_settings SET scan_page=?,scan_latest=?,
                scan_watermark=CASE WHEN ? THEN MAX(?,?) ELSE ? END,
                next_scan=?,last_scan=?,unknown_notifications=
                CASE WHEN ? THEN ? ELSE unknown_notifications+? END WHERE id=1""",
                (
                    1 if finished else page + 1,
                    0 if finished else latest,
                    finished,
                    watermark,
                    latest,
                    watermark,
                    now + (SCAN_GAP if finished else PAGE_GAP),
                    now,
                    page == 1,
                    unknown,
                    unknown,
                ),
            )

    @staticmethod
    def _hold_failed_chat(conn, failed, account, now):
        # A new send to another buyer for a different item confirms that the
        # account works again. Do not automatically open the failed chat again.
        if not failed:
            return
        last_pause = conn.execute(
            """SELECT happened FROM vinted_offer_events WHERE action='paused'
            AND reason IN ('restricted','shape') ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if not last_pause or not conn.execute(
            """SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND status='sent'
            AND offer_id IS NOT NULL AND sent_at>? AND item_id<>? AND recipient_id<>? LIMIT 1""",
            (account, last_pause[0], failed["item_id"], failed["recipient_id"]),
        ).fetchone():
            return
        changed = conn.execute(
            """UPDATE vinted_offer_jobs SET status='skipped', reason='inquiry_review',lease_until=0
            WHERE id=? AND account_id=? AND status IN ('queued','ready') AND conversation_id IS NULL
            AND transaction_id IS NULL AND offer_id IS NULL AND sent_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM vinted_offer_events WHERE job_id=vinted_offer_jobs.id
            AND action IN ('sending','sent','uncertain','opened_on_vinted'))""",
            (failed["id"], account),
        )
        if changed.rowcount:
            event(conn, "skipped", "inquiry_review", failed["id"], now)
            logger.info("Vinted offers held unconfirmed chat for review: queue_id=%s", failed["id"])
            return True

    def claim(self, config):
        now = self.clock()
        with closing(connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = dict(
                conn.execute(
                    "SELECT * FROM vinted_offer_settings WHERE id=1"
                ).fetchone()
            )
            if fresh["revision"] != config["revision"] or fresh["mode"] == "paused":
                return None
            if fresh["next_send"] > now:
                return None
            statuses = ("queued", "ready") if fresh["mode"] in SEND_MODES else ("queued",)
            cutoff = history_cutoff(fresh, now)
            conn.execute(
                """UPDATE vinted_offer_jobs SET status='skipped',reason='outside_history'
                WHERE account_id=? AND status IN ('queued','ready') AND liked_at<?""",
                (fresh["account_id"], cutoff),
            )
            # After an account-level refusal, prefer a different favourite
            # on resume so one blocked pair cannot monopolise the queue.
            failed = None
            if fresh["mode"] == "live":
                failed = conn.execute(
                    """SELECT id,item_id,recipient_id,reason FROM vinted_offer_jobs WHERE account_id=?
                    AND liked_at>=? AND conversation_id IS NULL
                    AND status IN ('queued','ready') AND reason IN ('restricted','shape')
                    ORDER BY id DESC LIMIT 1""",
                    (fresh["account_id"], cutoff),
                ).fetchone()
                if self._hold_failed_chat(conn, failed, fresh["account_id"], now):
                    failed = None
            row = conn.execute(
                "SELECT *,EXISTS(SELECT 1 FROM vinted_offer_events e "
                "WHERE e.job_id=vinted_offer_jobs.id AND e.action IN ('availability_recheck','inquiry_recheck')) "
                "AS availability_recovered FROM vinted_offer_jobs WHERE account_id=? AND status IN ("
                + ",".join("?" for _ in statuses)
                + ") AND liked_at>=? AND liked_at<=? AND lease_until<=? "
                "AND (? != 'inbox' OR conversation_id IS NOT NULL) "
                "AND offer_id IS NULL AND sent_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e WHERE e.job_id=vinted_offer_jobs.id "
                "AND e.action IN ('sending','uncertain','sent','opened_on_vinted')) "
                "ORDER BY CASE WHEN liked_at>=? AND NOT availability_recovered THEN 0 "
                "WHEN liked_at>=? AND NOT availability_recovered THEN 1 ELSE 2 END, "
                "CASE WHEN conversation_id IS NULL AND (item_id=? OR recipient_id=?) THEN 1 ELSE 0 END, "
                "CASE WHEN reason='browser_retry' THEN 0 ELSE 1 END,liked_at,id LIMIT 1",
                (
                    fresh["account_id"],
                    *statuses,
                    cutoff,
                    now - LIKE_DELAY if fresh["mode"] in SEND_MODES else now + 60,
                    now,
                    fresh["mode"],
                    _fresh_cutoff(fresh, now) if fresh["mode"] in SEND_MODES else fresh["priority_since"],
                    fresh["priority_since"] if fresh["priority_since"] is not None else now,
                    failed["item_id"] if failed else None,
                    failed["recipient_id"] if failed else None,
                ),
            ).fetchone()
            if not row:
                return None
            backlog = bool(row["availability_recovered"] or row["liked_at"] < (
                fresh["priority_since"] or now
            ))
            use_gap = backlog or row["liked_at"] < _fresh_cutoff(fresh, now)
            if (fresh["mode"] in SEND_MODES and use_gap
                    and _reserved_slot(conn, fresh, now, CHAT_SETUP_MARGIN) is not None):
                return None
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='checking',lease_until=? WHERE id=?",
                (now + LEASE_SECONDS, row["id"]),
            )
            return dict(row, backlog=backlog, use_gap=use_gap)

    def process(self, client, config, job):
        sending = False
        reading_chat = False
        stage = "inventory"
        info = {}
        try:
            yield_to_purchase()
            info = checked_item(self.item_reader(client, job), job, config["rounding"])
            yield_to_purchase()
            if config["mode"] == "preview":
                _finish(job["id"], "ready", checked_at=self.clock(), **info)
                return
            stage = "conversation"
            conv_id = conversation_id(job.get("conversation_id"))
            if not conv_id:
                if config["mode"] != "live" or job.get("conversation_id") is not None or job.get("transaction_id"):
                    raise OfferCheck("shape", pause=True)
                current = state()
                if current["revision"] != config["revision"] or current["mode"] != "live":
                    _finish(job["id"], "queued", "stale")
                    return
                import vinted_offer_browser
                logger.info("Vinted offers opening inquiry: queue_id=%s", job["id"])
                if vinted_offer_browser.enabled():
                    if self.browser_preparation_attempted is False:
                        # A scan found this due job after admission. Prepare it
                        # next tick outside the lock; no upstream call failed.
                        _finish(job["id"], "queued")
                        return
                    data = vinted_offer_browser.create(client, job, readiness=self.browser_readiness)
                else:
                    data = client.request(
                        "POST", "/messaging/main/inquiries",
                        {"item_ids": [job["item_id"]], "receiver_id": job["recipient_id"]},
                    )
                conv_id = conversation_id(data.get("conversation_id")) if isinstance(data, dict) else None
                if not conv_id:
                    raise OfferCheck("shape", pause=True)
                with closing(connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_offer_jobs SET conversation_id=? WHERE id=? AND status='checking'",
                        (conv_id, job["id"]),
                    )
            yield_to_purchase()
            reading_chat = True
            conversation = client.request("GET", f"/messaging/main/conversations/{conv_id}")
            reading_chat = False
            conv_id, transaction_id = checked_inquiry(conversation, conv_id, job)
            if job.get("transaction_id") is not None and job["transaction_id"] != transaction_id:
                raise OfferCheck("recipient", pause=True)
            yield_to_purchase()
            with closing(connection()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                current = dict(
                    conn.execute(
                        "SELECT * FROM vinted_offer_settings WHERE id=1"
                    ).fetchone()
                )
                saved = conn.execute(
                    f"SELECT user_id FROM {account_table('vinted_buyer')} WHERE id=1"
                ).fetchone()
                if (
                    current["mode"] not in SEND_MODES
                    or current["mode"] != config["mode"]
                    or current["account_id"] != job["account_id"]
                    or current["revision"] != config["revision"]
                    or not saved
                    or str(saved[0]) != job["account_id"]
                ):
                    conn.execute(
                        "UPDATE vinted_offer_jobs SET status='queued',lease_until=0 WHERE id=?",
                        (job["id"],),
                    )
                    return
                now = self.clock()
                if job["liked_at"] < history_cutoff(current, now):
                    conn.execute(
                        "UPDATE vinted_offer_jobs SET status='skipped',reason='outside_history',lease_until=0 WHERE id=?",
                        (job["id"],),
                    )
                    return
                if job["liked_at"] + LIKE_DELAY > now:
                    conn.execute(
                        "UPDATE vinted_offer_jobs SET status='queued',lease_until=0 WHERE id=?",
                        (job["id"],),
                    )
                    return
                # A slow chat lookup may have used up the available gap.
                # Keep the validated conversation for a later recheck.
                if (current["next_send"] > now or
                        (job.get("use_gap", job.get("backlog")) and _reserved_slot(conn, current, now, 5) is not None)):
                    conn.execute(
                        "UPDATE vinted_offer_jobs SET status='queued',lease_until=0 WHERE id=?",
                        (job["id"],),
                    )
                    return
                # Reserve the spacing before the write; a restart cannot burst.
                conn.execute(
                    "UPDATE vinted_offer_settings SET next_send=? WHERE id=1",
                    (now + SEND_GAP,),
                )
                conn.execute(
                    """UPDATE vinted_offer_jobs SET status='sending',lease_until=?,
                    conversation_id=?,transaction_id=?,title=?,price=?,offer_price=?,checked_at=? WHERE id=?""",
                    (
                        now + LEASE_SECONDS,
                        conv_id,
                        transaction_id,
                        info["title"],
                        info["price"],
                        info["offer_price"],
                        now,
                        job["id"],
                    ),
                )
                event(conn, "sending", job_id=job["id"], now=now)
            sending = True
            response = client.request(
                "POST",
                f"/api/v2/transactions/{transaction_id}/offers",
                {
                    "offer": {
                        "price": f"{info['offer_price'] // 100}.{info['offer_price'] % 100:02d}",
                        "currency": "GBP",
                    }
                },
            )
            offer = response.get("offer") if isinstance(response, dict) else None
            if not isinstance(offer, dict) or not identifier(offer.get("id")):
                _finish(job["id"], "uncertain", "uncertain")
                pause("uncertain")
                return
            now = self.clock()
            _finish(job["id"], "sent", offer_id=str(offer["id"]), sent_at=now)
            with closing(connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_offer_settings SET last_sent=?,next_send=MAX(next_send,?) WHERE id=1",
                    (now, now + SEND_GAP),
                )
            logger.info("Vinted offers: sent queue_id=%s item_id=%s group=%s age_s=%d",
                        job["id"], job["item_id"], "backlog" if job.get("backlog") else "new",
                        now - job["liked_at"])
        except InventoryPending:
            _finish(job["id"], "queued", "inventory")
        except OfferCheck as exc:
            _finish(
                job["id"],
                "uncertain" if sending else "skipped",
                "uncertain" if sending else exc.reason,
                checked_at=self.clock(),
                **info,
            )
            logger.info("Vinted offers check outcome: queue_id=%s item_id=%s reason=%s stage=%s",
                        job["id"], job["item_id"], exc.reason, stage)
            if exc.pause or sending:
                pause("uncertain" if sending else exc.reason)
        except buyer.BuyerError as exc:
            # Only the explicit worker signal or a confirmed unanswered chat
            # GET can skip one job. Never infer this from a generic 422, a
            # refused request, a session check or a pending offer write.
            if (not sending and stage == "conversation" and config["mode"] in SEND_MODES
                    and exc.status is None and exc.retry_after == 0 and (
                        (exc.reason == "chat_timeout" and exc.stage == "conversation")
                        or (reading_chat and exc.reason == "network" and exc.stage == "request"
                            and isinstance(exc.__context__, requests.Timeout)
                            and getattr(exc.__context__, "unanswered_get", False) is True)
                    )):
                _skip_chat_timeout(job, self.clock())
                return
            if (not sending and stage == "conversation" and config["mode"] == "live"
                    and exc.stage == "inquiry_post" and exc.status == 403
                    and exc.reason == "forbidden" and not exc.retry_after):
                _hold_declined_inquiry(job, config, self.clock())
                return
            if (not sending and stage == "conversation" and exc.stage == "browser_start"
                    and exc.reason == "network" and exc.status == 503):
                defer_browser_start(job, self.clock())
                return
            _wait_after_failure(exc, self.clock())
            reason = _error_reason(exc)
            if sending:
                # Even a refused/errored write is never automatically replayed.
                _finish(job["id"], "uncertain", "uncertain")
                pause(reason if reason != "network" else "uncertain")
            elif exc.reason == "busy":
                _finish(job["id"], "queued")
            elif stage == "inventory" and exc.reason == "item_unavailable" and exc.status is None:
                defer_listing(job, self.clock())
            elif reason == "network":
                _finish(job["id"], "queued", "network")
                with closing(connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_offer_settings SET next_send=MAX(next_send,?) WHERE id=1",
                        (self.clock() + SCAN_GAP,),
                    )
            elif exc.status in (404, 410):
                reason = "unavailable" if stage == "inventory" else "closed_conversation"
                _finish(job["id"], "skipped", reason, checked_at=self.clock(), **info)
                logger.info("Vinted offers check outcome: queue_id=%s item_id=%s reason=%s stage=%s",
                            job["id"], job["item_id"], reason, stage)
            else:
                _finish(job["id"], "queued", reason)
                logger.info("Vinted offers request refused: queue_id=%s item_id=%s reason=%s stage=%s http=%s",
                            job["id"], job["item_id"], reason, stage, exc.status)
                if reason == "cooldown":
                    _read_cooldown(self.clock())
                else:
                    pause(reason)

    def tick(self):
        try:
            self._tick()
        except sqlite3.OperationalError as exc:
            if not _storage_busy(exc):
                raise
            # Stop this tick at the failing operation. The run loop provides
            # a five-second local backoff, with no inline marketplace retry.
            # A checking lease can recover, but a committed sending lease is
            # retained and must expire into the existing uncertain quarantine.
            now = self.clock()
            if now >= self.storage_notice_after:
                logger.warning(
                    "Vinted offers storage busy; waiting before further account access"
                )
                self.storage_notice_after = now + 60

    def _tick(self):
        now = self.clock()
        _recover(now)
        config = state()
        if self.recent_key != (config["account_id"], config["revision"]):
            config = _initialise_live_priority(config, now)
        if now >= self.queue_log_after:
            with closing(connection()) as conn:
                counts = dict(conn.execute(
                    "SELECT status,COUNT(*) FROM vinted_offer_jobs WHERE account_id=? GROUP BY status",
                    (config["account_id"],),
                ))
                fresh_waiting, fresh_due = conn.execute(
                    """SELECT COUNT(*),COUNT(CASE WHEN liked_at<=? THEN 1 END)
                    FROM vinted_offer_jobs j WHERE account_id=? AND liked_at>=?
                    AND status IN ('queued','ready','checking')
                    AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e WHERE e.job_id=j.id
                        AND e.action IN ('availability_recheck','inquiry_recheck'))""",
                    (now - LIKE_DELAY, config["account_id"], config["priority_since"] or now),
                ).fetchone()
            logger.info("Vinted offers queue: mode=%s history=%s waiting=%s sent=%s uncertain=%s page=%s "
                        "new_waiting=%s new_due=%s",
                        config["mode"], config["history"],
                        sum(counts.get(s, 0) for s in ("queued", "ready", "checking")),
                        counts.get("sent", 0), counts.get("uncertain", 0), config["scan_page"],
                        fresh_waiting, fresh_due)
            self.queue_log_after = now + 180
        if config["mode"] == "paused" or retry_deadline(config) > now:
            return
        recent_key = (config["account_id"], config["revision"])
        if recent_key != self.recent_key:
            self.recent_key = recent_key
            self.front_due = 0
            self.recent_scan = {"page": 1, "latest": 0, "watermark": 0, "next_scan": 0}
        needs_scan = config["next_scan"] <= now
        needs_inbox = self.inbox.due(config, now)
        needs_recent = config["scan_page"] > 1 and self.recent_scan["next_scan"] <= now
        needs_coverage = self.coverage.next_scan <= now or self.coverage.account != config["account_id"]
        with closing(connection()) as conn:
            # A previous tick may have lost local storage after the offer POST.
            # Never perform more account work while that send's outcome is
            # unresolved. Recovery above quarantines it when its lease expires.
            sending = conn.execute(
                "SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND status='sending' LIMIT 1",
                (config["account_id"],),
            ).fetchone()
            if sending:
                return
            pending = conn.execute(
                """SELECT CASE WHEN conversation_id IS NULL THEN 1 ELSE 0 END
                FROM vinted_offer_jobs WHERE account_id=?
                AND (status='queued' OR (? AND status='ready'))
                AND (? != 'inbox' OR conversation_id IS NOT NULL)
                AND liked_at>=? AND liked_at<=? AND lease_until<=?
                ORDER BY conversation_id IS NOT NULL LIMIT 1""",
                (
                    config["account_id"],
                    config["mode"] in SEND_MODES,
                    config["mode"],
                    history_cutoff(config, now),
                    now - LIKE_DELAY if config["mode"] in SEND_MODES else now + 60,
                    now,
                ),
            ).fetchone()
            if not (needs_scan or needs_recent or needs_inbox or needs_coverage):
                if not pending or config["next_send"] > now:
                    return
                # Waiting for a protected slot needs no Vinted session or
                # repeated identity requests. Keep normal scan ticks running.
                if config["mode"] in SEND_MODES:
                    reserved = _reserved_slot(conn, config, now, CHAT_SETUP_MARGIN)
                    if reserved is not None and reserved > now:
                        return
        client = None
        self.browser_readiness = None
        self.browser_preparation_attempted = False
        try:
            yield_to_purchase()
            import vinted_offer_browser
            new_inquiry = (config["mode"] == "live" and config["next_send"] <= now
                           and pending and pending[0] and vinted_offer_browser.enabled())
            # The preflight row need not be the job claim() prioritizes. Bound
            # grace by the send slot so changing/skipping jobs cannot renew it.
            self.home_grace.select((config["account_id"], config["revision"], config["next_send"])
                                   if new_inquiry else None)
            if new_inquiry:
                # Launch a cookie-free disposable browser only when a due job
                # needs one. Scans and existing conversations do not warm it.
                self.browser_preparation_attempted = True
                try:
                    self.browser_readiness = vinted_offer_browser.prepare_worker()
                except vinted_offer_browser.WorkerUnavailable:
                    # Existing conversations/scans can still proceed. A newly
                    # claimed inquiry defers through the established safe path.
                    logger.info("Vinted offers browser health deferred before account access")
            # On a dedicated seller connection a Home read can coincide
            # with every five-second poll. Wait briefly for the local lock
            # instead of losing the whole turn. A shared buyer connection
            # must never register an offer as a waiting purchase.
            wait = 1.0 if (_continue_inquiries() and config["mode"] == "live"
                           and seller_role() == "seller") else 0
            with _offer_account_slot(wait, home_grace=self.home_grace if new_inquiry else None,
                                     account_id=config["account_id"]):
                yield_to_purchase()
                current = state()
                if (current["revision"] != config["revision"]
                        or current["account_id"] != config["account_id"]
                        or current["mode"] != config["mode"]):
                    return
                client = self.client_factory()
                yield_to_purchase()
                if (
                    not client._verified_session
                    or client._verified_session[0] != config["account_id"]
                ):
                    raise OfferCheck("account_changed", pause=True)
                # A separate short scan keeps new likes visible while the
                # three-month history continues from its own saved page.
                if needs_recent:
                    self.scan(client, config, recent=True)
                    config = state()
                elif needs_scan and config["scan_page"] == 1:
                    self.scan(client, config)
                    config = state()
                if recent_key != (config["account_id"], config["revision"]):
                    return
                if needs_inbox:
                    yield_to_purchase()
                    self.inbox.scan(client, config, self.clock())
                    config = state()
                    if recent_key != (config["account_id"], config["revision"]):
                        return
                # At most one history page per tick cannot starve ready offers.
                yield_to_purchase()
                job = self.claim(config)
                if job:
                    self.process(client, config, job)
                config = state()
                if (recent_key == (config["account_id"], config["revision"])
                        and config["mode"] != "paused" and retry_deadline(config) <= self.clock()):
                    if needs_coverage:
                        self.coverage.scan(client, config, self.clock())
                    if config["next_scan"] <= self.clock():
                        yield_to_purchase()
                        self.scan(client, config)
        except OfferCheck as exc:
            pause(exc.reason)
        except buyer.BuyerError as exc:
            if exc.reason == "busy":
                return
            _wait_after_failure(exc, self.clock())
            reason = _error_reason(exc)
            if reason == "network":
                with closing(connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_offer_settings SET next_scan=? WHERE id=1",
                        (self.clock() + SCAN_GAP,),
                    )
            elif reason == "cooldown":
                _read_cooldown(self.clock())
            else:
                pause(reason)
        finally:
            if client:
                client.session.close()


def run():
    """A small dedicated worker; no sleeping or offer work in the fast poller."""
    from vinted_offer_audit import log_on_start
    from vinted_offer_listing_recovery import recheck_price_reads_once, run_once
    from vinted_offer_inquiries import recover_obsolete_inquiries_once
    from vinted_offer_timeout_recovery import run_once as recover_startup_timeouts

    try:
        recovery = run_once()
        if recovery != "not_requested":
            logger.info("Vinted offers listing recovery: result=%s", recovery)
        rechecks = recheck_price_reads_once()
        if rechecks:
            logger.info("Vinted offers repaired listing reads: requeued=%s", rechecks)
        inquiry_rechecks = recover_obsolete_inquiries_once()
        if inquiry_rechecks:
            logger.info("Vinted offers repaired conversation reads: requeued=%s", inquiry_rechecks)
    except Exception as exc:
        logger.warning("Vinted offers listing recovery unavailable: %s", type(exc).__name__)
    try:
        result = recover_startup_timeouts()
        if result != "not_requested":
            logger.info("Vinted offers startup recovery: result=%s", result)
    except Exception as exc:
        logger.warning("Vinted offers startup recovery unavailable: %s", type(exc).__name__)
    log_on_start()
    worker = OfferWorker()
    logger.info("Vinted offers worker ready: minimum send spacing=%ss", SEND_GAP)
    while True:
        try:
            worker.tick()
        except Exception as exc:  # noqa: BLE001 -- contain failures in this independent worker
            # Keep the listing poller running. Crash leases prevent send replays.
            logger.error(
                "Vinted offers: unexpected worker failure; paused for review: %s",
                type(exc).__name__,
            )
            pause("shape")
        time.sleep(5)
