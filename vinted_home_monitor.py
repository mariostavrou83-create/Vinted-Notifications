"""Bounded Home discovery; only existing Telegram user taps can purchase.

Each selected Home feed uses its own verified account and lock.
No cookie copies, login, renewal, solver tasks or checkout writes originate here.
"""

import json
import math
import os
import re
import signal
import sqlite3
import time
from collections import OrderedDict, deque
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import db
import search_settings
import vinted_accounts
import vinted_buyer as buyer
import vinted_home_controls as controls
import vinted_seller as seller
from logger import get_logger
from vinted_buyer_priority import yield_to_purchase
from vinted_home_feed import MAX_ITEMS, parse_home, parse_listing
import vinted_home_activity as activity
import vinted_home_comparison as comparison
from vinted_home_matching import match_candidate, womens_clothing
from vinted_home_sizes import over_limit
from vinted_home_transport import HomeReader, HomeReadTimeout, read_html
from vinted_home_handoff import HomeHandoff

logger = get_logger(__name__)
INTERVAL = 60
MAX_DETAILS = 6
PAGE_BUDGET = 1 + MAX_DETAILS
REPEAT_INTERVAL = 32
CYCLE_SECONDS = 30
DETAIL_SPACING_SECONDS = CYCLE_SECONDS / MAX_DETAILS
FAST_START_SECONDS = 8
FAST_STEP_SECONDS = 90
FAST_STEP_CHECKS = 6
FAST_STATUS_SECONDS = 5
PRIORITY_SECONDS = 3
LOCAL_RETRY_SECONDS = 0.15
LOCAL_RETRY_LIMIT = 12
RATE_RECOVERY_SECONDS = 600
MAX_RATE_LIMIT_LEVEL = 4
WORKER_STALL_SECONDS = 180
MAX_AGE = 180
STORAGE_RETRY_SECONDS = 1
TIMEOUT_RETRY_SECONDS = 5
ROLES = ("seller",)
COUNTERS = (
    "candidates",
    "checked",
    "fresh",
    "matched",
    "alerts",
    "rejected_age",
    "rejected_match",
    "duplicates",
    "age_unverified",
    "age_expired",
    "skipped_redirect",
    "listing_unavailable",
    "details_unverified",
    "global_blocked",
    "scope_miss",
    "size_miss",
    "budget_or_exclusions",
    "style_miss",
    "photo_checked",
    "photo_matches",
    "card_screened",
    "feed_verified",
    "previously_seen_expired",
    "womens_listing_age_checked",
    "womens_listing_under_3m",
    "womens_listing_under_5m",
    "womens_listing_under_10m",
)
STATUS_LOG = (
    "Vinted Home monitor: role=%s code=%s detail=%s stage=%s http=%s retry_at=%s "
    + " ".join(f"{name}=%s" for name in COUNTERS)
    + " rate_limit_level=%s detail_spacing_seconds=%s detail_retry_at=%s"
    + " target_seconds=%s scheduled_seconds=%s measured_seconds=%s"
)
ERROR_CODES = frozenset(
    {
        "busy",
        "security_challenge",
        "credentials",
        "rate_limited",
        "network",
        "account_changed",
        "session_refresh",
        "saved_session",
        "source_unavailable",
        "age_unverified",
        "response_too_large",
        "response_time_unverified",
    }
)
SOURCE_CODES = frozenset(
    {
        "invalid_document",
        "home_cards_unavailable",
        "home_not_authenticated",
        "home_auth_unverified",
    }
)


def enabled():
    return db.get_parameter("home_monitor_enabled") == "1"


def temporary_read_error(exc):
    return (exc.reason == "network" and exc.status is None) or (
        exc.reason in {"unreadable", "http_error", "network"}
        and type(exc.status) is int and 500 <= exc.status < 600
    )


def storage_busy(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc).lower() in {"database is locked", "database table is locked", "database is busy"}


def saved_time(status, key):
    value = status.get(key)
    return value if type(value) in (int, float) and 0 <= value < 4102444800 else 0


def active_searches():
    from home_search_scope import active_searches as home_searches

    return home_searches()


def global_filters_allow(item):
    """Existing blocked words/countries cannot disappear on the Home route."""
    from core import contains_banwords

    words = db.get_parameter("banwords")
    if words and contains_banwords(
        item.get("title", "") + " " + item.get("description", ""), words
    ):
        return False
    allowed = db.get_allowlist()
    # Home does not infer seller location from currency or from the buyer.
    def normalize(country):
        value = str(country or "").strip().upper()
        return "GB" if value in {"UK", "UNITED KINGDOM", "GREAT BRITAIN"} else value

    return not allowed or normalize(item.get("seller_country")) in {normalize(x) for x in allowed}


def _account_ready(role, *, verified_ids):
    if not controls.source_selected(role):
        return "source_not_selected"
    if not vinted_accounts.separated():
        return "not_separated"
    if not (Path(db.DB_PATH).resolve().parent / "vinted-buyer.key").is_file():
        return "key_missing"
    with vinted_accounts.account_scope(role), closing(
        search_settings.connection()
    ) as conn:
        table = vinted_accounts.account_table("vinted_buyer")
        row = conn.execute(
            f"SELECT user_id,session,verified_at FROM {table} WHERE id=1"
        ).fetchone()
        if not row or not all(row):
            return "account_unavailable"
        verified_ids[role] = row[0]
    return None


def _page(role, url):
    if not controls.source_selected(role):
        raise buyer.BuyerError("This Home account is not selected.", reason="account_changed")
    account = seller if role == "seller" else buyer
    with vinted_accounts.account_scope(role), account.exclusive():
        yield_to_purchase()
        client = account.connected_client(solve_challenges=False, allow_refresh=False)
        try:
            if client.account_role != role:
                raise buyer.BuyerError(
                    "Home account did not match.", reason="account_changed"
                )
            yield_to_purchase()
            return read_html(client, url)
        finally:
            client.session.close()


def has_listing_title(item):
    title = item.get("title")
    return isinstance(title, str) and 0 < len(title.strip()) <= 500


def detail_priority(item):
    """Order detail reads only. The listing must still prove its category."""
    if womens_clothing(item):
        return 0
    # Some UK Home cards have only a size and an item URL. The URL slug
    # is useful for scheduling but never supplies a title or proves a match.
    text = (item.get("title") or item.get("url") or "")[:500]
    size = item.get("size_title") or ""
    if (over_limit(size, text) or "5" in item.get("category_ids", ())
            or re.search(r"\b(?:men|mens|boys?|kids?|girls?|baby|bags?|shoes?|trainers?|boots?)\b", text, re.I)):
        return 3
    if re.search(r"\b(?:dress|skirt|blouse|cami|top|cardigan|jumper|trousers|jeans|jacket|coat|hoodie|knitwear)\b",
                 text, re.I):
        return 1
    return 2


