"""Owner-armed sampling of UK catalogue cohorts and the two Home feeds."""

import json
import math
import re
import signal
import sqlite3
import time
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from statistics import median
from urllib.parse import urlencode

import db
from logger import get_logger

KEY = "vinted_home_comparison"
DURATION = 24 * 60 * 60
SPACING = 60
PAGE_SIZE = 48
LIVE_STATE_SECONDS = 5
LIVE_HEARTBEAT_SECONDS = 15
LIVE_DB_TIMEOUT = 0.035
LOGGER = get_logger(__name__)
COHORTS = {
    "jane_norman": ("Jane Norman under £10", "5415", "1904", "9.99"),
    "firetrap": ("Firetrap jackets", "6801", "1908", None),
    "denim_co": ("Denim Co jackets", "6719", "1908", None),
}
JOBS = ("buyer", *COHORTS)
SOURCES = ("seller", *JOBS)


def catalogue_url(source):
    _, brand, category, price = COHORTS[source]
    filters = [
        ("brand_ids[]", brand), ("catalog[]", category),
        *(("size_ids[]", size) for size in ("2", "3", "4")),
        ("order", "newest_first"), ("currency", "GBP"),
    ]
    if price is not None:
        filters.append(("price_to", price))
    return "https://www.vinted.co.uk/catalog?" + urlencode(filters)


