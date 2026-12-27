"""Bounded polling with independent HTTP sessions and no overlapping query runs."""

import math
import os
import sqlite3
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, nullcontext
from email.utils import parsedate_to_datetime
from functools import cached_property, partial
from queue import Full

from requests.exceptions import ConnectionError, Timeout

import db
import alert_controls
import resource_controls
import search_settings
import vinted_keywords
from logger import get_logger
from vinted_buyer_priority import purchase_waiting

logger = get_logger(__name__)
DEFAULT_WORKERS = 80
RECOVERY_WORKERS = 12
FRONTIER_HEARTBEAT_SECONDS = 30
HEALTH_WRITE_SECONDS = 20
HEALTH_FLUSH_SECONDS = 1
HEALTH_BUSY_TIMEOUT_MS = 50
SERVER_RECOVERY_SUCCESSES = 20
RATE_RECOVERY_SECONDS = 600
AUTH_RECOVERY_SECONDS = 300
PACED_LARGE_QUEUE_LIMIT = 2
AUTH_RESTART_WINDOW = 1800
AUTH_DEADLINE_KEY = "vinted_catalogue_auth_cooldown_until"
RATE_STATE_KEY = "vinted_catalogue_rate_recovery"
RECOVERY_SAMPLE_SECONDS = 300
RECHECK_LIMIT_SECONDS = 1080  # Leave two minutes before the 20-minute quiet baseline.
PAIR_DELAY_LIMIT = 600  # Protect the ordinary rotation when a search falls behind.
INDIVIDUAL_WORKERS = 2


class CoolingDown(Exception):
    pass


