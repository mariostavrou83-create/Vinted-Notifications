"""Split the five confirmed routes across ten once five more proxies exist.

MSJ_SEARCH_PROXY_EXTRA holds the new proxies, one per line, as copied from the
provider (host:port:user:password) or as full URLs. Lines for the current five
are ignored, so the whole provider list can be pasted. Each current route keeps
its first ten searches and hands the other ten to one new proxy. Search and
keyword IDs never change. Any problem leaves the five-route setup running.
"""

import json
import logging
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import quote, urlsplit

import db
from search_cohort_activation import BLOCKED_ENV, PreflightFailed, _identity, _parameter, _store, preflight
from search_proxy_routes import (ENVIRONMENT_KEY, HOLD_KEY, MINIMUM_INTERVAL, REQUESTS_PER_ROUTE,
                                 RouteConfigurationError, parse_routes)

EXTRA_ENV = "MSJ_SEARCH_PROXY_EXTRA"
COMMIT_KEY = "vinted_search_route_expansion_v1"
COOLDOWN_KEY = "vinted_catalogue_auth_cooldown_until"
CHECK_URL = "https://www.vinted.co.uk/catalog?currency=GBP&order=newest_first"
logger = logging.getLogger(__name__)


class ExpansionDeferred(ValueError):
    """Carries only a fixed reason code; never private configuration."""


def _endpoint(proxy):
    parsed = urlsplit(proxy)
    return parsed.hostname.lower(), parsed.port


def extra_proxies(raw, current):
    """Return the five new proxy URLs, ignoring any already in use."""
    known, found = {_endpoint(r.proxy) for r in current}, []
    try:
        for entry in re.split(r"[\s,]+", raw.strip()):
            if "://" not in entry:
                host, port, user, password = entry.split(":", 3)
                entry = f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{int(port)}"
            endpoint = _endpoint(entry)
            if endpoint not in known:
                known.add(endpoint)
                found.append(entry)
    except (ValueError, AttributeError):
        raise ExpansionDeferred("unreadable_proxy_list") from None
    if len(found) != 5:
        raise ExpansionDeferred("need_exactly_five_new_proxies")
    return found


def split(current, extras):
    """Deterministic, so a restart rebuilds the same assignment."""
    rows = [dict(name=r.name, proxy=r.proxy, searches=list(r.searches[:10])) for r in current]
    rows += [dict(name=f"extra{i}", proxy=proxy, searches=list(r.searches[10:]))
             for i, (r, proxy) in enumerate(zip(current, extras), 1)]
    raw = json.dumps(rows)
    try:
        return raw, parse_routes(raw)
    except RouteConfigurationError:
        raise ExpansionDeferred("unreadable_proxy_list") from None


def _vinted_check(route):
    """One ordinary guest search through a new proxy, isolated from live holds."""
    from fixed_catalogue_requester import FixedGuestRequester
    from polling import RequestBudget
    from search_wording_probe import _items

    client = FixedGuestRequester(route.proxy, private_budget=RequestBudget())
    try:
        return bool(_items(client, CHECK_URL))
    finally:
        client.close()


def check_new(routes):
    try:
        preflight(routes)
    except PreflightFailed:
        raise ExpansionDeferred("proxy_connection_check_failed") from None
    with ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(_vinted_check, route) for route in routes[5:]]
    bad = [r.name for r, job in zip(routes[5:], jobs) if job.exception() or not job.result()]
    if bad:
        logger.warning("New search proxies refused or failed at Vinted: %s", ",".join(bad))
        raise ExpansionDeferred("vinted_check_failed")


def _match_holds(conn, routes):
    """Saved waits are keyed by route name; keep them and add or drop names."""
    raw = _parameter(conn, HOLD_KEY)
    if raw is None:
        return
    saved, names = json.loads(raw), [r.name for r in routes]
    if isinstance(saved, dict) and set(saved) != set(names):
        _store(conn, HOLD_KEY, {name: saved.get(name, 0) for name in names})


def _allow_speed(conn):
    """The owner asked for this pace: lift only settings that would hide it."""
    for key, blocks, value in (
        ("query_refresh_delay", lambda v: v > MINIMUM_INTERVAL, MINIMUM_INTERVAL),
        ("vinted_requests_per_second", lambda v: 0 < v < 10 * REQUESTS_PER_ROUTE, 10 * REQUESTS_PER_ROUTE),
    ):
        current = _parameter(conn, key)
        # An unset value means the application default, which is slower.
        if current is None or blocks(float(current)):
            conn.execute("INSERT OR REPLACE INTO parameters(key,value) VALUES(?,?)", (key, str(int(value))))


def _expand(current, environ, check):
    raw, routes = split(current, extra_proxies(environ[EXTRA_ENV], current))
    identities = [_identity(r) for r in routes]
    with closing(sqlite3.connect(db.DB_PATH, timeout=5)) as conn:
        saved = json.loads(_parameter(conn, COMMIT_KEY) or "null")
        first = not saved
        if first or saved["routes"] != identities:
            if float(_parameter(conn, COOLDOWN_KEY) or 0) > time.time():
                raise ExpansionDeferred("vinted_wait_in_progress")
            check(routes)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _match_holds(conn, routes)
            if first:
                _allow_speed(conn)
            _store(conn, COMMIT_KEY, dict(version=1, routes=identities))
    environ[ENVIRONMENT_KEY] = raw


def startup(*, environ=None, check=check_new):
    """Call only before any child process starts, after the cohort is confirmed."""
    environ = os.environ if environ is None else environ
    if environ.get(BLOCKED_ENV):
        return {"state": "not_requested"}
    try:
        current = parse_routes(environ.get(ENVIRONMENT_KEY))
    except RouteConfigurationError:
        return {"state": "not_requested"}
    if len(current) != 5 or not all(r.searches for r in current):
        return {"state": "not_requested"}
    reason = None
    if (environ.get(EXTRA_ENV) or "").strip():
        try:
            _expand(current, environ, check)
            return {"state": "expanded", "routes": 10}
        except ExpansionDeferred as exc:
            reason = str(exc)
        except Exception:  # noqa: BLE001 -- five working routes beat a failed upgrade
            reason = "storage_or_check_unavailable"
    try:
        # Returning from ten routes must not leave ten names in the saved waits.
        with closing(sqlite3.connect(db.DB_PATH, timeout=5)) as conn, conn:
            _match_holds(conn, current)
    except (sqlite3.Error, ValueError):
        reason = reason or "saved_waits_unavailable"
    return {"state": "kept_five", "routes": 5, "reason_code": reason} if reason else {"state": "not_requested"}