def _publish(item, search, match, age, role, *, now):
    """One atomic global seen/outbox insertion, without search watermark changes."""
    import vinted_alerts

    if not controls.source_selected(role) or not womens_clothing(item) or not has_listing_title(item):
        return False
    observed = age.get("checked_at")
    upper = age.get("max_age_seconds")
    if (
        age.get("verified") is not True
        or type(observed) not in (int, float)
        or type(upper) not in (int, float)
        or not math.isfinite(observed)
        or not math.isfinite(upper)
        or not 0 <= upper <= MAX_AGE
        or observed > now
        or now >= observed + MAX_AGE - upper
    ):
        return False
    price = item["price"]
    raw = dict(item)
    photos = item.get("photos") or []
    photo = photos[0] if photos else (item.get("photo") or {}).get("url")
    listing = SimpleNamespace(
        id=item["id"],
        title=item["title"],
        url=item["url"],
        price=price["amount"],
        currency=price["currency_code"],
        photo=photo,
        brand_title=item.get("brand_title"),
        size_title=item.get("size_title"),
        raw_data=raw,
    )
    if not search:
        search = {"id": None, "query": "", "query_name": "Personalised Home recommendation"}
    details = vinted_alerts.snapshot(listing, search)
    details.update(
        description_pending=False,
        description_checked=True,
        description_state="available" if item.get("description_complete") else "unavailable",
        description_complete=bool(item.get("description_complete")),
        gallery_checked=not bool(search["id"]),
        home_discovery={
            "version": 1,
            "source_role": role,
            "all_recommendations": True,
            "womens_clothing": True,
            "size_title": item.get("size_title", ""),
            "reason": match["reason"] if match else "recommendation",
            "observed_at": observed,
            "max_age_seconds": upper,
            "expires_at": observed + MAX_AGE - upper,
        },
    )
    first_seen_at = age.get("first_seen_at")
    if type(first_seen_at) in (int, float) and math.isfinite(first_seen_at) and 0 < first_seen_at <= now:
        details["home_discovery"]["first_seen_at"] = first_seen_at
    # Discovery uses its own proven style evidence. Existing keyword searches
    # still require their exact words, unchanged in the normal alert pipeline.
    details.pop("keyword_evidence", None)
    details.pop("keyword_description", None)
    return db.add_item_to_db(
        id=item["id"],
        title=item["title"],
        query_id=search["id"],
        price=listing.price,
        currency=listing.currency,
        timestamp=observed,
        photo_url=photo,
        update_search_timestamp=False,
        alert={
            "url": item["url"],
            "search_name": search["query_name"] or f"Search #{search['id']}",
            "reference_id": search.get("reference_id"),
            "vinted_details": details,
            "content": vinted_alerts.fast_text(listing, search, details),
        },
    )


def _record_decision(item, observed, outcome, role, query_id=None):
    from vinted_home_activity import record

    try:
        record(item, observed, outcome)
    except sqlite3.Error as exc:
        logger.warning("Home activity history deferred: %s", type(exc).__name__)
    logger.info(
        "Home listing reviewed: role=%s item=%s result=%s guide=%s title=%r brand=%r size=%r "
        "categories=%r price=%s",
        role, item["id"], outcome, query_id, item["title"][:100], (item.get("brand_title") or "")[:60],
        (item.get("size_title") or "")[:60], item.get("category_ids", [])[:12], item["price"]["amount"],
    )


