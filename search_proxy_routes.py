"""Bounded immutable anonymous routes; unavailable slots are never reassigned."""

import json
import math
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import urlsplit

from requests.exceptions import ConnectionError, HTTPError, Timeout

import db

ENVIRONMENT_KEY = "MSJ_SEARCH_PROXY_ROUTES"
SEARCHES_PER_ROUTE = 20
# Ten clients split the same hundred searches, so each repeats twice as often.
ROUTE_SEARCHES = {2: SEARCHES_PER_ROUTE, 5: SEARCHES_PER_ROUTE, 10: 10}
REQUESTS_PER_ROUTE = 2.0
MINIMUM_INTERVAL = 5.0
ASSIGNMENT_KEY = "vinted_fixed_search_assignments_v1"
HOLD_KEY = "vinted_fixed_search_route_holds_v1"


def revisit_floor(route_counts):
    """Shortest repeat for the busiest route at an unchanged per-proxy rate.

    Twenty active searches still need ten seconds. Ten or fewer can repeat
    every five, because the same two requests a second cover them sooner.
    """
    return max(MINIMUM_INTERVAL, max(route_counts, default=0) / REQUESTS_PER_ROUTE)


class RouteConfigurationError(ValueError):
    """Only bounded generic messages; never include private configuration."""


class SearchProxyUnavailable(RuntimeError):
    """The assigned route must wait; no rotation or direct fallback is allowed."""


@dataclass(frozen=True)
class Route:
    name: str
    proxy: str = field(repr=False)
    searches: tuple[int, ...]


def parse_routes(raw):
    if not raw:
        return ()
    try:
        values = json.loads(raw)
    except (ValueError, TypeError):
        raise RouteConfigurationError("Fixed search routes must be valid JSON") from None
    if not isinstance(values, list) or len(values) not in ROUTE_SEARCHES:
        raise RouteConfigurationError("Configure exactly two, five or ten fixed search routes")
    routes, names, endpoints, assigned = [], set(), set(), set()
    automatic = all(isinstance(v, dict) and v.get("searches") == "assign-once" for v in values)
    for value in values:
        if not isinstance(value, dict) or set(value) != {"name", "proxy", "searches"}:
            raise RouteConfigurationError("Each route needs name, proxy and searches")
        name, proxy, searches = value["name"], value["proxy"], value["searches"]
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", name)
                or name in names):
            raise RouteConfigurationError("Fixed route names must be unique short identifiers")
        try:
            endpoint = urlsplit(proxy) if isinstance(proxy, str) else None
            valid = (endpoint is not None and endpoint.scheme in ("http", "https")
                     and endpoint.hostname and endpoint.port
                     and not endpoint.path and not endpoint.query and not endpoint.fragment
                     and not any(ch.isspace() for ch in proxy))
            identity = (endpoint.hostname.lower(), endpoint.port) if valid else None
        except ValueError:
            valid = False
        if not valid or identity in endpoints:
            raise RouteConfigurationError("Use distinct fixed HTTP proxy endpoints with ports")
        if automatic:
            searches = []
        elif (not isinstance(searches, list) or len(searches) != ROUTE_SEARCHES[len(values)]
                or any(type(q) is not int or q == 0 for q in searches)
                or len(set(searches)) != len(searches) or assigned.intersection(searches)):
            raise RouteConfigurationError("Assign the exact number of distinct expanded search IDs per route")
        routes.append(Route(name, proxy, tuple(searches)))
        names.add(name)
        endpoints.add(identity)
        assigned.update(searches)
    return tuple(routes)


def configured_routes():
    return parse_routes(os.environ.get(ENVIRONMENT_KEY))


def resolve_routes(routes, queries, *, persist=False):
    """Opt-in first assignment is durable; later query edits cannot rebalance it."""
    if not routes or all(route.searches for route in routes):
        return routes
    with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn, conn:
        if persist:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM parameters WHERE key=?", (ASSIGNMENT_KEY,)).fetchone()
        if row:
            try:
                saved = json.loads(row[0])
                if (not isinstance(saved, dict) or set(saved) != {r.name for r in routes}
                        or any(not isinstance(v, list) for v in saved.values())):
                    raise ValueError
            except (ValueError, TypeError):
                raise RouteConfigurationError("Saved fixed route assignment is invalid; explicit review is required") from None
        else:
            size = ROUTE_SEARCHES[len(routes)]
            if (len(queries) != len(routes) * size
                    or any(type(q) is not int or q == 0 for q in queries)):
                raise RouteConfigurationError(
                    "Initial fixed route assignment requires the exact number of active expanded searches per route")
            identifiers = sorted(queries)
            saved = {route.name: identifiers[i * size:(i + 1) * size]
                     for i, route in enumerate(routes)}
            if persist:
                conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)",
                             (ASSIGNMENT_KEY, json.dumps(saved, separators=(",", ":"))))
        # Reuse the strict disjoint/size/type checks; no secret goes into storage.
        return parse_routes(json.dumps([{"name": route.name, "proxy": route.proxy,
                                        "searches": saved[route.name]} for route in routes]))