class RequestBudget:
    """One shared cooldown in the scraper process, across all HTTP sessions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0
        self.restricted_until = 0.0
        self.server_delay = 0.0
        self.last_server_error = float("-inf")
        self.server_successes = 0
        self.rate_percent = 100
        self.rate_limit_until = 0.0
        self.raise_rate_at = 0.0
        self.last_valid_start = float("-inf")
        self.auth_rate = 0
        self.auth_healthy_since = None
        self.startup_reads = 0
        self.startup_since = None
        self.auth_deadline = 0.0
        self.refusal_delay = 0

    def remaining(self):
        with self.lock:
            return max(0.0, self.until - time.monotonic())

    def check(self):
        if self.remaining() > 0:
            raise CoolingDown("Vinted cooldown is active")

    def pause_auth_refusal(self, seconds=60):
        """Share a refusal across every session and restart without burst credits."""
        self.pause(seconds, auth_refused=True)

    def start_gradually(self):
        """Do not open a burst of guest sessions for a large, uncapped backlog."""
        with self.lock:
            if not self.auth_rate:
                self.auth_rate = 1
                self.auth_healthy_since = None

    def pause(self, seconds, *, rate_limited=False, auth_refused=False):
        with self.lock:
            now = time.monotonic()
            if auth_refused:
                # Count one refusal per window, not one per in-flight worker.
                # A longer upstream Retry-After always wins.
                if os.environ.get("MSJ_INDIVIDUAL_SEARCHES") == "1":
                    # Only a single session probe can run when the hold ends.
                    # Keep the auth floor without stacking 2/4/5 minute waits.
                    self.refusal_delay = 60
                elif now >= self.until or not self.refusal_delay:
                    self.refusal_delay = min(300, max(60, 2 * self.refusal_delay))
                seconds = max(seconds, self.refusal_delay)
            deadline = now + seconds
            self.until = max(self.until, deadline)
            self.restricted_until = max(self.restricted_until, self.until)
            self.auth_healthy_since = None
            if auth_refused:
                self.auth_rate = 1
            # Keep even a zero/expired explicit deadline authoritative across
            # a restart; it must not become a fresh legacy 60-second fallback.
            self.auth_deadline = time.time() + max(0, self.until - now)
            if rate_limited:
                # Concurrent 429s can extend one wait, but halve capacity once.
                if now >= self.rate_limit_until:
                    self.rate_percent = max(10, self.rate_percent // 2)
                self.rate_limit_until = max(self.rate_limit_until, deadline)
                self.raise_rate_at = self.rate_limit_until + RATE_RECOVERY_SECONDS

    def dispatch_rate(self, configured, now, *, five_seconds=False):
        """Pace the actual starts across all searches, including overdue ones."""
        with self.lock:
            if (
                self.rate_percent < 100
                and now >= max(self.until, self.raise_rate_at)
                and self.last_valid_start >= max(self.rate_limit_until, now - 60)
            ):
                self.rate_percent = min(100, self.rate_percent + 10)
                self.raise_rate_at = now + RATE_RECOVERY_SECONDS
            if not self.auth_rate and self.rate_percent == 100:
                return configured
            ceiling = configured or resource_controls.DEFAULT_REQUESTS_PER_SECOND
            if self.auth_rate:
                # Time alone cannot prove recovery. In fast mode retain a
                # bounded pace instead of releasing every overdue worker at once.
                if (
                    self.auth_healthy_since is not None
                    and self.last_valid_start - self.auth_healthy_since >= AUTH_RECOVERY_SECONDS
                    and self.last_valid_start >= max(self.until, now - 60)
                ):
                    self.auth_rate = min(ceiling, self.auth_rate + 1)
                    self.auth_healthy_since = self.last_valid_start
                ceiling = min(ceiling, self.auth_rate)
            if five_seconds and self.auth_rate and configured == PACED_LARGE_QUEUE_LIMIT:
                # One successful probe after the shared deadline restores
                # the normal single-session pace. No overdue burst credits.
                if (now < self.until or self.last_valid_start < self.until
                        or self.auth_healthy_since is None or now - self.last_valid_start > 5):
                    return 1
                return ceiling
            return ceiling * self.rate_percent / 100

    def recovery_remaining(self):
        """Only explicit/rate/auth pauses require prolonged capacity recovery."""
        with self.lock:
            return max(0.0, self.restricted_until - time.monotonic())

    def finish_startup(self, now):
        """Lift only the local one-read startup cap after proven steady service."""
        with self.lock:
            if (self.auth_rate != 1 or self.rate_percent != 100 or self.rate_limit_until
                    or self.startup_reads < 25 or self.startup_since is None
                    or self.auth_healthy_since is None
                    or self.startup_since < max(self.until, self.auth_healthy_since)
                    or self.last_valid_start - self.startup_since < 30
                    or now - self.last_valid_start > 3):
                return False
            self.auth_rate = PACED_LARGE_QUEUE_LIMIT
            self.auth_healthy_since = self.last_valid_start
            return True

    def pause_server_error(self):
        """Back off briefly for an isolated 5xx with no Retry-After directive.

        Concurrent failures share one pause. Failures after that pause grow it
        exponentially to a minute. Twenty validated post-error fetches, or
        five quiet minutes, restore the short wait for a future error only.
        Never shorten a rate-limit, authentication or explicit Retry-After wait.
        """
        now = time.monotonic()
        with self.lock:
            previous_error = self.last_server_error
            self.last_server_error = now
            self.auth_healthy_since = None
            self.server_successes = 0
            if self.until > now:
                return self.until - now
            if now - previous_error > 300:
                self.server_delay = 0.0
            self.server_delay = min(60.0, max(2.0, self.server_delay * 2))
            self.until = now + self.server_delay
            return self.server_delay

    def server_success(self, started):
        """Recover future 5xx delay without shortening any current deadline."""
        with self.lock:
            if started >= self.until:
                self.refusal_delay = 0
            if self.auth_rate and started >= self.until and (
                self.auth_healthy_since is None or started > self.last_valid_start + 60
            ):
                self.auth_healthy_since = started
            if self.auth_rate == 1 and started >= self.until and started > self.last_valid_start:
                if (self.startup_since is None or self.startup_since < self.auth_healthy_since
                        or started - self.last_valid_start > 3):
                    self.startup_since = started
                    self.startup_reads = 0
                self.startup_reads += 1
            self.last_valid_start = max(self.last_valid_start, started)
            # Earlier in-flight requests are not evidence that the failing
            # service recovered. Each newer 5xx invalidates partial evidence.
            if not started > self.last_server_error:
                return
            self.server_successes = min(
                SERVER_RECOVERY_SUCCESSES, self.server_successes + 1
            )
            if self.server_successes == SERVER_RECOVERY_SUCCESSES:
                self.server_delay = 0.0

    def failed_fetch(self, started):
        """A failed catalogue read breaks a run of healthy responses."""
        with self.lock:
            if self.auth_healthy_since is not None and started >= self.auth_healthy_since:
                self.auth_healthy_since = None

    def restore_auth_backoff(self):
        """Resume an existing wait, including refusals recorded before this upgrade."""
        with closing(search_settings.connection()) as conn:
            deadline = conn.execute(
                """SELECT MAX(deadline) FROM (
                    SELECT MAX(last_attempt + MAX(0,COALESCE(duration,0))) + 60 AS deadline
                    FROM search_health WHERE error IN ('HTTP 401','HTTP 403')
                    UNION ALL SELECT MAX(last_attempt) + 60 FROM vinted_keyword_variants
                    WHERE error IN ('HTTP 401','HTTP 403')
                    UNION ALL SELECT MAX(last_attempt + MAX(0,COALESCE(duration,0))) + 60
                    FROM search_health WHERE error='HTTP 429'
                    AND COALESCE((SELECT CAST(value AS REAL) FROM parameters WHERE key=?),0) < last_attempt
                    UNION ALL SELECT MAX(last_attempt) + 60 FROM vinted_keyword_variants
                    WHERE error='HTTP 429'
                    AND COALESCE((SELECT CAST(value AS REAL) FROM parameters WHERE key=?),0) < last_attempt
                    UNION ALL SELECT CAST(value AS REAL) FROM parameters WHERE key=?
                )""", (AUTH_DEADLINE_KEY, AUTH_DEADLINE_KEY, AUTH_DEADLINE_KEY),
            ).fetchone()[0]
            rate_state = conn.execute(
                "SELECT value FROM parameters WHERE key=?", (RATE_STATE_KEY,)
            ).fetchone()
        # Persist the reduced capacity too: restarting must not turn a prior
        # refusal into permission to retry at the original rate.
        restored_rate = False
        if rate_state:
            try:
                percent, resume, auth_rate = str(rate_state[0]).split(":")
                percent, resume = int(percent), float(resume)
                auth_rate = float(auth_rate)
                if (10 <= percent <= 100 and math.isfinite(resume)
                        and math.isfinite(auth_rate) and 0 <= auth_rate <= 60):
                    self.rate_percent = percent
                    self.raise_rate_at = time.monotonic() + max(0, resume - time.time())
                    self.rate_limit_until = time.monotonic() + max(0, (deadline or 0) - time.time())
                    self.auth_rate = auth_rate
                    restored_rate = True
            except (TypeError, ValueError):
                pass
        now = time.time()
        if deadline is not None and math.isfinite(deadline) and deadline >= now - AUTH_RESTART_WINDOW:
            # Restore the existing deadline exactly. A restart is not another
            # refusal and must not restart the full waiting period.
            # Legacy records did not distinguish authentication from 429.
            # New snapshots preserve both independently, avoiding a second
            # unintended rate reduction after an ordinary catalogue restart.
            if not restored_rate:
                self.start_gradually()
            if deadline > now:
                self.pause(deadline - now)
            if os.environ.get("MSJ_INDIVIDUAL_SEARCHES") == "1":
                logger.info("Individual searches: restored hold %.2fs", self.remaining())
            else:
                logger.info("Resuming gradual catalogue recovery: cooldown %.1fs", self.remaining())


budget = RequestBudget()


class HealthWriteDeferred(Exception):
    """An owner purchase takes priority over optional status persistence."""


def _health_purchase_priority():
    if purchase_waiting():
        raise HealthWriteDeferred


def _save_deadline(conn, deadline):
    conn.execute(
        "INSERT INTO parameters(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
        "WHERE CAST(parameters.value AS REAL) < CAST(excluded.value AS REAL)",
        (AUTH_DEADLINE_KEY, str(deadline)),
    )


def _save_rate_state(conn):
    with budget.lock:
        percent = budget.rate_percent
        resume = (round(time.time() + budget.raise_rate_at - time.monotonic(), 3)
                  if percent < 100 else 0)
        # A cautious large-queue startup is not an upstream auth refusal.
        # Do not make that temporary startup rate survive a restart or a
        # later switch to an explicitly configured polling mode.
        auth_rate = budget.auth_rate if budget.auth_deadline else 0
    conn.execute(
        "INSERT INTO parameters(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
        "WHERE parameters.value <> excluded.value",
        (RATE_STATE_KEY, f"{percent}:{resume}:{auth_rate}"),
    )


def _write_health(health_updates, *, route_snapshot=None):
    """Commit an advisory batch with a short wait, preserving other callers."""
    _health_purchase_priority()
    with closing(search_settings.connection()) as conn:
        previous_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            # Reserve the write before reading statuses. A partial batch must
            # roll back before normal connection settings are restored.
            conn.execute(f"PRAGMA busy_timeout={HEALTH_BUSY_TIMEOUT_MS}")
            with conn:
                _health_purchase_priority()
                conn.execute("BEGIN IMMEDIATE")
                # Persist the real Retry-After alongside health, without
                # opening another writer or touching storage from HTTP threads.
                deadline = budget.auth_deadline
                if deadline > 0:
                    _save_deadline(conn, deadline)
                _save_rate_state(conn)
                if route_snapshot:
                    import json
                    from search_proxy_routes import HOLD_KEY
                    conn.execute("INSERT OR REPLACE INTO parameters(key,value) VALUES(?,?)",
                                 (HOLD_KEY, json.dumps(route_snapshot[1], separators=(",", ":"))))
                for (
                    scheduler_id,
                    parent_id,
                    variant_id,
                    wall_start,
                    duration,
                    interval,
                    error,
                ) in health_updates:
                    _health_purchase_priority()
                    search_settings.record_health(
                        parent_id, wall_start, duration, interval, error, conn=conn
                    )
                    if variant_id:
                        vinted_keywords.health(
                            variant_id, wall_start, interval, error, conn=conn
                        )
                _health_purchase_priority()
        finally:
            # connection() can be borrowed by an enclosing local batch. The
            # short advisory timeout must not leak into critical item writes.
            conn.execute(f"PRAGMA busy_timeout={previous_timeout}")


def retry_after_seconds(value, default=60):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, AttributeError):
            return float(default)
    if not math.isfinite(seconds) or seconds < 0:
        return float(default)
    # Individual polling uses a valid Retry-After as the actual delay.
    # Missing/invalid headers retain the fallback. Auth refusals have their
    # own policy in RequestBudget.pause_auth_refusal.
    if os.environ.get("MSJ_INDIVIDUAL_SEARCHES") == "1":
        return seconds
    return max(float(default), seconds)


_local = threading.local()


class FetchedPage(list):
    """Separate HTTP-worker time from waiting for the scheduler to collect it."""

    def __init__(self, items, started, completed, frontier=None, observed_at=None):
        super().__init__(items)
        self.fetch_elapsed = completed - started
        self.completed_monotonic = completed
        self.catalogue_page = items if hasattr(items, "catalogue_ids") else None
        self.frontier = frontier
        self.observed_at = observed_at

    def restore_if_changed(self, current):
        # An edit, resume or changed keyword baseline while HTTP was in flight
        # must use the full response. Never let an old frontier hide its page.
        if self.catalogue_page is not None and current != self.frontier:
            self[:] = self.catalogue_page.complete()
            if self.observed_at is not None:
                for item in self:
                    item.observed_at = self.observed_at
            self.catalogue_page = None

    @property
    def catalogue_ids(self):
        return (
            self.catalogue_page.catalogue_ids
            if self.catalogue_page is not None
            else tuple(str(item.id) for item in self)
        )


def fetch_query(query, count, *, deadline=None, frontier=None, catalogue=None):
    # Each worker keeps a separate requester for each market. Cookies, locale and
    # headers are never mutated by another thread or copied between markets.
    from urllib.parse import urlparse

    from pyVintedVN.items.items import Items
    from pyVintedVN.requester import Requester

    started = time.monotonic()
    budget.check()
    host = urlparse(query[1]).netloc
    if not hasattr(_local, "clients"):
        _local.clients = {}
    # A new client is provisional until it has returned a readable page.
    # Failed initialisation must not leave an unusable session in the cache.
    key = (catalogue, host) if catalogue is not None else host
    client = _local.clients.get(key)
    provisional = client is None
    if provisional:
        client = Items(client=catalogue.requester() if catalogue is not None
                       else Requester(shared_config=True))
    client.requester.request_deadline = deadline
    after_id = (
        frontier["max_item_id"]
        if frontier and frontier["url"] == query[1] and frontier["primed"]
        else None
    )
    try:
        items = client.search(query[1], nbr_items=count, after_id=after_id)
    except Exception:
        # No replay here. The shared budget and the scheduler are the only
        # authority for commencing any subsequent query.
        if provisional or "access_token_web" not in client.requester.session.cookies:
            _local.clients.pop(key, None)
            client.requester.session.close()
        raise
    if provisional:
        _local.clients[key] = client
        if catalogue is None:
            logger.info("Saved-search session ready: first catalogue page validated")
    # Count only catalogue responses that passed status, JSON and list-shape
    # validation, never a raw HTTP 200 or an expired in-flight success.
    budget.server_success(started)
    observed = time.time()
    for item in items:
        item.observed_at = observed
    return FetchedPage(items, started, time.monotonic(), frontier=frontier, observed_at=observed)


def _resume_order(queries, *, by_success=False):
    """Continue the rotation across worker restarts, including keyword searches."""
    with closing(search_settings.connection()) as conn:
        order = {
            key: ((success if by_success else attempt) or 0, attempt or 0)
            for key, attempt, success in conn.execute(
                """SELECT query_id, last_attempt, last_success FROM search_health
                   UNION ALL SELECT -id, last_attempt, last_success FROM vinted_keyword_variants"""
            )
        }
    return dict(sorted(queries.items(), key=lambda pair: order.get(pair[0], (0, 0))))


class Poller:
    def __init__(self, queue, workers=DEFAULT_WORKERS, fetch=fetch_query):
        if os.environ.get("MSJ_SEARCH_COHORT_BLOCKED") == "1":
            from search_proxy_routes import RouteConfigurationError
            raise RouteConfigurationError("Saved searches are waiting for their committed fixed route configuration")
        self.queue = queue
        self.workers = workers
        self.fetch = fetch
        self.base_fetch = fetch
        self.pending = {}
        self.next_due = {}
        self.previous_start = {}
        self.failures = {}
        self.last_report = time.monotonic()
        self.successes = 0
        self.errors = 0
        self.config_checked = 0
        self.restored_backoff = False
        self.search_alerts_paused = False
        self.queries = {}
        self.target = 15
        self.count = 96
        self.intervals = []
        self.durations = []
        self.worker_durations = []
        self.processing_lags = []
        self.trimmed_items = 0
        self.skipped_item_objects = 0
        self.backoff_target = 0.0
        self.was_restricted = False
        self.recover_at = 0.0
        self.shadow = None
        self.feed = None
        self.feed_pending = None
        self.deadline_pending = False
        self.individual = os.environ.get("MSJ_INDIVIDUAL_SEARCHES") == "1"
        self.direct = False
        self.catalogue = None
        self.routes = None
        self.individual_starts = 0
        self.individual_turn = {}
        self.last_exact_report = self.last_report
        self.last_resume = None
        self.next_check = 0.0
        if self.individual:
            from search_proxy_routes import SearchProxyRoutes
            self.routes = SearchProxyRoutes.from_environment()
            self.workers = min(self.workers, len(self.routes.routes) if self.routes else INDIVIDUAL_WORKERS)
        elif os.environ.get("MSJ_SAVED_SEARCH_FEED") == "1":
            from saved_search_feed import SavedSearchFeed

            self.feed = SavedSearchFeed()
        self.request_rate = resource_controls.DEFAULT_REQUESTS_PER_SECOND
        # A restart must not repeat an assigned search less than ten seconds
        # after the old worker's last request. No per-request DB writes needed.
        self.next_dispatch = time.monotonic() + 10.0 if self.routes else 0.0
        self.recent_reads = {}
        self.rotation_slots = 0
        self.processing_states = {}
        self.processed_pages = {}
        self.reused_pages = 0
        self.coalesced = 0
        self.health_written = {}
        self.pending_health = {}
        self.last_health_write = time.monotonic()
        self.health_retry_at = 0.0
        self.health_busy_notice_after = 0.0
        if not self.individual and os.environ.get("MSJ_DISCOVERY_SHADOW") == "1":
            from discovery_shadow import DiscoveryShadow

            # Put the two searches implicated in the reported misses first.
            self.shadow = DiscoveryShadow(self.fetch, budget, query_ids=(10, 7))
            logger.info(
                "Starting bounded discovery comparison for up to 30 minutes; alerts unchanged"
            )

    @cached_property
    def executor(self):
        # The first active configuration determines the pool size before
        # any worker can acquire a thread-local catalogue session.
        return ThreadPoolExecutor(max_workers=self.workers)

    def _select_recheck(self, eligible, now):
        """Spend at most one in three existing slots on a second read.

        If a full rotation takes over 20 minutes, each successful result can
        become a quiet baseline forever. Revisit a successful baseline while
        it is useful, without increasing the request budget, skipping cooldown,
        or relaxing the extractor's freshness rules. Keep the other slots FIFO.
        """
        if self.rotation_slots < 3 or not self.backoff_target or not budget.auth_rate:
            return
        # A quarter of the active set in five minutes is enough to keep
        # rotating normally. Count distinct checks, including keyword variants.
        since = now - RECOVERY_SAMPLE_SECONDS
        if 4 * sum(at > since for at, _, _ in self.recent_reads.values()) >= len(self.queries):
            return
        for index, (_, _, key) in enumerate(eligible):
            read = self.recent_reads.get(key)
            if read is None:
                continue
            at, url, needs_second = read
            if (
                needs_second and not self.failures.get(key)
                and now - RECHECK_LIMIT_SECONDS <= at <= since
                and self.queries[key][1] == url
            ):
                eligible.insert(0, eligible.pop(index))
                self.rotation_slots = 0
                return

    def _collect_feed(self, now):
        if not self.feed_pending:
            return
        future, started, url = self.feed_pending
        if not future.done():
            return
        self.feed_pending = None
        if future.cancelled():
            return
        try:
            page = future.result()
        except Exception as exc:  # noqa: BLE001
            budget.failed_fetch(started)
            self.deadline_pending = budget.auth_deadline > time.time()
            status = getattr(getattr(exc, "response", None), "status_code", None)
            self.feed.failed(now, status, transport=isinstance(exc, (Timeout, ConnectionError)))
            logger.warning("Fast saved-search page failed (%s)", status or type(exc).__name__)
            return
        if url and self.feed.url == url:
            try:
                self.feed.screen(page, self.queries, self.processing_states, now,
                                 wall_start=getattr(future, "wall_start", None))
            except Exception as exc:  # noqa: BLE001
                self.feed.failed(now, None)
                logger.warning("Fast saved-search screening paused (%s)", type(exc).__name__)

    def tick(self):
        now = time.monotonic()
        if now >= self.config_checked:
            # The one-second settings refresh is on the dispatch path. Keep
            # this batch read-only, and release the handle before any HTTP,
            # queue waits, validation or status writes.
            with db.connection_scope() if self.routes else nullcontext():
                self.search_alerts_paused = alert_controls.state("search").paused
                if self.search_alerts_paused:
                    self.queries = {}
                    self.processing_states = {}
                else:
                    self.queries = vinted_keywords.expand(search_settings.active_queries())
                    self.processing_states = (search_settings.processing_states(self.queries)
                                              if self.routes else search_settings.processing_states())
                self.target = max(1.0, float(db.get_parameter("query_refresh_delay") or 15))
                self.count = int(db.get_parameter("items_per_query") or 96)
                self.request_rate = resource_controls.request_rate()
            if self.search_alerts_paused:
                for future, *_ in self.pending.values():
                    future.cancel()
            self.processed_pages = {
                key: value
                for key, value in self.processed_pages.items()
                if key in self.queries
            }
            self.direct = bool(self.individual and self.queries)
            if self.routes:
                self.routes.validate_active(self.queries)
                self.target = max(self.routes.minimum_interval, self.target)
            if self.queries and not self.restored_backoff:
                budget.restore_auth_backoff()
                if not self.direct and not self.request_rate and len(self.queries) > DEFAULT_WORKERS:
                    budget.start_gradually()
                if self.direct or budget.auth_rate:
                    self.queries = _resume_order(self.queries, by_success=self.direct)
                    if self.direct:
                        logger.info("Individual saved searches: rules=%s target=%.1fs workers=%s",
                                    len(self.queries), self.target, self.workers)
                        if self.routes:
                            logger.info("Fixed saved-search routes: routes=%s assignments=%s workers_per_route=1 minimum_interval=%gs",
                                        len(self.routes.routes),
                                        "/".join(str(len(route.searches)) for route in self.routes.routes),
                                        self.routes.minimum_interval)
                    elif self.base_fetch is fetch_query and not self.individual:
                        # A slow read at a higher dispatch rate must not open
                        # a second guest session and stall the entire queue.
                        # Bound both the pool and pending work, so checks can
                        # start sooner without ever queuing behind a slow one.
                        self.workers = 1
                        logger.info("Paced saved searches using one worker with a session per market")
                self.restored_backoff = True
            if self.base_fetch is fetch_query:
                if self.individual and self.catalogue is None and self.routes is None:
                    from individual_catalogue import GuestCatalogue
                    self.catalogue = GuestCatalogue()
                self.fetch = partial(fetch_query, deadline=3.0 if not self.request_rate and not self.routes else None)
                if self.catalogue is not None:
                    self.fetch = partial(self.fetch, catalogue=self.catalogue)
            if self.feed:
                enabled = (
                    self.workers == 1 and budget.auth_rate and not self.request_rate
                    and len(self.queries) > DEFAULT_WORKERS and self.base_fetch is fetch_query
                )
                self.feed.configure(self.queries if enabled else {})
                self.feed.five_seconds = (self.feed.sprint and self.feed.blended
                                          and enabled and self.target == 5)
                if enabled and not budget.remaining():
                    self.feed.screen_home(self.queries, self.processing_states, now, time.time())
                if self.feed_pending and self.feed_pending[2] != self.feed.url:
                    future, started, _ = self.feed_pending
                    future.cancel()
                    self.feed_pending = (future, started, None)
            self.config_checked = now + 1
        queries, target, count = self.queries, self.target, self.count
        if self.shadow and budget.auth_rate:
            # Optional comparisons must not consume extra recovery slots.
            self.shadow.close()
            self.shadow = None
        if self.shadow:
            try:
                self.shadow.tick(queries)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Discovery comparison disabled after %s", type(exc).__name__
                )
                self.shadow.close()
                self.shadow = None
        # Keep the large fast-mode rotation below the observed burst of 429s.
        # Apply the ceiling before calculating any provider-imposed reductions.
        ceiling = self.request_rate
        if budget.auth_rate and not ceiling and len(queries) > DEFAULT_WORKERS:
            ceiling = PACED_LARGE_QUEUE_LIMIT
            if (self.feed and self.feed.sprint and self.feed.url and ceiling == 2
                    and budget.auth_rate == 1 and self.backoff_target <= 2 * target
                    and budget.finish_startup(now)):
                self.backoff_target = 0.0
                logger.info("Saved-search startup complete after 30s of healthy catalogue reads")
        five_seconds = bool(self.feed and self.feed.five_seconds)
        if self.direct:
            ceiling = (self.routes.rate_ceiling(self.request_rate, queries, target) if self.routes
                       else resource_controls.individual_rate_ceiling(self.request_rate, len(queries), target))
        dispatch_rate = budget.dispatch_rate(ceiling, now, five_seconds=five_seconds)
        target_at_rate = len(queries) / dispatch_rate if dispatch_rate else 0
        restricted = budget.recovery_remaining() > 0
        if self.direct:
            # The shared dispatch clock applies both the safe ceiling and
            # provider reductions. Per-key timers retain the owner's minimum.
            self.backoff_target = 0
        elif restricted and not self.was_restricted:
            # Do not resume a refused request rate immediately after Retry-After.
            self.backoff_target = min(60.0, max(target, self.backoff_target) * 2)
            self.recover_at = now + budget.remaining() + 300
            logger.warning(
                "Slowing checks after Vinted cooldown; effective target %.1fs",
                max(target, self.backoff_target, target_at_rate),
            )
        elif not restricted and self.backoff_target and now >= self.recover_at:
            self.backoff_target /= 2
            if self.backoff_target <= target:
                self.backoff_target = 0.0
            self.recover_at = now + 300
        self.was_restricted = restricted
        # During paced recovery, the shared dispatch clock already accounts
        # for queue length. Freezing that estimate into each job's due date
        # would keep searches idle even after a validated rate increase.
        if not five_seconds:
            target = max(target, self.backoff_target)
        effective_target = max(target, target_at_rate)
        if self.routes:
            effective_target = self.routes.cycle(dispatch_rate, queries, target)
        if not budget.auth_rate:
            target = effective_target
        self._collect_feed(now)
        route_snapshot = self.routes.hold_snapshot() if self.routes else None
        urgent_health = self.deadline_pending or bool(route_snapshot)
        for query_id, (future, started, wall_start, actual_interval) in list(
            self.pending.items()
        ):
            if not future.done():
                continue
            del self.pending[query_id]
            if query_id not in queries:
                continue
            scheduled = queries[query_id]
            parent_id = scheduled[0]
            search_url = getattr(future, "search_url", scheduled[1])
            variant_id = scheduled[4] if len(scheduled) > 4 else None
            error = ""
            shared_backoff = False
            first_transport_failure = False
            was_failing = self.failures.get(query_id, 0) > 0
            try:
                items = future.result()
                if isinstance(items, FetchedPage):
                    items.restore_if_changed(self.processing_states.get(query_id))
                    if items.catalogue_page is not None:
                        self.skipped_item_objects += items.catalogue_page.omitted
                    self.worker_durations.append(items.fetch_elapsed)
                    self.processing_lags.append(
                        max(0, time.monotonic() - items.completed_monotonic)
                    )
                observed = time.time()
                for item in items:
                    if not hasattr(item, "observed_at"):
                        item.observed_at = observed
                if self.shadow:
                    try:
                        self.shadow.observe(
                            "canonical",
                            query_id,
                            getattr(future, "search_url", queries[query_id][1]),
                            items,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Discovery comparison disabled after %s", type(exc).__name__
                        )
                        self.shadow.close()
                        self.shadow = None
                if self.process_page(query_id, search_url, items, now):
                    if variant_id and self.feed and self.feed.sprint:
                        self.feed.mark_rises(query_id, search_url, items, wall_start)
                    batch = (
                        [
                            item
                            for item in self.queue_items(query_id, search_url, items)
                            if item.is_new_item()
                        ],
                        parent_id,
                        search_url,
                        variant_id,
                        wall_start,
                    )
                    while True:
                        try:
                            self.queue.put(batch, timeout=0.5)
                            break
                        except Full:
                            if alert_controls.state("search").paused:
                                break
                self.failures[query_id] = 0
                self.successes += 1
                prior = self.recent_reads.get(query_id)
                needs_second = not prior or prior[1] != search_url or now - prior[0] > 1200
                self.recent_reads[query_id] = (now, search_url, needs_second)
                if self.feed and self.feed.url and not getattr(future, "feed_observed", False):
                    future.feed_observed = True
                    try:
                        self.feed.observe(query_id, search_url, items, future.feed_hints, now)
                        self.feed.peers(
                            query_id, search_url, items, queries, self.processing_states, now
                        )
                    except Exception as exc:  # noqa: BLE001
                        self.feed.failed(now, None)
                        logger.warning("Fast saved-search learning paused (%s)", type(exc).__name__)
            except Exception as exc:  # noqa: BLE001
                # Do not include response bodies, headers or credentials in logs.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                first_transport_failure = (
                    isinstance(exc, (Timeout, ConnectionError)) and not was_failing
                )
                shared_backoff = (
                    isinstance(exc, CoolingDown)
                    or status == 429
                    or (isinstance(status, int) and status >= 500)
                ) and (budget.remaining() > 0 or budget.last_server_error >= started)
                if self.direct and (status in (401, 403, 429) or isinstance(exc, CoolingDown)
                                    or budget.remaining() > 0):
                    shared_backoff = True
                budget.failed_fetch(started)
                error = f"HTTP {status}" if status else type(exc).__name__
                self.failures[query_id] = self.failures.get(query_id, 0) + 1
                self.errors += 1
                logger.warning("Search #%s failed: %s", query_id, error)
            duration = now - started
            if actual_interval is not None:
                self.intervals.append(actual_interval)
                if self.routes:
                    self.routes.intervals[self.routes.assignments[query_id]].append(actual_interval)
            self.durations.append(duration)
            # Successful status writes can share a staggered 20-40s maintenance
            # clock without delaying any network check or new-item processing.
            # Keep below the health command's 60s freshness threshold. Failures
            # and recovery are immediate; logs still measure every request.
            if (
                error
                or was_failing
                or now - self.health_written.get(query_id, float("-inf"))
                >= self.heartbeat_interval(query_id, base=HEALTH_WRITE_SECONDS)
            ):
                urgent_health = urgent_health or bool(
                    error or was_failing or (not self.direct and query_id not in self.health_written)
                )
                # A newer result must follow older buffered statuses when
                # several keyword variants update the same parent search.
                self.pending_health.pop(query_id, None)
                self.pending_health[query_id] = (
                    search_url,
                    (
                        query_id,
                        parent_id,
                        variant_id,
                        wall_start,
                        duration,
                        actual_interval,
                        error,
                    ),
                )
            delay = (
                target
                if not error or shared_backoff or first_transport_failure
                else max(target, min(300, 5 * 2 ** min(self.failures[query_id], 6)))
            )
            # No catch-up bursts after a slow response or a cooldown.
            if self.direct:
                # Each timer belongs to one keyword, even for identical URLs.
                # A slow response must complete before another can be sent.
                self.next_due[query_id] = started + target
                # A provider hold can reject the tail of each scheduled
                # rotation. Retain those keys' place ahead of successful
                # repeats. Isolated local errors still take their normal turn.
                if not shared_backoff:
                    self.individual_turn[query_id] = started
            else:
                self.next_due[query_id] = max(
                    started + delay, now + (delay if error else 0.1)
                )

        # Routine writes share one short transaction per second. Errors and
        # recovery bypass that wait. No connection or write lock is
        # held during network requests or listing processing.
        if (self.pending_health or self.deadline_pending or route_snapshot) and now >= self.health_retry_at and (
            urgent_health or now - self.last_health_write >= HEALTH_FLUSH_SECONDS
        ):
            # Retain only each current query's latest observation while storage
            # is busy. Removed/edited searches cannot grow the retry buffer.
            for scheduler_id, (url, _) in list(self.pending_health.items()):
                if scheduler_id not in queries or queries[scheduler_id][1] != url:
                    self.pending_health.pop(scheduler_id, None)
            health_updates = [update for _, update in self.pending_health.values()]
            try:
                if health_updates or self.deadline_pending or route_snapshot:
                    # A competing writer cannot stall the fast scheduler for
                    # the normal 15-second critical-transaction timeout.
                    if route_snapshot:
                        _write_health(health_updates, route_snapshot=route_snapshot)
                    else:
                        _write_health(health_updates)
            except HealthWriteDeferred:
                # The owner marker covers waiting and active Autobuy work.
                # Keep the latest statuses without competing for its writes.
                self.health_retry_at = now + HEALTH_FLUSH_SECONDS
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                busy = (
                    type(code) is int
                    and code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                ) or str(exc) in ("database is locked", "database table is locked")
                if not busy:
                    raise
                # Retry locally without losing pending statuses, changing
                # marketplace deadlines, or restarting the poller. An urgent
                # network failure still cannot create a tight storage retry.
                self.health_retry_at = now + HEALTH_FLUSH_SECONDS
                if now >= self.health_busy_notice_after:
                    logger.warning("Search health storage busy; polling continues")
                    self.health_busy_notice_after = now + 60
            else:
                if self.routes:
                    self.routes.mark_persisted(route_snapshot)
                for scheduler_id, *_ in health_updates:
                    self.health_written[scheduler_id] = now
                self.pending_health.clear()
                self.deadline_pending = False
                self.last_health_write = now
                self.health_retry_at = 0.0

        for query_id in list(self.next_due):
            if query_id not in queries:
                self.next_due.pop(query_id, None)
                self.previous_start.pop(query_id, None)
                self.individual_turn.pop(query_id, None)
                self.failures.pop(query_id, None)
                self.health_written.pop(query_id, None)
                self.recent_reads.pop(query_id, None)
        for index, query_id in enumerate(queries):
            self.next_due.setdefault(
                query_id, now if self.routes else now + index * target / max(1, len(queries))
            )

        if budget.auth_rate or self.direct:
            # Queue or storage waits can outlast a dispatch slot. Pace from
            # this actual start and recheck for refusals received mid-tick.
            now = time.monotonic()
            dispatch_rate = budget.dispatch_rate(ceiling, now, five_seconds=five_seconds)
        # Bring only the next confirmation forward by at most 250ms. Repay
        # the time on the following start. No overlap, catch-up or extra
        # capacity during provider recovery or an owner-configured rate.
        opportunity = bool(self.feed and self.feed.url and self.feed.opportunity)
        early = bool(
            opportunity and not self.request_rate and dispatch_rate == 2
            and budget.rate_percent == 100 and not self.backoff_target
            and budget.last_valid_start >= budget.until
            and self.next_dispatch - 0.25 <= now < self.next_dispatch
            and not self.pending and not self.feed_pending and self.feed.hints
            and self.feed.last_page is not None and 0 <= now - self.feed.last_page <= 0.25
            and not self.feed.due(now)
        )
        if not budget.remaining() and (
            not dispatch_rate or now >= self.next_dispatch or early
        ):
            # Eligible retries retain their original deadline priority. An
            # isolated slow response must not go behind a whole extra cycle.
            turns = self.individual_turn if self.direct else self.previous_start
            eligible = sorted(
                (turns.get(q, float("-inf")), self.next_due[q], q)
                for q in queries
                if q not in self.pending and self.next_due[q] <= now
            )
            if self.routes:
                # Each fixed client owns its round-robin slots, including empty,
                # slow or refused slots. Never lend capacity to another IP.
                eligible = (self.routes.select(eligible, self.pending, now)
                            if self.direct and dispatch_rate > 0 else [])
                if dispatch_rate > 0:
                    self.next_dispatch = now + 1 / dispatch_rate
            # Fast mode can use the extra capacity only while healthy. Keep the
            # original concurrency throughout backoff recovery; the shared
            # request ceiling and Retry-After still apply to every worker.
            if self.direct:
                # One probe at startup and at the end of every provider hold.
                # Old in-flight successes cannot release the next round.
                worker_limit = 1 if budget.last_valid_start < budget.until else self.workers
                if not eligible:
                    self.next_check = min((self.next_due[q] for q in queries
                                           if q not in self.pending), default=now + .005)
                elif len(self.pending) >= worker_limit:
                    self.next_check = now + .003
                else:
                    self.next_check = 0
            elif budget.auth_rate:
                # Keep one guest session in flight at initial recovery speed,
                # even when the first result takes more than one dispatch slot.
                worker_limit = min(self.workers, RECOVERY_WORKERS,
                                   max(1, math.ceil(budget.auth_rate)))
            elif dispatch_rate or self.backoff_target:
                worker_limit = min(self.workers, RECOVERY_WORKERS)
            else:
                worker_limit = self.workers
            slots = max(0, worker_limit - len(self.pending) - int(self.feed_pending is not None))
            if (
                slots and self.feed and self.feed.url and dispatch_rate
                and budget.last_valid_start >= budget.until
            ):
                recovering = bool(budget.rate_percent < 100 or self.backoff_target)
                # Only after the server's wait has expired and a healthy
                # sequence of exact reads. Share the reduced capacity instead
                # of suspending discovery for the entire rate restoration.
                recovered_reads = (opportunity and budget.auth_healthy_since is not None
                                   and budget.last_valid_start - budget.auth_healthy_since >= 5
                                   and now - budget.last_valid_start <= 5)
                defer_pair = self.feed.paired and (
                    recovering or dispatch_rate != 2
                    or any(due <= now - PAIR_DELAY_LIMIT for _, due, _ in eligible)
                )
                if (dispatch_rate >= 1 and (not recovering or recovered_reads or five_seconds)
                        and self.feed.due(now) and not defer_pair):
                    # Share the same worker, authenticated session and dispatch
                    # clock. Never send this page to the ordinary item queue.
                    query, size = self.feed.start(now, dispatch_rate, recovering=recovering)
                    if recovering:
                        self.feed.stats["recovery_pages"] += 1
                    wall_start = time.time()
                    future = self.executor.submit(self.fetch, query, size)
                    future.wall_start = wall_start
                    self.feed_pending = (future, now, query[1])
                    self.next_dispatch = now + 1 / dispatch_rate
                    slots = 0
                elif eligible:
                    selected = self.feed.prioritise(
                        eligible, queries, self.processing_states, self.failures, now,
                        urgent_only=early, rapid=opportunity and not recovering and dispatch_rate == 2,
                    )
                    if early and not selected:
                        slots = 0
                    elif early:
                        self.feed.stats["early"] += 1
            if slots and eligible and budget.auth_rate and not self.individual:
                self._select_recheck(eligible, now)
            for _, _, query_id in eligible[:slots]:
                fetch = self.fetch
                url = queries[query_id][1]
                group = [query_id]
                if self.base_fetch is fetch_query and not self.shadow:
                    # Only simultaneous, already-due checks for the exact same
                    # market and URL may share a single outbound catalogue page.
                    if (not self.individual and self.workers == 1 and budget.auth_rate
                            and url.startswith("https://")):
                        group.extend(q for _, _, q in eligible[1:] if queries[q][1] == url)
                    # Each recipient has an independent committed frontier, so
                    # the worker cannot omit items using just the first one.
                    state = self.processing_states.get(query_id) if len(group) == 1 else None
                    fetch = partial(fetch, frontier=dict(state) if state else None)
                if self.direct and budget.remaining():
                    break
                wall_start = time.time()
                future = (self.routes.submit(query_id, fetch, queries[query_id], count, now)
                          if self.routes else self.executor.submit(fetch, queries[query_id], count))
                future.search_url = url
                if self.feed:
                    future.feed_hints = self.feed.dispatched(group, now)
                self.coalesced += len(group) - 1
                for q in group:
                    previous = self.previous_start.get(q)
                    actual_interval = None if previous is None else now - previous
                    self.previous_start[q] = now
                    self.pending[q] = (future, now, wall_start, actual_interval)
                self.rotation_slots = min(3, self.rotation_slots + 1)
                # One global slot, with no burst credits after idle time or errors.
                if self.direct:
                    self.individual_starts += 1
                    if budget.until > 0 and self.last_resume != budget.until:
                        self.last_resume = budget.until
                        logger.info("Individual checks restarting %.3fs after hold", now - budget.until)
                    # Always pace from the actual start. Late ticks, slow
                    # responses and cooldowns never earn catch-up credits.
                    self.next_dispatch = now + 1 / dispatch_rate
                    break
                if dispatch_rate:
                    self.next_dispatch = (self.next_dispatch if early else now) + 1 / dispatch_rate
                    break
        if self.direct and now - self.last_exact_report >= 5:
            # Count distinct validated reads, including the time lost to
            # holds. A partial rotation never reports a full coverage time.
            stamps = [read[0] for k, read in self.recent_reads.items() if k in queries]
            coverage = (f"{now - min(stamps):.2f}s"
                        if stamps and len(stamps) == len(queries) else "incomplete")
            logger.info(
                "Individual search results: active=%s starts=%s last_5s_started=%s "
                "last_5s_successful=%s last_5s_parents=%s inflight=%s hold=%.2fs "
                "distinct_successes=%s oldest_success_age=%s",
                len(queries), self.individual_starts,
                sum(now - start <= 5 for start in self.previous_start.values()),
                sum(now - stamp <= 5 for stamp in stamps),
                len({queries[k][0] for k, read in self.recent_reads.items()
                     if k in queries and now - read[0] <= 5}),
                len(self.pending), budget.remaining(), len(stamps), coverage,
            )
            self.last_exact_report = now
            self.individual_starts = 0
        if now - self.last_report >= 30:
            if self.routes:
                for index, route in enumerate(self.routes.routes):
                    active = [q for q in route.searches if q in queries]
                    stamps = [self.recent_reads[q][0] for q in active if q in self.recent_reads]
                    route_intervals = sorted(self.routes.intervals[index])
                    logger.info("Fixed search route: slot=%s name=%s active=%s successful=%s rechecked=%s inflight=%s local_hold=%.1fs oldest_success_age=%s interval_median=%.3fs interval_p95=%.3fs interval_max=%.3fs",
                                index + 1, route.name, len(active), len(stamps),
                                sum(q in self.recent_reads and not self.recent_reads[q][2] for q in active),
                                sum(q in self.pending for q in active),
                                max(0, self.routes.until[index] - now),
                                f"{now - min(stamps):.3f}s" if stamps and len(stamps) == len(active) else "incomplete",
                                route_intervals[len(route_intervals) // 2] if route_intervals else 0,
                                route_intervals[min(len(route_intervals) - 1, int(len(route_intervals) * .95))] if route_intervals else 0,
                                max(route_intervals, default=0))
                    self.routes.intervals[index].clear()
            if self.feed and self.feed.url:
                self.feed.report(len(queries), now)
                if five_seconds:
                    logger.info("Five-second exact coverage: rules=%s/%s",
                                sum(q in queries and now - at <= 5
                                    for q, (at, _, _) in self.recent_reads.items()), len(queries))
            if budget.auth_rate:
                logger.info(
                    "Saved-search coverage since worker start: %s/%s successful within 20m, "
                    "%s checked again inside the freshness window, %s identical requests saved",
                    sum(now - row[0] < 1200 for row in self.recent_reads.values()),
                    len(queries),
                    sum(now - row[0] < 1200 and not row[2] for row in self.recent_reads.values()),
                    self.coalesced,
                )
            intervals = sorted(self.intervals)
            durations = sorted(self.durations)
            worker_durations = sorted(self.worker_durations)
            processing_lags = sorted(self.processing_lags)

            def percentile(values, fraction):
                return (
                    values[min(len(values) - 1, int(len(values) * fraction))]
                    if values
                    else 0
                )

            logger.info(
                "Poller: %s searches; target %.1fs; %s successes/%s errors in last %.1fs; cooldown %.1fs; interval median %.3fs p95 %.3fs; fetch p95 %.3fs; %s unchanged pages reused; workers %s; interval max %.3fs; over 5s %s/%s; worker p95 %.3fs; process lag p95 %.3fs; %s committed old items omitted from IPC; %s committed item objects not rebuilt; dispatch ceiling %s",
                len(queries),
                effective_target,
                self.successes,
                self.errors,
                now - self.last_report,
                budget.remaining(),
                percentile(intervals, 0.5),
                percentile(intervals, 0.95),
                percentile(durations, 0.95),
                self.reused_pages,
                self.workers,
                max(intervals, default=0),
                sum(interval > 5 for interval in intervals),
                len(intervals),
                percentile(worker_durations, 0.95),
                percentile(processing_lags, 0.95),
                self.trimmed_items,
                self.skipped_item_objects,
                f"{dispatch_rate:.2f}/s" if dispatch_rate else "uncapped",
            )
            self.successes = self.errors = 0
            self.reused_pages = 0
            self.intervals.clear()
            self.durations.clear()
            self.worker_durations.clear()
            self.processing_lags.clear()
            self.trimmed_items = 0
            self.skipped_item_objects = 0
            self.last_report = now

    def queue_items(self, query_id, url, items):
        """Omit only IDs the consumer's own committed frontier already rejects.

        Keep the full page for first baselines, changed URLs and invalid IDs.
        A stale in-memory frontier only sends more data: it cannot hide an
        uncommitted new listing. Empty heartbeats still refresh freshness state.
        """
        state = self.processing_states.get(query_id)
        if (
            not state
            or state["url"] != url
            or not state["primed"]
            or any(not str(item.id).isdigit() for item in items)
        ):
            return items
        retained = [item for item in items if int(item.id) > state["max_item_id"]]
        self.trimmed_items += len(items) - len(retained)
        return retained

    def process_page(self, query_id, url, items, now):
        """Avoid re-sending known pages through IPC and SQLite on every poll.

        Network checks stay at the owner's selected speed. New IDs, changed
        searches and uncommitted batches always pass through. Staggered
        30–60 second heartbeats retain freshness without synchronized writes.
        """
        state = self.processing_states.get(query_id)
        ids = (
            items.catalogue_ids
            if isinstance(items, FetchedPage)
            else tuple(str(item.id) for item in items)
        )
        if not state or state["url"] != url or any(not i.isdigit() for i in ids):
            return True
        signature = (url, state["revision"], ids)
        previous = self.processed_pages.get(query_id)
        if (
            previous
            # Reordered or backfilled old IDs are still below the consumer's
            # committed frontier. They need no duplicate heartbeat processing.
            and previous[0][:2] == signature[:2]
            and state["primed"]
            and max((int(i) for i in ids), default=0) <= state["max_item_id"]
            and 0 <= now - previous[1] < self.heartbeat_interval(query_id)
        ):
            self.reused_pages += 1
            return False
        self.processed_pages[query_id] = (signature, now)
        return True

    @staticmethod
    def heartbeat_interval(query_id, *, base=FRONTIER_HEARTBEAT_SECONDS):
        # Stable multiplicative phases spread consecutive parent/variant IDs
        # across a whole interval; new IDs bypass this timer on every check.
        phase = ((abs(query_id) * 2654435761) & 0xFFFFFFFF) / 2**32
        return base * (1 + phase)

    def _wait_for_catalogue(self, now, hold):
        """Collect finished pages immediately without advancing the dispatch clock."""
        deadline = max(self.next_dispatch, self.next_check)
        if hold:
            deadline = now + hold
        # Read settings in the idle gap when the one-second refresh is due
        # before the next slot, instead of charging both jobs to that slot.
        if self.config_checked > now:
            deadline = min(deadline, self.config_checked)
        # No lock is held here. A completed future (including one that failed
        # during tick) wakes us immediately. Only tick can start another read.
        timeout = min(.1, max(0.0, deadline - now))
        if timeout:
            wait([entry[0] for entry in self.pending.values()],
                 timeout=timeout, return_when=FIRST_COMPLETED)

    def run(self, *, stop_when_paused=False):
        try:
            while True:
                self.tick()
                if stop_when_paused and self.search_alerts_paused:
                    logger.info("Saved-search worker stopped because alerts are paused")
                    return
                if self.direct:
                    now = time.monotonic()
                    hold = budget.remaining()
                    if self.routes and self.pending:
                        self._wait_for_catalogue(now, hold)
                        continue
                    if hold and not self.pending:
                        sleep = min(.5, hold)
                    else:
                        # Bounded clients do not need a sub-millisecond
                        # busy loop while waiting for their next network slot.
                        sleep = min(.025 if self.pending else .25,
                                    max(.005, max(self.next_dispatch, self.next_check) - now))
                        if hold:
                            sleep = min(.025, hold)
                    time.sleep(sleep)
                else:
                    time.sleep(0.25 if self.search_alerts_paused else 0.025)
        finally:
            if self.shadow:
                self.shadow.close()
            shared_saved = False
            try:
                if self.routes:
                    self.routes.close()
                    route_snapshot = self.routes.hold_snapshot()
                    deferred_logged = False
                    while route_snapshot:
                        try:
                            # HTTP workers are closed. A clean exit can wait
                            # for advisory storage without competing with a
                            # purchase or dropping a long proxy Retry-After.
                            _write_health([], route_snapshot=route_snapshot)
                        except (HealthWriteDeferred, sqlite3.OperationalError) as exc:
                            code = getattr(exc, "sqlite_errorcode", None)
                            busy = (isinstance(exc, HealthWriteDeferred)
                                    or type(code) is int and code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                                    or str(exc) in ("database is locked", "database table is locked"))
                            if not busy:
                                raise
                            if not deferred_logged:
                                logger.warning("Fixed search hold persistence deferred; stopped workers are waiting for storage")
                                deferred_logged = True
                            time.sleep(.25)  # No DB, account or HTTP lock is held.
                        else:
                            self.routes.mark_persisted(route_snapshot)
                            shared_saved = True  # Same transaction saved the shared deadline/rate.
                            break
                elif "executor" in self.__dict__:
                    self.executor.shutdown(wait=True, cancel_futures=True)
            finally:
                # A failed route-metadata save must never skip the existing
                # final shared provider-deadline persistence.
                if budget.auth_deadline > 0 and not shared_saved:
                    with closing(search_settings.connection()) as conn, conn:
                        _save_deadline(conn, budget.auth_deadline)
                        _save_rate_state(conn)