class Monitor:
    def __init__(self, *, clock=time.time, fetch=None, source_role="seller"):
        self.role = source_role
        self.roles = (source_role,)
        self.clock = clock
        self.reader = HomeReader()
        self.home_handoff = HomeHandoff()
        self.fetch = fetch if fetch is not None else self.read_page
        self.verified_ids = {}
        self.started = False
        self.next_home = {role: 0 for role in self.roles}
        self.empty_home_at = dict.fromkeys(self.roles, None)
        self.pending = {role: deque() for role in self.roles}
        self.pending_notifications = {role: OrderedDict() for role in self.roles}
        self.deadline = {role: 0 for role in self.roles}
        self.page_reads = {role: deque() for role in self.roles}
        self.detail_reads = {role: deque() for role in self.roles}
        self.last_stage = dict.fromkeys(self.roles, None)
        self.counts = {role: dict.fromkeys(COUNTERS, 0) for role in self.roles}
        self.examined = OrderedDict()
        # One later recommendation may complete missing listing data. New cards
        # always get the available read slots first.
        self.recheck_until = {}
        self.searches = []
        self.searches_until = 0
        self.retry_at = dict.fromkeys(self.roles, 0)
        self.reconnect_wait_since = {}
        self.next_reconnect_check = dict.fromkeys(self.roles, 0)
        self.rate_limit_level = dict.fromkeys(self.roles, 0)
        self.rate_recovery_at = dict.fromkeys(self.roles, 0)
        self.next_detail_at = dict.fromkeys(self.roles, 0)
        self.detail_retry_at = dict.fromkeys(self.roles, 0)
        self.last_detail_failure = dict.fromkeys(self.roles, 0)
        self.last_detail_ok = dict.fromkeys(self.roles, 0)
        self.last_home_at = dict.fromkeys(self.roles, 0)
        self.measured_seconds = dict.fromkeys(self.roles, None)
        self.target = controls.target_seconds()
        self.fast_home = os.environ.get("MSJ_HOME_FAST") == "1"
        self.local_warmup = True
        self.check_target_at = 0
        self.scheduled_seconds = max(self.target, FAST_START_SECONDS)
        self.speedup_at = self.clock() + FAST_STEP_SECONDS
        self.fast_checks = 0
        self.last_status = dict.fromkeys(self.roles, None)
        self.busy_count = dict.fromkeys(self.roles, 0)
        self.busy_logged_at = dict.fromkeys(self.roles, float("-inf"))
        self.unwritten_status = {}
        self.next_status_write = dict.fromkeys(self.roles, 0)
        self.read_delays = {role: {"home": 0, "listing": 0} for role in self.roles}
        for role in self.roles:
            try:
                saved = json.loads(
                    db.get_parameter("home_monitor_status_" + role) or "{}"
                )
                if not isinstance(saved, dict):
                    continue
                delays = saved.get("read_delays")
                if not isinstance(delays, dict):
                    delays = {"home": saved.get("empty_page_delay")}
                for stage in self.read_delays[role]:
                    delay = delays.get(stage)
                    if type(delay) is int and 0 <= delay <= 300:
                        self.read_delays[role][stage] = delay
                self.retry_at[role] = saved_time(saved, "retry_at")
                reconnect_wait = saved_time(saved, "reconnect_wait_since")
                if 0 < reconnect_wait < self.retry_at[role]:
                    self.reconnect_wait_since[role] = reconnect_wait
                self.detail_retry_at[role] = saved_time(saved, "detail_retry_at")
                self.last_detail_failure[role] = saved_time(saved, "last_detail_failure")
                self.last_detail_ok[role] = saved_time(saved, "last_detail_ok")
                self.last_home_at[role] = saved_time(saved, "last_home_at")
                scheduled = saved.get("scheduled_seconds")
                speedup_at = saved_time(saved, "speedup_at")
                if (
                    self.target and saved.get("target_seconds") == self.target
                    and type(scheduled) in (int, float) and self.target <= scheduled <= INTERVAL
                    and (self.clock() - self.last_home_at[role] < 900 or speedup_at > self.clock())
                ):
                    self.scheduled_seconds = scheduled
                    self.speedup_at = max(self.speedup_at, speedup_at)
                level = saved.get("rate_limit_level", 0)
                recovery = saved.get("rate_recovery_at", 0)
                if (
                    type(level) is int and 0 < level <= MAX_RATE_LIMIT_LEVEL
                    and type(recovery) in (int, float) and 0 < recovery < 4102444800
                ):
                    self.rate_limit_level[role] = level
                    self.rate_recovery_at[role] = recovery
                    self.local_warmup = False
            except (ValueError, TypeError):
                pass

    def read_page(self, role, url):
        if not self.target:
            return _page(role, url)
        result = self.reader.fetch(role, url)
        # The owner can replace the saved login between the readiness check
        # and the reader acquiring its account lock. Discard that raced read.
        if self.reader.client._verified_session[0] != self.verified_ids[role]:
            self.discard_account_cards(role)
            raise buyer.BuyerError("The verified Home account changed.", reason="account_changed")
        return result

    def discard_account_cards(self, role):
        self.home_handoff.close()
        self.reader.close()
        self.pending[role].clear()
        self.pending_notifications[role].clear()
        self.examined.clear()
        self.recheck_until.clear()
        self.empty_home_at[role] = None

    def can_share_home_slots(self, role):
        return (
            self.target and self.scheduled_seconds < DETAIL_SPACING_SECONDS
            and not self.rate_limit_level[role] and self.empty_home_at[role] is None
        )

    def detail_spacing(self, role):
        if self.can_share_home_slots(role):
            return self.scheduled_seconds
        return min(INTERVAL, DETAIL_SPACING_SECONDS * 2 ** self.rate_limit_level[role])

    def read_retry_minimum(self, role, exc):
        # Only a timeout before headers qualifies. Partial bodies, provider
        # responses and active rate recovery keep their normal waits.
        if (self.target and isinstance(exc, HomeReadTimeout)
                and exc.status is None and exc.retry_after == 0
                and not self.rate_limit_level[role]):
            # The scheduler may use fractional steps during recovery. Saved
            # read delays are integer seconds, including across a restart.
            return max(TIMEOUT_RETRY_SECONDS, math.ceil(self.scheduled_seconds))
        return INTERVAL

    def next_read_delay(self, role, stage, exc=None):
        minimum = self.read_retry_minimum(role, exc)
        delay = min(300, max(minimum, self.read_delays[role][stage] * 2))
        self.read_delays[role][stage] = delay
        return delay

    def finish_empty_home_window(self, role):
        if self.empty_home_at[role] is not None:
            self.retry_at[role] = max(self.retry_at[role], self.next_home[role])
            self.empty_home_at[role] = None

    def write_status(self, role):
        if role not in self.unwritten_status or self.clock() < self.next_status_write[role]:
            return
        try:
            with closing(db._connect(timeout=0.1)) as conn, conn:
                conn.execute(
                    "INSERT INTO parameters(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ("home_monitor_status_" + role, self.unwritten_status[role]),
                )
        except sqlite3.OperationalError as exc:
            if not storage_busy(exc):
                raise
            self.next_status_write[role] = self.clock() + STORAGE_RETRY_SECONDS
        else:
            self.unwritten_status.pop(role)

    def retry_ready(self, role, now):
        if now >= self.retry_at[role]:
            self.reconnect_wait_since.pop(role, None)
            return True
        since = self.reconnect_wait_since.get(role)
        if since is None or now < self.next_reconnect_check[role]:
            return False
        self.next_reconnect_check[role] = now + 2
        # A new same-role identity check is recorded atomically with the
        # verified connection. Ordinary cookie rotations do not advance it.
        table = "vinted_seller" if role == "seller" else "vinted_buyer"
        try:
            with closing(db._connect(timeout=0.1)) as conn:
                verified = conn.execute(
                    f"""SELECT 1 FROM {table} a JOIN finder_listing_accounts g ON g.role=?
                    WHERE a.id=1 AND a.session IS NOT NULL AND a.user_id IS NOT NULL
                    AND a.verified_at>? AND a.verified_at<=? AND g.blocked_at IS NULL""",
                    (role, since, now),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if not storage_busy(exc):
                raise
            logger.warning("Home verified reconnect check deferred by SQLite lock: role=%s", role)
            return False
        if not verified:
            return False
        self.reconnect_wait_since.pop(role)
        self.retry_at[role] = 0
        self.next_home[role] = now
        self.reader.close()
        logger.info("Vinted Home monitor resuming after verified reconnect: role=%s", role)
        return True

    def status(self, role, code, stage, http_status=None, *, detail_code=""):
        now = self.clock()
        if code != "busy":
            self.busy_count[role] = 0
        elif self.fast_home and self.target == 1:
            if 0 <= now - self.busy_logged_at[role] < 1:
                return
            self.busy_logged_at[role] = now
        if code == "checked" and http_status == 200:
            self.read_delays[role][stage] = 0
            if stage == "listing":
                self.detail_retry_at[role] = 0
                self.last_detail_ok[role] = now
        if (
            code == "checked" and http_status == 200 and self.rate_limit_level[role]
            and now >= self.rate_recovery_at[role]
        ):
            self.rate_limit_level[role] -= 1
            self.rate_recovery_at[role] = (
                now + RATE_RECOVERY_SECONDS if self.rate_limit_level[role] else 0
            )
        state = (code, stage, http_status, self.target, self.scheduled_seconds, self.rate_limit_level[role])
        previous = self.last_status[role]
        if (
            self.target and state[:3] == ("checked", "home", 200)
            and not self.counts[role]["alerts"] and previous
            and previous[0] == state and now - previous[1] < FAST_STATUS_SECONDS
        ):
            return
        data = {
            "code": code,
            "stage": stage,
            "checked_at": now,
            "detail_code": detail_code if detail_code in SOURCE_CODES else "",
            "retry_at": self.retry_at[role],
            "reconnect_wait_since": self.reconnect_wait_since.get(role, 0),
            "rate_limit_level": self.rate_limit_level[role],
            "rate_recovery_at": self.rate_recovery_at[role],
            "read_delays": self.read_delays[role],
            "detail_retry_at": self.detail_retry_at[role],
            "last_detail_failure": self.last_detail_failure[role],
            "last_detail_ok": self.last_detail_ok[role],
            "last_home_at": self.last_home_at[role],
            "target_seconds": self.target,
            "scheduled_seconds": self.scheduled_seconds if self.target else None,
            "measured_seconds": self.measured_seconds[role],
            "speedup_at": self.speedup_at,
            "http_status": (
                http_status
                if type(http_status) is int and 100 <= http_status <= 599
                else None
            ),
            **self.counts[role],
        }
        snapshot = data
        if self.empty_home_at[role] is not None:
            data["retry_at"] = max(self.retry_at[role], self.next_home[role])
            if stage == "listing" or code == "busy":
                # A listing can finish while Home remains unreadable. Preserve the
                # Home incident and separately log the actual listing outcome.
                snapshot = dict(
                    data, code="source_unavailable", stage="home", http_status=200,
                    detail_code="home_cards_unavailable", checked_at=self.empty_home_at[role],
                )
        self.unwritten_status[role] = json.dumps(snapshot, separators=(",", ":"))
        self.write_status(role)
        self.last_status[role] = (state, now)
        logger.info(
            STATUS_LOG,
            role,
            code,
            data["detail_code"],
            stage,
            data["http_status"],
            data["retry_at"],
            *(data[key] for key in COUNTERS),
            self.rate_limit_level[role],
            self.detail_spacing(role),
            self.detail_retry_at[role],
            data["target_seconds"],
            data["scheduled_seconds"],
            data["measured_seconds"],
        )

    def remember(self, item_id, now):
        self.examined[str(item_id)] = now
        self.examined.move_to_end(str(item_id))
        while self.examined and (
            len(self.examined) > 2000 or next(iter(self.examined.values())) < now - 1800
        ):
            self.examined.popitem(last=False)

    def tick(self):
        now = self.clock()
        self.home_handoff.remaining()  # Expire a handoff even on an idle tick.
        for role in self.roles:
            self.write_status(role)
        if not enabled():
            self.home_handoff.close()
            if self.started:
                self.reader.close()
                for role in self.roles:
                    self.pending[role].clear()
                    self.pending_notifications[role].clear()
                    self.finish_empty_home_window(role)
                    self.status(role, "disabled", "idle")
            self.started = False
            self.searches_until = 0
            return
        if not self.started:
            self.next_home = {self.role: now}
            self.started = True
        if now >= self.check_target_at:
            target = controls.target_seconds()
            self.check_target_at = now + 5
            if target != self.target:
                self.home_handoff.close()
                self.target = target
                self.reader.close()
                self.local_warmup = not any(self.rate_limit_level.values())
                self.scheduled_seconds = max(target, FAST_START_SECONDS)
                self.speedup_at = now + FAST_STEP_SECONDS
                self.fast_checks = 0
                for role in self.roles:
                    self.pending[role].clear()
                    self.measured_seconds[role] = None
                    self.finish_empty_home_window(role)
                    self.next_home[role] = max(now, self.retry_at[role])
        for role in self.roles:
            if not self.retry_ready(role, now):
                continue
            reads = self.page_reads[role]
            while reads and reads[0] <= now - INTERVAL:
                reads.popleft()
            detail_reads = self.detail_reads[role]
            while detail_reads and detail_reads[0] <= now - INTERVAL:
                detail_reads.popleft()
            if self.pending_notifications[role]:
                stage = "publish"
            elif self.target:
                stage = self.fast_stage(role, now)
                if stage is None:
                    continue
            else:
                if now >= self.deadline[role] or now >= self.next_home[role]:
                    self.pending[role].clear()
                stage = "listing" if self.pending[role] else "home"
                if stage == "home" and now < self.next_home[role]:
                    continue
                if stage == "listing" and now < max(self.next_detail_at[role], self.detail_retry_at[role]):
                    continue
                if len(reads) >= PAGE_BUDGET:
                    continue
            previous_stage, previous_home = self.last_stage[role], self.next_home[role]
            keep_handoff = False
            try:
                previous_id = self.verified_ids.get(role)
                reason = _account_ready(role, verified_ids=self.verified_ids)
                if reason:
                    self.reader.close()
                    self.pending[role].clear()
                    self.pending_notifications[role].clear()
                    self.empty_home_at[role] = None
                    self.retry_at[role] = now + 300
                    if reason == "account_unavailable":
                        self.reconnect_wait_since[role] = now
                    self.next_home[role] = self.retry_at[role]
                    self.status(role, reason, "identity")
                    return
                if previous_id is not None and previous_id != self.verified_ids[role]:
                    self.discard_account_cards(role)
                    self.next_home[role] = now
                    return
                if now >= self.searches_until:
                    try:
                        self.searches = active_searches()
                    except sqlite3.OperationalError as exc:
                        # Guides only enrich a Home alert. A busy guide read
                        # must not put the seller feed into a five-minute wait.
                        self.searches = []
                        logger.warning("Home buying-guide read deferred: error_type=%s", type(exc).__name__)
                    self.searches_until = now + 30
                searches = self.searches
                if stage == "publish":
                    self.publish_pending(role)
                    return
                self.last_stage[role] = stage
                if stage == "home":
                    if self.fast_home and self.target == 1:
                        # Cover the gap after this GET releases the account:
                        # parsing may discover a detail read for the next tick.
                        self.home_handoff.begin(self.verified_ids.get(role))
                    reads.append(now)
                    self.home(role, now)
                    keep_handoff = self.keep_home_handoff(role)
                else:
                    self.listing(role, searches, now)
            except buyer.BuyerError as exc:
                code = exc.reason if exc.reason in ERROR_CODES else "error"
                # The account lock and purchase-priority checks raise "busy"
                # before the GET. A response or provider wait always wins.
                if code == "busy" and (exc.status is not None or exc.retry_after or exc.stage != "request"):
                    code = "rate_limited" if exc.status == 429 else "error"
                if code != "busy":
                    rate_limited = code == "rate_limited" and exc.status == 429
                    temporary_read = exc.stage in {"request", "listing_page"} and temporary_read_error(exc)
                    if not self.target or not (rate_limited or temporary_read):
                        self.pending[role].clear()
                    delay = exc.retry_after
                    delay = (
                        delay
                        if type(delay) in (int, float)
                        and math.isfinite(delay)
                        and delay >= 0
                        else 0
                    )
                    if rate_limited:
                        self.local_warmup = False
                        level = min(MAX_RATE_LIMIT_LEVEL, self.rate_limit_level[role] + 1)
                        self.rate_limit_level[role] = level
                        minimum = min(300, INTERVAL * 2 ** (level - 1))
                        self.retry_at[role] = self.clock() + max(minimum, delay)
                        self.rate_recovery_at[role] = self.retry_at[role] + RATE_RECOVERY_SECONDS
                        if self.target:
                            self.scheduled_seconds = min(INTERVAL, max(FAST_START_SECONDS, self.scheduled_seconds * 2))
                            self.speedup_at = self.rate_recovery_at[role]
                            self.fast_checks = 0
                            self.next_detail_at[role] = self.retry_at[role] + min(15, self.detail_spacing(role))
                    elif (
                        self.target and isinstance(exc, HomeReadTimeout) and exc.stage == "identity"
                        and exc.status is None and exc.retry_after == 0 and not self.rate_limit_level[role]
                    ):
                        # Reopen Home with a fresh identity check. Failure in the
                        # middle of a listing must not reset the Home backoff.
                        self.retry_at[role] = self.clock() + self.next_read_delay(role, "home", exc)
                    elif temporary_read:
                        self.retry_at[role] = self.clock() + max(self.next_read_delay(role, stage, exc), delay)
                    else:
                        failure_at = self.clock()
                        self.retry_at[role] = failure_at + max(300, delay)
                        if code == "credentials" and exc.status == 401 and delay == 0:
                            self.reconnect_wait_since[role] = failure_at
                        elif (self.target and code == "network" and exc.stage == "identity"
                              and exc.status is None and exc.retry_after == 0
                              and not self.rate_limit_level[role] and self.empty_home_at[role] is None):
                            # Keep the account hold unless another worker verifies
                            # this role after the outage. Home still verifies
                            # its own new client before it can read a page.
                            self.reconnect_wait_since[role] = failure_at
                            self.next_reconnect_check[role] = failure_at + max(
                                TIMEOUT_RETRY_SECONDS, self.scheduled_seconds
                            )
                    self.finish_empty_home_window(role)
                    self.next_home[role] = self.retry_at[role]
                else:
                    # A local lock or purchase priority is checked before the
                    # Home/listing GET. Keep the slot and retry after yielding.
                    if reads and reads[-1] == now:
                        reads.pop()
                    if stage == "listing" and detail_reads and detail_reads[-1] == now:
                        detail_reads.pop()
                    delay = 1 if self.target else 5
                    if self.fast_home and self.target == 1 and stage in {"home", "listing"}:
                        # A blocked listing may have reserved a due Home
                        # slot. Undo that reservation along with the read.
                        self.last_stage[role] = previous_stage
                        self.next_home[role] = previous_home
                        if self.busy_count[role] < LOCAL_RETRY_LIMIT:
                            self.busy_count[role] += 1
                            delay = LOCAL_RETRY_SECONDS
                    self.retry_at[role] = self.clock() + delay
                    if stage == "home":
                        self.next_home[role] = self.retry_at[role]
                    else:
                        self.next_detail_at[role] = self.retry_at[role]
                self.status(role, code, stage, exc.status)
            except Exception as exc:  # noqa: BLE001 -- isolate parsing/storage failures
                if storage_busy(exc):
                    self.defer_storage(role, stage)
                    return
                self.pending[role].clear()
                self.empty_home_at[role] = None
                self.retry_at[role] = self.clock() + 300
                self.next_home[role] = self.retry_at[role]
                self.status(role, "error", stage)
                logger.warning(
                    "Vinted Home monitor paused: error_type=%s", type(exc).__name__
                )
            finally:
                if not keep_handoff:
                    self.home_handoff.close()
            return  # At most one account page per tick; release before any wait.

    def keep_home_handoff(self, role):
        """An imminent unchecked card, except known exclusions, retains the handoff."""
        remaining = self.home_handoff.remaining()
        now = self.clock()
        pending = self.pending[role]
        if (not remaining or not pending or not self.fast_home or self.target != 1
                or self.retry_at[role] > now or self.detail_retry_at[role] > now
                or self.rate_limit_level[role]):
            return False
        card = pending[0]
        identifier = str(card["id"])
        if (identifier in self.examined or identifier in self.recheck_until
                or detail_priority(card) > 2):
            return False
        due = max(now, self.next_detail_at[role])
        if len(self.detail_reads[role]) >= MAX_DETAILS:
            if not self.can_share_home_slots(role):
                return False
            due = max(due, self.next_home[role])
        return due < min(now + remaining, card["_home_verify_until"])

    def fast_stage(self, role, now):
        pending = self.pending[role]
        while pending and pending[0]["_home_verify_until"] <= now:
            pending.popleft()
        home_due = now >= self.next_home[role]
        # After the ordinary detail allowance, alternate between refreshing
        # Home and spending a due refresh slot on its newest unverified card.
        share = home_due and self.can_share_home_slots(role)
        if share and self.fast_home and self.target == 1 and pending:
            # Keep the ordinary six detail reads per minute. Spend an extra
            # due Home slot on a never-checked card, except known exclusions,
            # while its original freshness deadline remains valid. The
            # three-second window ranks new cards first; it must not strand an
            # unchecked card after local contention or a short burst. This
            # replaces, rather than adds, a GET.
            card = pending[0]
            share = (str(card["id"]) not in self.recheck_until
                     and 0 <= now - card["_home_first_seen_at"] < MAX_AGE
                     and detail_priority(card) <= 2)
        detail_slot = len(self.detail_reads[role]) < MAX_DETAILS or share
        listing_due = (
            pending and detail_slot
            and now >= max(self.next_detail_at[role], self.detail_retry_at[role])
        )
        if listing_due and (not home_due or self.last_stage[role] == "home"):
            return "listing"
        return "home" if home_due else None

    def wait_seconds(self):
        if not self.target or not self.started:
            return 1
        role = self.role
        next_read = self.next_home[role]
        if self.pending_notifications[role]:
            next_read = min(next_read, self.clock())
        if self.pending[role] and len(self.detail_reads[role]) < MAX_DETAILS:
            next_detail = max(self.next_detail_at[role], self.detail_retry_at[role])
            next_read = min(next_read, next_detail)
        due = max(next_read, self.retry_at[role])
        return min(1, max(0.05, due - self.clock()))

    def home_succeeded(self, role, started, http_status):
        self.empty_home_at[role] = None
        now = self.clock()
        previous = self.last_home_at[role]
        self.measured_seconds[role] = round(now - previous, 3) if 0 < previous < now <= previous + 300 else None
        self.last_home_at[role] = now
        if self.target:
            self.fast_checks += 1
            # Only a successful authenticated page can end local warm-up.
            # A server refusal, including one restored after restart, keeps
            # its original wait and recovery schedule.
            if (self.fast_home and self.local_warmup and self.target == 1 and http_status == 200
                    and not self.rate_limit_level[role] and now >= self.rate_recovery_at[role]
                    and now >= max(self.retry_at[role], self.detail_retry_at[role])):
                self.scheduled_seconds = self.target
                self.local_warmup = False
            elif self.fast_checks >= FAST_STEP_CHECKS and now >= self.speedup_at:
                self.scheduled_seconds = max(self.target, self.scheduled_seconds / 2)
                self.speedup_at = now + FAST_STEP_SECONDS
                self.fast_checks = 0
            self.next_home[role] = started + self.scheduled_seconds
        self.status(role, "checked", "home", http_status)

    def home(self, role, now):
        self.next_home[role] = now + (self.scheduled_seconds if self.target else INTERVAL)
        self.counts[role] = dict.fromkeys(COUNTERS, 0)
        html, observed = self.fetch(role, buyer.BASE + "/")
        received_at = self.clock()
        result = parse_home(html)
        if result.get("reason") != "ok":
            self.reader.close()
            delay = 300
            authenticated_empty = (
                result.get("reason") == "home_cards_unavailable" and result.get("authenticated") is True
            )
            if authenticated_empty:
                delay = self.next_read_delay(role, "home")
                # A valid price and attributed MSJ recommendation on the same
                # card means the feed responded. Cap this parse retry only.
                attributed = (result.get("shape") or {}).get("home_cards_with_uk_link_and_price")
                if type(attributed) is int and attributed > 0:
                    delay = min(delay, INTERVAL)
            checked_at = self.clock()
            if self.target and authenticated_empty and self.pending[role]:
                # Existing MSJ cards can still be verified within their original
                # age deadlines. Only the next Home read needs this backoff.
                self.empty_home_at[role] = checked_at
                self.next_home[role] = checked_at + delay
            else:
                self.empty_home_at[role] = None
                self.pending[role].clear()
                self.retry_at[role] = checked_at + delay
            self.status(
                role,
                "source_unavailable",
                "home",
                200,
                detail_code=result.get("reason"),
            )
            return
        candidates = result["items"]
        self.counts[role]["candidates"] = len(candidates)
        comparison.capture_live_home(role, candidates, received_at)
        try:
            first_seen = activity.save_feed(role, candidates, observed, seen_at=received_at)
        except sqlite3.Error as exc:
            first_seen = {}
            logger.warning("Home page snapshot deferred: %s", type(exc).__name__)
        seen = activity.alerted_ids([item["id"] for item in candidates])
        self.recheck_until = {
            item_id: until for item_id, until in self.recheck_until.items() if until > now
        }
        # IDs order the checks when Vinted supplies no reliable upload timestamp.
        fresh_ids = []
        rechecks = []
        previous_pending = {str(item["id"]): item for item in self.pending[role]} if self.target else {}
        for item in sorted(candidates, key=lambda card: int(card["id"]), reverse=True):
            identifier = str(item["id"])
            previous = previous_pending.pop(identifier, None)
            recheck = identifier in self.recheck_until
            if identifier in seen or (identifier in self.examined and not recheck):
                self.counts[role]["duplicates"] += 1
                continue
            if item.get("home_available") is False:
                self.recheck_until.pop(identifier, None)
                self.remember(identifier, self.clock())
                continue
            if womens_clothing(item) and over_limit(item.get("size_title"), item.get("title")):
                self.recheck_until.pop(identifier, None)
                self.counts[role]["size_miss"] += 1
                self.remember(identifier, self.clock())
                continue
            stamp = item.get("home_created_at")
            if stamp is None and previous and previous.get("home_created_at") is not None:
                # A later snapshot can omit the creation evidence that this
                # same card still needs to corroborate its rounded listing age.
                stamp = previous["home_created_at"]
                item = dict(item, home_created_at=stamp)
            candidates_for_detail = rechecks if recheck else fresh_ids
            if stamp is not None and not 0 < stamp <= observed:
                # A timestamp ahead of the Home observation cannot corroborate
                # the listing later, even if the clock has since passed it.
                item.pop("home_created_at", None)
                stamp = None
            # Prior visibility proves a minimum age only. A first appearance
            # can never establish that a listing is recent enough to alert.
            first_observed = first_seen.get(identifier, received_at)
            if previous:
                first_observed = min(first_observed, previous.get("_home_first_seen_at", received_at))
            already_old = received_at - first_observed >= MAX_AGE
            if already_old or (stamp is not None and self.clock() >= stamp + MAX_AGE):
                self.recheck_until.pop(identifier, None)
                self.counts[role]["rejected_age"] += 1
                self.counts[role]["age_expired"] += 1
                self.counts[role]["previously_seen_expired"] += int(already_old)
                self.remember(identifier, self.clock())
                continue
            if (stamp is None or item.get("home_available") is not True
                    or not womens_clothing(item) or not has_listing_title(item)):
                item = dict(item, _home_first_seen_at=first_observed)
                if self.target:
                    deadline = first_observed + MAX_AGE
                    if stamp is not None:
                        deadline = min(deadline, stamp + MAX_AGE)
                    if previous:
                        deadline = min(deadline, previous["_home_verify_until"])
                    item = dict(item, _home_verify_until=deadline)
                candidates_for_detail.append(item)
                continue
            age = {
                "verified": True, "checked_at": observed, "max_age_seconds": math.ceil(observed - stamp),
                "first_seen_at": first_observed,
            }
            self.counts[role]["fresh"] += 1
            self.counts[role]["feed_verified"] += 1
            self.notify_or_defer(item, age, role, self.searches, "home")
            self.recheck_until.pop(identifier, None)
            self.remember(identifier, self.clock())
        repeated = self.counts[role]["duplicates"] + self.counts[role]["previously_seen_expired"]
        repeat_heavy = len(candidates) >= 10 and repeated >= len(candidates) // 2
        limit = MAX_DETAILS
        if not self.target:
            retained = sum(at > now + CYCLE_SECONDS - INTERVAL for at in self.page_reads[role])
            limit = min(MAX_DETAILS, PAGE_BUDGET - retained)
        if not self.target and repeat_heavy and not self.rate_limit_level[role] and len(fresh_ids) <= limit:
            # Some reads still in the rolling minute will expire before the
            # next refresh. Count those that will remain and the details we
            # have actually scheduled. Keep every available new-card slot.
            retained_at_refresh = sum(at > now + REPEAT_INTERVAL - INTERVAL for at in self.page_reads[role])
            planned = min(limit, len(fresh_ids) + len(rechecks))
            if retained_at_refresh + planned < PAGE_BUDGET:
                self.next_home[role] = now + REPEAT_INTERVAL
        # Spend the limited detail slots on known women's clothing first. Cards
        # with incomplete category information remain eligible for verification.
        if self.target:
            # The request budget limits which cards we can check, but refreshing
            # Home must not discard unchecked cards that can still qualify.
            waiting = fresh_ids + rechecks + list(previous_pending.values())

            def priority(item):
                recheck = str(item["id"]) in self.recheck_until
                first = item["_home_first_seen_at"]
                if self.fast_home and self.target == 1:
                    rank = detail_priority(item)
                    return (recheck, rank >= 2, received_at - first >= PRIORITY_SECONDS,
                            rank, -first, -int(item["id"]))
                return (recheck, not womens_clothing(item), first)

            retained = sorted(
                (item for item in waiting if item["_home_verify_until"] > received_at),
                key=priority,
            )
            self.pending[role] = deque(retained[:MAX_ITEMS])
        else:
            fresh_ids.sort(key=womens_clothing, reverse=True)
            rechecks.sort(key=womens_clothing, reverse=True)
            self.pending[role] = deque((fresh_ids + rechecks)[:limit])
        self.deadline[role] = self.clock() + CYCLE_SECONDS
        if self.rate_limit_level[role] and not self.target:
            # On recovery, process this Home page before spacing out detail GETs.
            self.next_detail_at[role] = max(
                self.next_detail_at[role],
                self.clock() + min(CYCLE_SECONDS / 2, self.detail_spacing(role)),
            )
        self.home_succeeded(role, now, 200)

    def listing(self, role, searches, now):
        candidate = self.pending[role][0]
        identifier = str(candidate["id"])
        recheck_until = self.recheck_until.get(identifier, 0)
        if (identifier in self.examined and now >= recheck_until
                or identifier in activity.alerted_ids([identifier])):
            self.pending[role].popleft()
            self.counts[role]["duplicates"] += 1
            return
        try:
            if self.target and len(self.detail_reads[role]) >= MAX_DETAILS:
                self.next_home[role] = now + self.scheduled_seconds
            self.page_reads[role].append(now)
            self.detail_reads[role].append(now)
            self.next_detail_at[role] = now + self.detail_spacing(role)
            html, observed = self.fetch(role, candidate["url"])
        except buyer.BuyerError as exc:
            if exc.retry_after:
                raise  # Provider waits always apply to the whole seller source.
            if exc.stage == "listing_page" and temporary_read_error(exc):
                # Only the verified listing GET failed. Keep the scheduled Home
                # page and its verified-card alerts running on the same account.
                if not self.target:
                    self.pending[role].clear()
                previous_delay = self.detail_retry_at[role] - self.last_detail_failure[role]
                delay = min(300, max(self.read_retry_minimum(role, exc), previous_delay * 2))
                self.last_detail_failure[role] = self.clock()
                self.detail_retry_at[role] = self.last_detail_failure[role] + delay
                self.status(role, "listing_deferred", "listing", exc.status)
                return
            # The transport distinguishes a local listing redirect from login,
            # refresh and security refusals. Never follow it or retry this item.
            # One inaccessible listing must not pause both discovery sources.
            redirected = exc.reason == "listing_redirect" and exc.status in (301, 302, 303, 307, 308)
            removed = exc.status in (404, 410) and exc.reason in {"http_error", "unreadable", "not_found", "item_unavailable"}
            if not (redirected or removed):
                raise
            self.pending[role].popleft()
            self.recheck_until.pop(identifier, None)
            self.remember(candidate["id"], self.clock())
            self.counts[role]["checked"] += 1
            self.counts[role]["listing_unavailable" if removed else "skipped_redirect"] += 1
            self.status(role, "checked", "listing", exc.status)
            return
        self.pending[role].popleft()
        self.remember(candidate["id"], self.clock())
        self.counts[role]["checked"] += 1
        parsed = parse_listing(html, candidate["id"], observed, home_card=candidate)
        age = dict(parsed.get("age") or {}, first_seen_at=candidate.get("_home_first_seen_at"))
        upper = age.get("max_age_seconds")
        unverified = (
            age.get("verified") is not True
            or type(upper) not in (int, float)
            or not math.isfinite(upper)
            or upper < 0
        )
        measured_at = self.clock()
        item = parsed.get("item")
        # Measure the potential supply at each cutoff using evidence on the
        # listing we already fetched. Counting a garment never queues it.
        if (not unverified and 0 < observed <= measured_at and isinstance(item, dict)
                and str(item.get("id")) == identifier and womens_clothing(item)):
            oldest_possible_age = upper + (measured_at - observed)
            counts = self.counts[role]
            counts["womens_listing_age_checked"] += 1
            counts["womens_listing_under_3m"] += int(oldest_possible_age < 180)
            counts["womens_listing_under_5m"] += int(oldest_possible_age < 300)
            counts["womens_listing_under_10m"] += int(oldest_possible_age < 600)
        expired = not unverified and (
            upper > MAX_AGE or measured_at >= observed + MAX_AGE - upper
        )
        self.recheck_until.pop(identifier, None)
        missing_title = parsed.get("reason") == "title_unverified" or (
            isinstance(item, dict) and str(item.get("id")) == identifier and not has_listing_title(item)
        )
        missing_evidence = unverified or missing_title or parsed.get("reason") in {"availability_unverified", "listing_unverified"}
        if not recheck_until and not expired and missing_evidence and parsed.get("reason") != "unavailable":
            until = min(now + MAX_AGE, candidate.get("_home_verify_until", now + MAX_AGE))
            if not unverified:
                until = min(until, observed + MAX_AGE - upper)
            if until > measured_at:
                self.recheck_until[identifier] = until
                if self.target:
                    # This recommendation can rotate off while its listing page
                    # is incomplete. Give it one recheck within the existing budget.
                    self.pending[role].append(dict(candidate, _home_verify_until=until))
        if unverified or expired:
            lower = age.get("min_age_seconds")
            could_still_be_fresh = type(lower) in (int, float) and measured_at < observed + MAX_AGE - lower
            self.counts[role]["rejected_age"] += 1
            self.counts[role]["age_unverified" if unverified or could_still_be_fresh else "age_expired"] += 1
            self.status(role, "checked", "listing", 200)
            return
        self.counts[role]["fresh"] += 1
        if not isinstance(item, dict) or missing_title:
            key = "listing_unavailable" if parsed.get("reason") == "unavailable" else "details_unverified"
            self.counts[role][key] += 1
            self.counts[role]["rejected_match"] += 1
            self.status(role, "checked", "listing", 200)
            return
        if str(item.get("id")) != str(candidate.get("id")):
            self.counts[role]["details_unverified"] += 1
            self.status(role, "checked", "listing", 200)
            return
        if not item.get("size_title"):
            item["size_title"] = candidate.get("size_title", "")
        if not item.get("photos") and candidate.get("photo"):
            item["photo"] = candidate["photo"]
        if self.notify_or_defer(item, age, role, searches, "listing"):
            self.status(role, "checked", "listing", 200)

    def defer_storage(self, role, stage):
        # This may follow a real GET. Retain its slot, candidates and deadlines
        # and cap only the local retry, never Vinted's Retry-After.
        self.retry_at[role] = max(self.retry_at[role], self.clock() + STORAGE_RETRY_SECONDS)
        self.status(role, "storage_busy", stage)

    def notify_or_defer(self, item, age, role, searches, stage):
        if self.clock() >= self.retry_at[role]:
            try:
                self.notify_item(item, age, role, searches)
                return True
            except sqlite3.OperationalError as exc:
                if not storage_busy(exc):
                    raise
                self.defer_storage(role, stage)
        pending = self.pending_notifications[role]
        pending.setdefault(str(item["id"]), (item, age))
        if len(pending) > MAX_ITEMS:
            pending.popitem(last=False)
        return False

    def publish_pending(self, role):
        pending = self.pending_notifications[role]
        while pending:
            identifier, (item, age) = next(iter(pending.items()))
            if self.clock() < age["checked_at"] + MAX_AGE - age["max_age_seconds"]:
                # This card was already verified. Retry the SQLite work only.
                self.notify_item(item, age, role, self.searches, enrich=False)
            del pending[identifier]

    def notify_item(self, item, age, role, searches, *, enrich=True):
        if not controls.source_selected(role):
            return
        if not womens_clothing(item):
            self.counts[role]["scope_miss"] += 1
            return
        if over_limit(item.get("size_title"), item.get("title")):
            self.counts[role]["size_miss"] += 1
            return
        # A guide adds the owner's reference photos and buying limit. It is
        # optional and can never delay a Home alert for another photo request.
        search = match = None
        eligible = set()
        try:
            if searches and item.get("description_complete") and global_filters_allow(item):
                proposed = match_candidate(item, searches, eligible=eligible)
                if proposed:
                    from home_search_scope import get_search

                    search = get_search(proposed["query_id"])
                    match = match_candidate(item, [search]) if search else None
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            eligible.clear()
            logger.warning("Home buying-guide lookup deferred: %s", type(exc).__name__)
        if not match:
            search = None
        else:
            self.counts[role]["matched"] += 1
        if enabled() and _publish(item, search, match, age, role, now=self.clock()):
            self.counts[role]["alerts"] += 1
            first_seen = age.get("first_seen_at")
            if first_seen is not None:
                logger.info(
                    "Home alert queued: role=%s item=%s first_seen_to_queue_seconds=%.3f",
                    role, item["id"], max(0, self.clock() - first_seen),
                )
            _record_decision(item, age["checked_at"], "qualified" if match else "recommendation", role,
                             search["id"] if search else None)
            if enrich and not match and eligible and self.clock() + 6 < age["checked_at"] + MAX_AGE - age["max_age_seconds"]:
                try:
                    self.enrich_photo(item, searches, eligible, age, role)
                except sqlite3.OperationalError as exc:
                    if not storage_busy(exc):
                        raise
                    logger.warning("Home optional photo enrichment deferred by SQLite lock")

    def enrich_photo(self, item, searches, eligible, age, role):
        from vinted_style_photos import photo_matches
        photo = (item.get("photo") or {}).get("url") or next(iter(item.get("photos") or ()), "")
        styles, checked = photo_matches(photo, eligible)
        self.counts[role]["photo_checked"] += int(checked)
        if not styles or not enabled():
            return
        candidate = match_candidate(item, searches, photo_styles=styles)
        from home_search_scope import get_search

        search = get_search(candidate["query_id"]) if candidate else None
        match = match_candidate(item, [search], photo_styles=styles) if search else None
        if match and _publish(item, search, match, age, role, now=self.clock()):
            self.counts[role]["photo_matches"] += 1
            self.counts[role]["matched"] += 1
            _record_decision(item, age["checked_at"], "qualified", role, search["id"])



def run(source_role="seller", stop_when_paused=False):
    # This entry point runs in its own process. The existing parent replaces
    # an exited child. A kernel timer also covers hangs inside native I/O.
    alarm = getattr(signal, "alarm", None)
    if alarm is not None:
        previous = signal.signal(signal.SIGALRM, signal.SIG_DFL)
        alarm(WORKER_STALL_SECONDS)
    monitor = None
    try:
        monitor = Monitor(source_role=source_role)
        logger.info(
            "Vinted Home monitor ready: role=%s category=womens_clothing maximum_age_seconds=180 enabled=%s stall_timeout_seconds=%s target_seconds=%s",
            source_role, enabled(), WORKER_STALL_SECONDS if alarm is not None else 0, monitor.target,
        )
        while True:
            try:
                monitor.tick()
            except (KeyboardInterrupt, SystemExit):
                return
            except Exception as exc:  # noqa: BLE001 -- isolated background worker
                logger.warning("Vinted Home monitor retry: error_type=%s", type(exc).__name__)
            else:
                if stop_when_paused and not monitor.started:
                    logger.info("Home worker stopped because alerts are paused: role=%s", source_role)
                    return
                # Scheduled waits, disabled monitoring and empty pages all count
                # as responsive ticks. Alert volume never controls the timer.
                if alarm is not None:
                    alarm(WORKER_STALL_SECONDS)
            time.sleep(monitor.wait_seconds())
    finally:
        if monitor is not None:
            monitor.home_handoff.close()
            monitor.reader.close()
        if alarm is not None:
            alarm(0)
            signal.signal(signal.SIGALRM, previous)