class SearchProxyRoutes:
    """One persistent HTTP worker per route, round-robin slots without credits."""

    def __init__(self, routes, *, catalogue_factory=None, executor_factory=ThreadPoolExecutor):
        if catalogue_factory is None:
            from individual_catalogue import GuestCatalogue
            catalogue_factory = GuestCatalogue
        self.routes = routes
        self.assignments = {q: index for index, route in enumerate(routes) for q in route.searches}
        self.catalogues = [catalogue_factory(fixed_proxy=route.proxy) for route in routes]
        self.executor_factory = executor_factory
        self.executors = {}
        self.until = [0.0] * len(routes)
        self.last_start = [float("-inf")] * len(routes)
        self.query_starts = {}
        self.minimum_interval = SEARCHES_PER_ROUTE / REQUESTS_PER_ROUTE
        self.intervals = [[] for _ in routes]
        self.turn = 0
        self.lock = threading.Lock()
        self.closed = False
        self.holds_loaded = False
        self.hold_version = 0
        self.persisted_version = 0

    @classmethod
    def from_environment(cls):
        routes = configured_routes()
        return cls(routes) if routes else None

    def validate_active(self, queries):
        if not self.assignments and queries:
            self.routes = resolve_routes(self.routes, queries, persist=True)
            self.assignments = {q: index for index, route in enumerate(self.routes) for q in route.searches}
        if set(queries) - self.assignments.keys():
            raise RouteConfigurationError("Active searches need an explicit fixed route assignment")
        self.minimum_interval = revisit_floor(
            [sum(q in queries for q in route.searches) for route in self.routes])
        if queries and not self.holds_loaded:
            with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn:
                row = conn.execute("SELECT value FROM parameters WHERE key=?", (HOLD_KEY,)).fetchone()
            if row:
                try:
                    saved = json.loads(row[0])
                    if (not isinstance(saved, dict) or set(saved) != {r.name for r in self.routes}
                            or any(type(v) not in (float, int) or not math.isfinite(v)
                                   or not 0 <= v <= 4102444800 for v in saved.values())):
                        raise ValueError
                except (ValueError, TypeError):
                    raise RouteConfigurationError("Saved fixed route holds require explicit review") from None
                with self.lock:
                    for i, route in enumerate(self.routes):
                        self.until[i] = max(self.until[i], time.monotonic() + max(0, saved[route.name] - time.time()))
            self.holds_loaded = True

    def hold_snapshot(self):
        with self.lock:
            if self.hold_version == self.persisted_version:
                return None
            saved = {route.name: time.time() + max(0, self.until[i] - time.monotonic())
                     for i, route in enumerate(self.routes)}
            return self.hold_version, saved

    def mark_persisted(self, snapshot):
        if snapshot:
            with self.lock:
                self.persisted_version = max(self.persisted_version, snapshot[0])

    def rate_ceiling(self, configured, queries, target):
        largest = max((sum(q in queries for q in route.searches) for route in self.routes), default=0)
        maximum = len(self.routes) * REQUESTS_PER_ROUTE
        return min(maximum, configured or maximum,
                   len(self.routes) * largest / max(revisit_floor([largest]), target) if largest else maximum)

    def cycle(self, rate, queries, target):
        largest = max((sum(q in queries for q in route.searches) for route in self.routes), default=0)
        return max(revisit_floor([largest]), target, largest * len(self.routes) / rate if rate else 0)

    def select(self, eligible, pending, now):
        """Consume this route's slot even if it is slow, held, or has no due work."""
        index = self.turn
        self.turn = (index + 1) % len(self.routes)
        with self.lock:
            if (self.closed or self.until[index] > now
                    or now < self.last_start[index] + 1 / REQUESTS_PER_ROUTE):
                return []
        if any(self.assignments.get(q) == index for q in pending):
            return []
        return next(([row] for row in eligible if self.assignments.get(row[2]) == index
                     and now >= self.query_starts.get(row[2], float("-inf")) + self.minimum_interval), [])

    def submit(self, query_id, fetch, query, count, now):
        index = self.assignments[query_id]
        if self.closed:
            raise RuntimeError("Fixed search workers are closed")
        if index not in self.executors:
            self.executors[index] = self.executor_factory(max_workers=1, thread_name_prefix=f"search-fixed-{index + 1}")
        self.last_start[index] = now
        self.query_starts[query_id] = now
        return self.executors[index].submit(self._run, index,
                                            partial(fetch, catalogue=self.catalogues[index]), query, count)

    def _run(self, index, fetch, query, count):
        with self.lock:
            if self.until[index] > time.monotonic():
                raise SearchProxyUnavailable("Assigned fixed route is cooling down")
        try:
            return fetch(query, count)
        except (ConnectionError, Timeout):
            self._hold(index)
            raise SearchProxyUnavailable("Assigned fixed route connection failed") from None
        except HTTPError as exc:
            if getattr(exc.response, "status_code", None) != 407:
                raise
            from polling import retry_after_seconds
            self._hold(index, max(60, retry_after_seconds(exc.response.headers.get("Retry-After"))))
            raise SearchProxyUnavailable("Assigned fixed route authentication failed") from None

    def _hold(self, index, seconds=60):
        with self.lock:
            self.until[index] = max(self.until[index], time.monotonic() + seconds)
            self.hold_version += 1

    def close(self):
        self.closed = True
        for executor in self.executors.values():
            executor.shutdown(wait=True, cancel_futures=True)
        for catalogue in self.catalogues:
            close = getattr(catalogue, "close", None)
            if close:
                close()
