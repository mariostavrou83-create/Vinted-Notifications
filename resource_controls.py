"""A shared Vinted polling ceiling: adding searches changes cycle length, not load."""

import math
import os
import statistics
import time
from contextlib import closing

import db
import search_settings

DEFAULT_REQUESTS_PER_SECOND = 10
MAX_REQUESTS_PER_SECOND = 60
INDIVIDUAL_REQUESTS_PER_SECOND = 2.0


def individual_rate_ceiling(configured, checks, target, *, route_counts=None):
    """Bound anonymous exact searches independently of the requested revisit time.

    Fast mode is a latency preference, not permission to send an unbounded
    burst. A lower owner ceiling or a small/slow search set still wins.
    Provider reductions are applied by RequestBudget after this ceiling.
    """
    if route_counts is not None:
        from search_proxy_routes import REQUESTS_PER_ROUTE, revisit_floor
        maximum = REQUESTS_PER_ROUTE * len(route_counts)
        return min(maximum, configured or maximum,
                   len(route_counts) * max(route_counts, default=0) / max(revisit_floor(route_counts), target)
                   if any(route_counts) else maximum)
    return min(INDIVIDUAL_REQUESTS_PER_SECOND,
               configured or INDIVIDUAL_REQUESTS_PER_SECOND,
               checks / target if checks else INDIVIDUAL_REQUESTS_PER_SECOND)


def apply_deployment_targets():
    """Apply an explicitly configured pair once, preserving subsequent owner edits."""
    value = os.environ.get("FINDER_ALERT_TARGETS")
    if not value:
        return None

    import vinted_home_controls

    home, separator, saved = value.partition(":")
    if not separator or not saved.isascii() or not saved.isdecimal() or len(saved) > 3:
        raise ValueError("FINDER_ALERT_TARGETS must contain Home and saved-search seconds.")
    home = vinted_home_controls.parse_target(home)
    saved = int(saved)
    if not 1 <= saved <= 300:
        raise ValueError("Saved-search target must be between 1 and 300 seconds.")

    marker = "finder_applied_alert_targets"
    encoded = f"{home}:{saved}"
    with closing(search_settings.connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM parameters WHERE key=? AND value=?", (marker, encoded)).fetchone():
            return None
        conn.executemany(
            "INSERT OR REPLACE INTO parameters(key,value) VALUES(?,?)",
            (
                ("query_refresh_delay", str(saved)),
                ("vinted_requests_per_second", "0"),
                ("home_monitor_enabled", "1"),
                (vinted_home_controls.TARGET_KEY, str(home)),
                (marker, encoded),
            ),
        )
    return home, saved


def request_rate():
    try:
        value = int(
            db.get_parameter("vinted_requests_per_second")
            or DEFAULT_REQUESTS_PER_SECOND
        )
        return max(0, min(MAX_REQUESTS_PER_SECOND, value))
    except (ValueError, TypeError):
        return DEFAULT_REQUESTS_PER_SECOND


def save_rate(value, interval=None):
    if not str(value).isdigit() or not 0 <= int(value) <= MAX_REQUESTS_PER_SECOND:
        raise ValueError(
            "Choose fast mode (0), or 1–60 total Vinted checks per second."
        )
    if interval is not None:
        try:
            interval = float(interval)
        except (ValueError, TypeError):
            raise ValueError("Choose a repeat interval between 1 and 300 seconds.") from None
        if not math.isfinite(interval) or not 1 <= interval <= 300:
            raise ValueError("Choose a repeat interval between 1 and 300 seconds.")
    with closing(search_settings.connection()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO parameters VALUES ('vinted_requests_per_second',?)",
            (str(value),),
        )
        if interval is not None or int(value) == 0:
            conn.execute(
                "INSERT OR REPLACE INTO parameters VALUES ('query_refresh_delay',?)",
                (format(interval if interval is not None else 1, 'g'),),
            )


def summary():
    import vinted_keywords

    searches = search_settings.active_queries()
    active = len(searches)
    queries = vinted_keywords.expand(searches)
    checks = len(queries)
    rate = request_rate()
    target = max(1, float(db.get_parameter("query_refresh_delay") or 15))
    if os.environ.get("MSJ_SEARCH_COHORT_BLOCKED") == "1":
        # A committed cohort must never be estimated against stale/fallback
        # routes, nor display old measurements as current operating capacity.
        return {
            "active": active, "checks": checks, "rate": rate,
            "blocked": True, "effective_rate_ceiling": 0,
            "cycle": target, "target": target, "measured_checks": 0,
            "measured_cycle": None, "measured_max": None,
            "measured_p95": None, "over_five_seconds": 0,
            "mode": "Blocked", "options": [],
        }
    individual = os.environ.get("MSJ_INDIVIDUAL_SEARCHES") == "1"
    route_counts = None
    if individual:
        from search_proxy_routes import configured_routes, resolve_routes, RouteConfigurationError
        routes = resolve_routes(configured_routes(), queries)
        if routes:
            assigned = {q for route in routes for q in route.searches}
            if set(queries) - assigned:
                raise RouteConfigurationError("Active searches need an explicit fixed route assignment")
            route_counts = [sum(q in queries for q in route.searches) for route in routes]
            from search_proxy_routes import revisit_floor
            target = max(revisit_floor(route_counts), target)
    effective_rate = individual_rate_ceiling(rate, checks, target, route_counts=route_counts) if individual else rate
    effective_checks = max(route_counts) * len(route_counts) if route_counts else checks
    options = [
        {
            "rate": value,
            "name": name,
            "cycle": round(
                max(target, effective_checks / individual_rate_ceiling(value, checks, target, route_counts=route_counts)
                    if individual else checks / value if value else 0), 1
            ),
        }
        for value, name in ((0, "Fast"), (10, "Balanced"), (5, "Budget"))
    ]
    cycle = round(max(target, effective_checks / effective_rate if effective_rate else 0), 1)
    fresh_after = time.time() - max(120, cycle * 3)
    measured = []
    # Include each independent keyword, not just the last variant which wrote
    # its parent search's health row. Ignore paused, stale and failed checks.
    with closing(search_settings.connection()) as conn:
        for table, id_column, sign in (
            ("search_health", "query_id", 1),
            ("vinted_keyword_variants", "id", -1),
        ):
            for row in conn.execute(
                f"SELECT {id_column},actual_interval,last_success,error FROM {table}"
            ):
                interval = row["actual_interval"]
                if (
                    sign * row[id_column] in queries
                    and row["last_success"] is not None
                    and row["last_success"] >= fresh_after
                    and not row["error"]
                    and interval is not None
                    and math.isfinite(interval)
                    and interval > 0
                ):
                    measured.append(interval)
    measured.sort()
    return {
        "active": active,
        "checks": checks,
        "rate": rate,
        "blocked": False,
        "effective_rate_ceiling": effective_rate,
        "cycle": cycle,
        "target": target,
        "measured_checks": len(measured),
        "measured_cycle": round(statistics.median(measured), 1) if measured else None,
        "measured_max": round(max(measured), 2) if measured else None,
        "over_five_seconds": sum(interval > 5 for interval in measured),
        "measured_p95": (
            round(measured[min(len(measured) - 1, int(len(measured) * 0.95))], 1)
            if measured
            else None
        ),
        "mode": {0: "Fast", 10: "Balanced", 5: "Budget"}.get(rate, "Custom"),
        "options": options,
    }