@contextmanager
def _database(*, timeout=5):
    with closing(db._connect(timeout=timeout)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            yield conn


def _configuration(conn):
    row = conn.execute("SELECT value FROM parameters WHERE key=?", (KEY,)).fetchone()
    if row is None:
        return {}
    try:
        config = json.loads(row[0])
        if (
            isinstance(config, dict)
            and type(config.get("started_at")) in (int, float)
            and 0 < config["started_at"] < 4102444800
            and config.get("ends_at") == config["started_at"] + DURATION
        ):
            return config
    except (TypeError, ValueError):
        pass
    return {}


def _save_configuration(conn, config):
    conn.execute(
        "INSERT INTO parameters(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(config, separators=(",", ":"))),
    )


def _state(config, now):
    if not config:
        return "idle"
    if config.get("stopped_at"):
        return "stopped"
    if now >= config["ends_at"]:
        return "finished"
    return "running"


def _limits(config, now):
    return {
        "state": _state(config, now),
        "started_at": config.get("started_at"),
        "ends_at": config.get("ends_at"),
        "stopped_at": config.get("stopped_at"),
    }


def start(*, now=None):
    now = time.time() if now is None else now
    with _database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        config = _configuration(conn)
        if _state(config, now) == "running":
            return _limits(config, now)
        conn.execute("""CREATE TABLE IF NOT EXISTS vinted_home_comparison_items (
            source TEXT NOT NULL, item_id TEXT NOT NULL, first_at REAL NOT NULL,
            price_pence INTEGER, baseline INTEGER NOT NULL,
            PRIMARY KEY(source,item_id)) WITHOUT ROWID""")
        conn.execute("""CREATE TABLE IF NOT EXISTS vinted_home_comparison_checks (
            source TEXT PRIMARY KEY, pages INTEGER NOT NULL, cards INTEGER NOT NULL,
            last_at REAL NOT NULL, first_ok REAL, last_ok REAL, error TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS vinted_home_comparison_buyer_cards (
            item_id TEXT PRIMARY KEY, first_at REAL NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID""")
        # Keep the current trial and its report only.
        conn.execute("DELETE FROM vinted_home_comparison_items")
        conn.execute("DELETE FROM vinted_home_comparison_checks")
        conn.execute("DELETE FROM vinted_home_comparison_buyer_cards")
        config = {
            "started_at": now, "ends_at": now + DURATION,
            "next_at": max(now, config.get("next_at", now)), "position": 0,
        }
        _save_configuration(conn, config)
    return _limits(config, now)


def stop(*, now=None):
    now = time.time() if now is None else now
    with _database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        config = _configuration(conn)
        if _state(config, now) == "running":
            config["stopped_at"] = now
            _save_configuration(conn, config)
    return _limits(config, now)


def needs_worker(*, now=None):
    now = time.time() if now is None else now
    with _database() as conn:
        config = _configuration(conn)
    return bool(config) and (_state(config, now) == "running" or not config.get("reported"))


def _pence(price):
    if not isinstance(price, dict) or price.get("currency_code") != "GBP":
        return None
    try:
        amount = Decimal(str(price.get("amount")))
        if amount.is_finite() and 0 < amount <= 1000000 and amount * 100 % 1 == 0:
            return int(amount * 100)
    except InvalidOperation:
        pass
    return None


def _safe_items(items, source):
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if type(item_id) not in (str, int) or not re.fullmatch(r"[0-9]{1,20}", str(item_id)):
            continue
        price = _pence(item.get("price"))
        if source == "jane_norman" and (price is None or price >= 1000):
            continue
        yield str(item_id), (price, item)


def _buyer_card(item_id, item, price, seen_at):
    from alert_images import safe_listing_photo
    from vinted_home_feed import item_url

    def clean(field, limit):
        value = item.get(field)
        return " ".join(value.split())[:limit] if isinstance(value, str) else ""

    url = item_url(item.get("url"), item_id)
    title = clean("title", 240)
    if not (price and title and url):
        return None
    total = _pence(item.get("total_item_price"))
    photo = item.get("photo")
    photo_url = safe_listing_photo(photo.get("url")) if isinstance(photo, dict) else None
    created = item.get("home_created_at")
    available = item.get("home_available")
    return {
        "item_id": item_id, "title": title, "url": url, "photo_url": photo_url,
        "price": f"{Decimal(price) / 100:.2f}", "currency": "GBP",
        "total_price": f"{Decimal(total) / 100:.2f}" if total and total >= price else None,
        "brand": clean("brand_title", 120), "size": clean("size_title", 80),
        "condition": clean("condition", 60), "first_at": seen_at,
        "created_at": created if type(created) in (int, float) and 0 < created <= seen_at else None,
        "available": available if isinstance(available, bool) else None,
    }


def _observation(conn, source, items, seen_at, error):
    success = seen_at if error is None else None
    conn.execute("""INSERT INTO vinted_home_comparison_checks VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(source) DO UPDATE SET
        pages=pages+excluded.pages, cards=cards+excluded.cards, last_at=excluded.last_at,
        first_ok=COALESCE(first_ok,excluded.first_ok),
        last_ok=COALESCE(excluded.last_ok,last_ok), error=excluded.error""",
        (source, int(error is None), len(items), seen_at, success, success, error))


def observe(source, items, *, seen_at, started_at=None, error=None):
    if source not in SOURCES:
        raise ValueError("Unknown comparison source")
    with _database(timeout=LIVE_DB_TIMEOUT if source in ("seller", "buyer") else 5) as conn:
        config = _configuration(conn)
        if _state(config, seen_at) != "running" or seen_at < config["started_at"]:
            return
        if started_at is not None and config["started_at"] != started_at:
            return
        conn.execute("BEGIN IMMEDIATE")
        # A stop or replacement can arrive between the initial read and lock.
        if _configuration(conn) != config:
            return
        previous = conn.execute(
            "SELECT pages FROM vinted_home_comparison_checks WHERE source=?", (source,),
        ).fetchone()
        baseline = source != "seller" and not (previous and previous["pages"])
        safe_items = dict(_safe_items(items, source)) if error is None else {}
        if source == "buyer" and not baseline:
            for item_id, (price, item) in safe_items.items():
                if item.get("home_available") is False:
                    conn.execute(
                        "DELETE FROM vinted_home_comparison_buyer_cards WHERE item_id=?", (item_id,),
                    )
                    continue
                card = _buyer_card(item_id, item, price, seen_at)
                if card is None:
                    continue
                conn.execute("""INSERT OR IGNORE INTO vinted_home_comparison_buyer_cards
                    SELECT ?,?,? WHERE NOT EXISTS (
                        SELECT 1 FROM vinted_home_comparison_items WHERE
                        source='buyer' AND item_id=? AND baseline=1)""",
                    (item_id, seen_at, json.dumps(card, ensure_ascii=False), item_id))
        conn.executemany(
            "INSERT OR IGNORE INTO vinted_home_comparison_items VALUES (?,?,?,?,?)",
            [(source, item_id, seen_at, price, int(baseline)) for item_id, (price, _) in safe_items.items()],
        )
        _observation(conn, source, safe_items, seen_at, error)
    return True


class LiveHomeCapture:
    """Capture changed card IDs and occasional coverage from the live worker."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.path = None
        self.checked_until = 0
        self.started_at = None
        self.ends_at = 0
        self.pages = {}

    def capture(self, role, items, seen_at):
        now = self.clock()
        try:
            if self.path != db.DB_PATH:
                self.path = db.DB_PATH
                self.checked_until = 0
                self.started_at = None
                self.ends_at = 0
                self.pages.clear()
            if now >= self.checked_until:
                self.checked_until = now + LIVE_STATE_SECONDS
                with _database(timeout=LIVE_DB_TIMEOUT) as conn:
                    config = _configuration(conn)
                started_at = config["started_at"] if _state(config, seen_at) == "running" else None
                if started_at != self.started_at:
                    self.pages.clear()
                self.started_at = started_at
                self.ends_at = config.get("ends_at", 0)
            if self.started_at is None or seen_at >= self.ends_at:
                return
            ids = frozenset(str(item["id"]) for item in items)
            last_ids, last_at = self.pages.get(role, (None, 0))
            if ids == last_ids and now - last_at < LIVE_HEARTBEAT_SECONDS:
                return
            if observe(role, items, seen_at=seen_at, started_at=self.started_at):
                self.pages[role] = ids, now
        except sqlite3.Error:
            # Busy writes or reads never change the primary alert path.
            return


_live_home_capture = LiveHomeCapture()


def capture_live_home(role, items, seen_at):
    """Record cards before global notice deduplication without affecting delivery."""
    _live_home_capture.capture(role, items, seen_at)


def _reserve(now):
    with _database() as conn:
        config = _configuration(conn)
        if _state(config, now) != "running" or config["next_at"] > now:
            return None
        conn.execute("BEGIN IMMEDIATE")
        if _configuration(conn) != config:
            return None
        # Persist cadence before I/O, so a restart cannot spend another slot.
        position = config["position"]
        config["next_at"] = now + SPACING
        config["position"] = (position + 1) % len(JOBS)
        _save_configuration(conn, config)
        return JOBS[position], config["started_at"]


def permits_buyer_read(started_at):
    import alert_controls
    import vinted_home_controls as controls

    with _database() as conn:
        config = _configuration(conn)
        if _state(config, time.time()) != "running" or config["started_at"] != started_at:
            return False
        # If the ordinary buying Home worker is already live, record its
        # existing page reads and spend no additional account request here.
        return not controls.source_selected("buyer", conn) or alert_controls.state("home", conn).paused


def _cooldown(started_at, now, minimum, retry_after):
    with _database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        config = _configuration(conn)
        if _state(config, now) == "running" and config["started_at"] == started_at:
            config["next_at"] = max(config["next_at"], now + max(minimum, retry_after))
            _save_configuration(conn, config)


def report(*, now=None):
    now = time.time() if now is None else now
    with _database() as conn:
        conn.execute("BEGIN")
        config = _configuration(conn)
        result = {**_limits(config, now), "sources": {}, "cohorts": {}}
        if not config:
            return result
        result["sources"] = {
            row["source"]: dict(row) for row in conn.execute(
                "SELECT * FROM vinted_home_comparison_checks"
            )
        }
        upper = min(config.get("stopped_at") or now, config["ends_at"])
        for source, (label, *_filters) in COHORTS.items():
            rows = conn.execute("""SELECT list.price_pence,list.baseline,
                seller.first_at AS seller, buyer.first_at AS buyer,
                alert.sent_at AS sent, substr(alert.content,1,1)='🏠' AS home,
                list.first_at AS catalogue_at
                FROM vinted_home_comparison_items list
                LEFT JOIN vinted_home_comparison_items seller ON seller.source='seller'
                    AND seller.item_id=list.item_id
                LEFT JOIN vinted_home_comparison_items buyer ON buyer.source='buyer'
                    AND buyer.item_id=list.item_id
                LEFT JOIN alert_outbox alert ON alert.item_id=list.item_id AND alert.platform='vinted'
                    AND alert.status='sent' AND alert.sent_at>=? AND alert.sent_at<=?
                WHERE list.source=?""", (config["started_at"], upper, source)).fetchall()
            current = [row for row in rows if not row["baseline"]]
            prices = [row["price_pence"] for row in current if row["price_pence"] is not None]
            result["cohorts"][source] = {
                "label": label, "catalogue": len(rows), "newer": len(current),
                "seller": sum(row["seller"] is not None for row in current),
                "buyer": sum(row["buyer"] is not None for row in current),
                "home_alert": sum(row["sent"] is not None and row["home"] for row in current),
                "search_alert": sum(row["sent"] is not None and not row["home"] for row in current),
                "median_price": median(prices) / 100 if prices else None,
            }
        return result


def buyer_cards(*, limit=250, buyer_only=False):
    """Return public card evidence first observed after the buying feed baseline."""
    with _database() as conn:
        conn.execute("BEGIN")
        if not _configuration(conn):
            return []
        rows = conn.execute("""WITH cards AS (
            SELECT c.payload,c.first_at,c.item_id,
                EXISTS(SELECT 1 FROM vinted_home_comparison_items i
                    WHERE i.source='seller' AND i.item_id=c.item_id) AS also_seen_on_msj,
                EXISTS(SELECT 1 FROM alert_outbox a
                    WHERE a.platform='vinted' AND a.item_id=c.item_id AND a.status='sent') AS already_alerted
            FROM vinted_home_comparison_buyer_cards c)
            SELECT * FROM cards
            WHERE NOT ? OR (NOT also_seen_on_msj AND NOT already_alerted AND first_at BETWEEN
                (SELECT first_ok FROM vinted_home_comparison_checks WHERE source='seller') AND
                (SELECT last_ok FROM vinted_home_comparison_checks WHERE source='seller'))
            ORDER BY first_at DESC,item_id DESC LIMIT ?""",
            (int(buyer_only), -1 if limit is None else max(1, min(int(limit), 500))))
        return [
            dict(json.loads(row["payload"]), also_seen_on_msj=bool(row["also_seen_on_msj"]),
                 already_alerted=bool(row["already_alerted"]))
            for row in rows
        ]


def _buyer_sample(started_at, now):
    from vinted_buyer import BuyerError
    from vinted_home_feed import parse_home
    from vinted_home_transport import read_comparison_buyer_home

    if not permits_buyer_read(started_at):
        return None, None
    raw = db.get_parameter("home_monitor_status_buyer") or "{}"
    status = json.loads(raw)
    if status.get("http_status") in (403, 429) and status.get("retry_at", 0) > now:
        raise BuyerError("Buying Home cooldown already in progress.", status["http_status"],
                         retry_after=status["retry_at"] - now)
    html, _ = read_comparison_buyer_home(started_at)
    page = parse_home(html)
    if page.get("reason") == "ok":
        return page["items"], None
    return [], "unreadable_home"


def _catalogue_sample(client, source, now):
    with _database() as conn:
        cooling = conn.execute(
            """SELECT 1 FROM (
                SELECT 1 FROM search_health WHERE error='HTTP 429' AND last_attempt>=?
                UNION ALL
                SELECT 1 FROM vinted_keyword_variants WHERE error='HTTP 429' AND last_attempt>=?
            ) LIMIT 1""", (now - 900, now - 900),
        ).fetchone()
    if cooling:
        return [], "live_catalogue_cooldown"
    return client.search(catalogue_url(source), nbr_items=PAGE_SIZE, json=True), None


def _failure(exc):
    from polling import retry_after_seconds
    from pyVintedVN.requester import CatalogueRouteUnavailable

    if isinstance(exc, CatalogueRouteUnavailable):
        return "catalogue_route_unavailable", SPACING, 0
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status", None)
    wait = retry_after_seconds(response.headers.get("Retry-After"), default=0) if response is not None else getattr(exc, "retry_after", 0)
    wait = wait if isinstance(wait, (float, int)) and math.isfinite(wait) and wait > 0 else 0
    if status == 429:
        return "rate_limited", 900, wait
    if status in (401, 403) or getattr(exc, "reason", None) in {"security_challenge", "credentials"}:
        return "access_refused", DURATION, wait
    if getattr(exc, "reason", None) == "busy":
        return "buyer_busy", SPACING, 0
    if getattr(exc, "reason", None) == "account_unavailable":
        return "account_unavailable", SPACING, 0
    return "unavailable", 180, wait


def _finish(now):
    result = report(now=now)
    if result["state"] not in {"stopped", "finished"}:
        return
    from finder_shortlist import buyer_comparison_picks

    result["buyer_shortlist_count"] = len(buyer_comparison_picks(buyer_cards(limit=None, buyer_only=True)))
    with _database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        config = _configuration(conn)
        if config.get("started_at") != result["started_at"] or config.get("reported"):
            return
        LOGGER.info("MSJ Home comparison complete %s", json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        config["reported"] = True
        _save_configuration(conn, config)


def run():
    from pyVintedVN.items.items import Items
    from pyVintedVN.requester import Requester
    from vinted_buyer_priority import yield_to_purchase

    requester = Requester(shared_config=True, single_attempt=True)
    client = Items(client=requester)
    alarm = getattr(signal, "alarm", None)
    if alarm is not None:
        previous_handler = signal.signal(signal.SIGALRM, signal.SIG_DFL)
    LOGGER.info("MSJ Home comparison worker started")
    try:
        while True:
            if alarm is not None:
                alarm(90)
            now = time.time()
            with _database() as conn:
                config = _configuration(conn)
            if _state(config, now) != "running":
                if config and not config.get("reported"):
                    _finish(now)
                return
            reservation = _reserve(now)
            if reservation is None:
                time.sleep(3)
                continue
            source, started_at = reservation
            minimum, wait = SPACING, 0
            try:
                yield_to_purchase()
                items, error = (
                    _buyer_sample(started_at, now) if source == "buyer"
                    else _catalogue_sample(client, source, now)
                )
            except Exception as exc:  # Isolated optional background observation.
                items = []
                error, minimum, wait = _failure(exc)
                if error in {"access_refused", "rate_limited"}:
                    LOGGER.info("MSJ Home comparison paused source=%s reason=%s", source, error)
            finished = time.time()
            _cooldown(started_at, finished, minimum, wait)
            if items is not None:
                observe(source, items, seen_at=finished, started_at=started_at, error=error)
    finally:
        requester.session.close()
        if alarm is not None:
            alarm(0)
            signal.signal(signal.SIGALRM, previous_handler)
