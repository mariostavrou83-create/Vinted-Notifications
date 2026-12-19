"""Seller tools for the owner's own Vinted account.

Stage 1 is read-only: read the owner's wardrobe through the saved, verified
session and propose the Thursday actions for the oldest live items. Nothing
is posted, edited, deleted or bumped here.

Human pace: one request at a time with a random pause between pages. No
proxies, user-agent rotation or challenge solving. Any security check from
Vinted stops the run with the existing buyer error, and nothing is retried.
"""

import json
import logging
import random
import re
import time
from contextlib import closing
from urllib.parse import urlencode

import vinted_buyer
from search_settings import connection

logger = logging.getLogger(__name__)

PER_PAGE = 96
MAX_PAGES = 10
PAGE_PAUSE = (2.0, 5.0)
CHECK_COOLDOWN = 10 * 60
OLDEST_COUNT = 40
BUMP_FAVOURITES = 10
DROP_FAVOURITES = 5
DROP_PENNIES = 100
MIN_PRICE_PENNIES = 100
HASHTAG = re.compile(r"#(\w+)")
SKU_SHAPE = re.compile(r"[a-z]{1,3}\d{1,4}", re.IGNORECASE)


class SellerError(ValueError):
    pass


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_seller_review (
        id INTEGER PRIMARY KEY CHECK(id=1), checked REAL NOT NULL DEFAULT 0,
        attempted REAL NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '{}')""")
    conn.execute("INSERT OR IGNORE INTO vinted_seller_review(id) VALUES (1)")


def _whole(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def price_pennies(value):
    """Vinted sends either {"amount": "12.0", "currency_code": "GBP"} or "12.0"."""
    if isinstance(value, dict):
        if value.get("currency_code") not in (None, "GBP"):
            return None
        value = value.get("amount")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,6}(\.\d{1,2})?", value):
        return None
    pounds, _, pence = value.partition(".")
    return int(pounds) * 100 + int((pence + "00")[:2])


def item_state(raw):
    if raw.get("is_draft"):
        return "draft"
    if raw.get("is_closed") or raw.get("item_closing_action") == "sold":
        return "sold"
    if raw.get("is_reserved"):
        return "reserved"
    if raw.get("is_hidden"):
        return "hidden"
    return "live"


def parse_item(raw):
    """Keep only the fields the review needs; ignore anything malformed."""
    if not isinstance(raw, dict) or not str(raw.get("id", "")).isdigit():
        return None
    tags = HASHTAG.findall(str(raw.get("description") or ""))
    # The SKU is the second-last hashtag, or the last one on older listings.
    sku = next(
        (tag.lower() for tag in (tags[-2:-1] + tags[-1:]) if SKU_SHAPE.fullmatch(tag)),
        "",
    )
    return {
        "id": int(raw["id"]),
        "title": str(raw.get("title") or "")[:200],
        "price": price_pennies(raw.get("price")),
        "favourites": _whole(raw.get("favourite_count")),
        "views": _whole(raw.get("view_count")),
        "state": item_state(raw),
        "sku": sku,
        "url": f"{vinted_buyer.BASE}/items/{int(raw['id'])}",
    }


def thursday_action(item):
    """The owner's Thursday rules from the MSJ handover."""
    if item["favourites"] >= BUMP_FAVOURITES:
        return {"action": "bump", "label": "Bump 3 days (you pay)"}
    if item["favourites"] >= DROP_FAVOURITES:
        price = item["price"]
        if price is None or price - DROP_PENNIES < MIN_PRICE_PENNIES:
            return {"action": "check", "label": "Drop £1 not possible, check price"}
        return {
            "action": "drop",
            "label": f"Drop £1 to £{(price - DROP_PENNIES) / 100:.2f}",
            "new_price": price - DROP_PENNIES,
        }
    return {"action": "relist", "label": "Relist with new copy and photos"}


def wardrobe_items(client, user_id, *, max_pages=MAX_PAGES, sleep=time.sleep):
    """Read the owner's wardrobe one page at a time, pausing between pages."""
    items = []
    for page in range(1, max_pages + 1):
        if page > 1:
            sleep(random.uniform(*PAGE_PAUSE))
        query = urlencode({"page": page, "per_page": PER_PAGE, "order": "newest_first"})
        data = client.request("GET", f"/api/v2/wardrobe/{user_id}/items?{query}")
        batch = data.get("items")
        if not isinstance(batch, list):
            raise SellerError("Vinted returned a wardrobe page the bot could not read.")
        items.extend(item for item in map(parse_item, batch) if item)
        pagination = data.get("pagination") or {}
        total_pages = (
            _whole(pagination.get("total_pages")) if isinstance(pagination, dict) else 0
        )
        if not batch or page >= total_pages:
            return items, False
    return items, True


def build_review(items, *, truncated=False, now=None):
    counts = {}
    for item in items:
        counts[item["state"]] = counts.get(item["state"], 0) + 1
    live = sorted((i for i in items if i["state"] == "live"), key=lambda i: i["id"])
    oldest = [{**item, **thursday_action(item)} for item in live[:OLDEST_COUNT]]
    actions = {}
    for item in oldest:
        actions[item["action"]] = actions.get(item["action"], 0) + 1
    return {
        "checked": now if now is not None else time.time(),
        "counts": counts,
        "total": len(items),
        "truncated": truncated,
        "oldest": oldest,
        "actions": actions,
    }


def latest_review():
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT checked,summary FROM vinted_seller_review WHERE id=1"
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[1])
    except ValueError:
        return None


def check_wardrobe(*, sleep=time.sleep):
    """Owner-requested, read-only wardrobe review. Never changes a listing."""
    with vinted_buyer.exclusive():
        with closing(connection()) as conn, conn:
            last = conn.execute(
                "SELECT attempted FROM vinted_seller_review WHERE id=1"
            ).fetchone()[0]
            wait = CHECK_COOLDOWN - (time.time() - last)
            if wait > 0:
                raise SellerError(
                    f"Wait {int(wait // 60) + 1} more minutes before reading the wardrobe again."
                )
            conn.execute(
                "UPDATE vinted_seller_review SET attempted=? WHERE id=1", (time.time(),)
            )
        client = vinted_buyer.connected_client()
        try:
            user_id = client._verified_session[0]
            items, truncated = wardrobe_items(client, user_id, sleep=sleep)
        finally:
            client.session.close()
    review = build_review(items, truncated=truncated)
    with closing(connection()) as conn, conn:
        conn.execute(
            "UPDATE vinted_seller_review SET checked=?,summary=? WHERE id=1",
            (review["checked"], json.dumps(review)),
        )
    logger.info(
        "Vinted wardrobe review: items=%s live=%s oldest=%s truncated=%s; read only",
        review["total"],
        review["counts"].get("live", 0),
        len(review["oldest"]),
        truncated,
    )
    return f"Read {review['total']} items from your wardrobe. Nothing on Vinted was changed."
