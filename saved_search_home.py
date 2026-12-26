"""Local scheduling hints from the existing seller Home snapshot.

The Home reader stores visible UK cards before verifying availability and age.
First sighting here is only a freshness bound on a hint. The original saved
search must independently return the item and pass its normal alert checks.
"""

import json
import re
import sqlite3
from collections import deque
from contextlib import closing
from pathlib import Path

import alert_controls
import db
from saved_search_rules import Card
from vinted_home_sizes import over_limit


MAX_AGE = 12
MAX_CARDS = 96
_ITEM = re.compile(r"https://www\.vinted\.co\.uk/items/([1-9][0-9]{0,19})(?:-[\w-]+)?/?")


def _card(row, since, now):
    if not isinstance(row, dict):
        return None
    seen = row.get("first_seen_at")
    if type(seen) not in (int, float) or not since <= seen <= now:
        return None
    url = row.get("url")
    match = _ITEM.fullmatch(url) if isinstance(url, str) and len(url) <= 4096 else None
    if not match or match[1] != row.get("id"):
        return None
    # save_feed stores only GBP amounts and a display label, without brand IDs.
    title, brand, price = row.get("title"), row.get("brand"), row.get("price")
    if (
        not isinstance(title, str) or len(title) > 240
        or not isinstance(brand, str) or len(brand) > 100
        or not isinstance(price, str) or len(price) > 32
        or row.get("currency", "GBP") != "GBP"
        or row.get("currency_code", "GBP") != "GBP"
        or over_limit(row.get("size"), title)
    ):
        return None
    card = Card({"id": match[1], "title": title, "brand_title": brand, "size_title": row.get("size"),
                 "price": {"amount": price, "currency_code": "GBP"}})
    card.first_seen_at = seen
    return card if card.price and card.words else None


class HomeHints:
    """Read only the seller's snapshot. Retain only IDs and timestamps."""

    def __init__(self):
        self.last_page = 0
        self.epoch = None
        self.history = deque(maxlen=128)

    def read(self, now_wall):
        # A missing database must never be created. A lock should cost only a
        # skipped hint, without changing the main poller's connection timeout.
        try:
            uri = Path(db.DB_PATH).absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
                conn.execute("BEGIN")
                return self._read(conn, now_wall)
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, RecursionError):
            return []

    def _read(self, conn, now):
        home = alert_controls.state("home", conn)
        search = alert_controls.state("search", conn)
        if home.paused or search.paused:
            self.epoch = None
            return []
        row = conn.execute(
            """SELECT p.fetched_at, a.resumed_at, p.cards FROM vinted_home_pages p
               JOIN finder_listing_accounts a ON a.role=p.role
               WHERE p.role='seller' AND a.blocked_at IS NULL
                 AND p.fetched_at > ? AND p.fetched_at BETWEEN ? AND ?
                 AND p.fetched_at >= a.resumed_at
                 AND length(CAST(p.cards AS BLOB)) <= 524288""",
            (self.last_page, max(now - MAX_AGE, home.changed_at, search.changed_at), now),
        ).fetchone()
        if not row:
            return []
        fetched, resumed, payload = row
        entries = json.loads(payload)
        if not isinstance(entries, list) or len(entries) > MAX_CARDS:
            return []
        epoch = (home.changed_at, search.changed_at, resumed)
        since = max(now - MAX_AGE, *epoch)
        cards = {card.id: card for data in entries if (card := _card(data, since, now))}
        fresh = set(cards).difference(*self.history)
        if self.epoch != epoch:
            fresh.clear()  # Quiet baseline on startup or after a pause/reconnect.
        if fresh:
            marks = ",".join("?" for _ in fresh)
            delivered = conn.execute(
                f"""SELECT item_id FROM alert_outbox WHERE platform='vinted'
                    AND status IN ('pending','sent') AND item_id IN ({marks})""",
                tuple(map(str, fresh)),
            )
            fresh.difference_update(int(r[0]) for r in delivered)
        self.last_page, self.epoch = fetched, epoch
        self.history.append(set(cards))
        return [cards[key] for key in sorted(fresh, reverse=True)]
