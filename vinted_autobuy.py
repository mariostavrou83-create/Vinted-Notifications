"""Route owner-initiated purchases to one explicitly selected, verified account."""

import json
import os
import re
from contextlib import closing
from contextvars import ContextVar
from functools import wraps

import vinted_accounts as accounts
from logger import get_logger
from search_settings import connection

_PIN = "vinted_autobuy_seller_id_v1"
_PURCHASE = ContextVar("vinted_purchase_scope", default=None)


def _username():
    return os.environ.get("MSJ_AUTOBUY_SELLER_USERNAME", "").strip().casefold()


def selected():
    return bool(_username())


def table(conn):
    return accounts.seller_table("vinted_buyer", conn) if selected() else "vinted_buyer"


def _candidate(conn):
    row = conn.execute(
        f"SELECT user_id,username,enabled,verified_at,length(session),browser_info "
        f"FROM {table(conn)} WHERE id=1"
    ).fetchone()
    if not row or not row[0] or (row[1] or "").strip().casefold() != _username():
        return None
    # The first split pins the original selling account independently of its name.
    for query, args in (
        ("SELECT value FROM parameters WHERE key=?", (accounts.MARKER,)),
        ("SELECT value FROM parameters WHERE key=?", (_PIN,)),
        ("SELECT account_id FROM vinted_offer_settings WHERE id=1", ()),
    ):
        existing = conn.execute(query, args).fetchone()
        if existing and existing[0] and str(existing[0]) != row[0]:
            return None
    return row


def require_match(conn):
    """Recheck the identity even inside the final serialized payment gate."""
    from vinted_buyer import BuyerError

    row = _candidate(conn) if selected() else None
    if not row or not row[3] or not row[4]:
        raise BuyerError("Reconnect the selected selling account in Connections before buying.")
    return row[0]


def configure():
    """Carry over only the owner's on/off switch once, before workers launch."""
    if not selected():
        return
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        separate = accounts.separated(conn)
        row = _candidate(conn)
        connected = bool(row and row[3] and row[4])
        enabled = bool(connected and row[2])
        if connected:
            first = conn.execute(
                "INSERT OR IGNORE INTO parameters(key,value) VALUES (?,?)", (_PIN, row[0])
            ).rowcount
            if first and separate:
                previous = conn.execute("SELECT enabled FROM vinted_buyer WHERE id=1").fetchone()
                enabled = bool(previous and previous[0] == 1)
                conn.execute("UPDATE vinted_seller SET enabled=? WHERE id=1 AND user_id=?",
                             (enabled, row[0]))
        try:
            device = json.loads(row[5]) if connected else {}
            browser_ready = isinstance(device, dict) and all(k in device for k in (
                "color_depth", "java_enabled", "language", "screen_height",
                "screen_width", "timezone_offset",
            ))
        except (ValueError, TypeError):
            browser_ready = False
        unsettled = conn.execute(
            "SELECT count(*) FROM vinted_buy_attempts WHERE state IN ('unknown','needs_action','paying')"
        ).fetchone()[0]
    from vinted_telegram_review import restricted
    get_logger(__name__).info(
        "Autobuy route: verified_seller=%s separate=%s enabled=%s browser_ready=%s unsettled=%s review_only=%s",
        connected, separate, enabled, browser_ready, unsettled, restricted(),
    )


def settings():
    import vinted_buyer as buyer

    if not selected():
        return buyer.settings()
    with closing(connection()) as conn:
        role = accounts.seller_role(conn)
        matched = _candidate(conn) is not None
    with accounts.account_scope(role):
        result = buyer.settings()
    if not matched:
        result.update(connected=False, enabled=0)
    return result


def save_limits(form):
    import vinted_buyer as buyer

    if not selected():
        return buyer.save_limits(form)
    with closing(connection()) as conn:
        role = accounts.seller_role(conn)
        require_match(conn)
    with accounts.account_scope(role):
        return buyer.save_limits(form)


def in_purchase():
    return _PURCHASE.get() is not None


def bind_client(client, user_id):
    """Called only after a fresh identity check in connected_client."""
    scope = _PURCHASE.get()
    if scope and scope[0] == user_id and client.account_role == "seller":
        client._autobuy_scope = scope


def can_submit(client, method, path):
    # The existing owner review flow prepares a quote with buying switched off.
    prepare = (
        (method == "POST" and path == "/api/v2/purchases/checkout/build")
        or (method == "PUT" and re.fullmatch(r"/api/v2/purchases/[A-Za-z0-9_-]{1,100}/checkout", path))
    )
    payment = method == "POST" and re.fullmatch(
        r"/api/v2/purchases/[A-Za-z0-9_-]{1,100}/checkout/payment", path,
    )
    if not (prepare or payment):
        return False
    scope = _PURCHASE.get()
    if not scope or getattr(client, "_autobuy_scope", None) is not scope:
        return False
    verified = getattr(client, "_verified_session", None)
    if not verified or verified[0] != scope[0]:
        return False
    with closing(connection()) as conn:
        return (selected() and table(conn) == "vinted_seller"
                and require_match(conn) == scope[0]
                and bool(conn.execute(
                    "SELECT 1 FROM vinted_seller WHERE id=1 AND (enabled=1 OR ?) AND session=?",
                    (bool(prepare), verified[1]),
                ).fetchone()))


def scoped(method):
    @wraps(method)
    def wrapped(*args, **kwargs):
        if not selected():
            return method(*args, **kwargs)
        with closing(connection()) as conn:
            role = accounts.seller_role(conn)
            user_id = require_match(conn)
        token = _PURCHASE.set((user_id, object()))
        try:
            with accounts.account_scope(role):
                return method(*args, **kwargs)
        finally:
            _PURCHASE.reset(token)
    return wrapped


def reconciliation(method):
    """Historical attempts stay with their original account, without write authority."""
    @wraps(method)
    def wrapped(item_id, *args, **kwargs):
        if not selected():
            return method(item_id, *args, **kwargs)
        with closing(connection()) as conn:
            owner = conn.execute(
                "SELECT buyer_id FROM vinted_buy_attempts WHERE item_id=?", (str(item_id),)
            ).fetchone()
            role = accounts.seller_role(conn)
            if owner and owner[0] and conn.execute(
                "SELECT 1 FROM vinted_buyer WHERE id=1 AND user_id=?", (owner[0],)
            ).fetchone():
                role = "buyer"
        token = _PURCHASE.set(None)
        try:
            with accounts.account_scope(role):
                return method(item_id, *args, **kwargs)
        finally:
            _PURCHASE.reset(token)
    return wrapped
