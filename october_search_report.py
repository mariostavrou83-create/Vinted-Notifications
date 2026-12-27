"""Read-only owner reports for tuning saved searches.

MSJ_OCTOBER_SEARCH_REPORT=1 logs the searches that sent alerts on 21-24 October
2026, as IDs, counts and names of changed fields only.

MSJ_CURRENT_SEARCH_REPORT=1 logs the wording, filters and results of the active
saved searches to the private service log, so it must stay off by default.

Neither includes listing data, seller data or credentials. Both make no
requests, open the database read-only and run once per startup.
"""

import json
import logging
import os
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import db

SETTING = "MSJ_OCTOBER_SEARCH_REPORT"
CURRENT_SETTING = "MSJ_CURRENT_SEARCH_REPORT"
LONDON = timezone(timedelta(hours=1))  # BST applied throughout these four days.
START = datetime(2026, 10, 21, tzinfo=LONDON).timestamp()
END = datetime(2026, 10, 25, tzinfo=LONDON).timestamp()
COMPARED = ("query", "shared_keywords", "exclusions", "vinted_max_total")
logger = logging.getLogger(__name__)


def _grouped(conn, sql):
    result = {}
    for query_id, label, count in conn.execute(sql):
        result.setdefault(query_id, {})[label or "none"] = count
    return result


def build_current():
    import search_settings

    path = Path(db.DB_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(path, uri=True, timeout=2)) as conn:
        conn.execute("BEGIN")
        alerts = _grouped(conn, """SELECT query_id,status,COUNT(*) FROM alert_outbox
            WHERE platform='vinted' AND substr(content,1,1)!='🏠' GROUP BY query_id,status""")
        candidates = _grouped(conn, """SELECT query_id,status||': '||COALESCE(reason,''),COUNT(*)
            FROM keyword_candidates WHERE platform='vinted' GROUP BY 1,2""")
        filtered = dict(conn.execute(
            "SELECT query_id,COUNT(*) FROM search_filtered_items GROUP BY query_id"))
    rows = []
    for query_id in sorted(row[0] for row in search_settings.active_queries()):
        search = search_settings.get_search(query_id)
        rows.append({
            "id": query_id, "name": search["query_name"], "url": search["query"],
            "keywords": search.get("vinted_keywords") or search.get("shared_keywords"),
            "exclusions": search.get("exclusions"), "max": search.get("vinted_max_total"),
            "alerts": alerts.get(query_id, {}), "candidates": candidates.get(query_id, {}),
            "filtered": filtered.get(query_id, 0),
        })
    return rows


def emit_current():
    if os.environ.get(CURRENT_SETTING) != "1":
        return None
    try:
        rows = build_current()
        logger.info("Current searches summary: searches=%s", len(rows))
        for row in rows:
            logger.info("Current search: %s", json.dumps(row, ensure_ascii=False, separators=(",", ":")))
        return rows
    except Exception as exc:  # noqa: BLE001 -- a report must never stop startup
        logger.warning("Current searches report unavailable: %s", type(exc).__name__)
        return None


def _normal(value):
    if isinstance(value, str):
        return value.replace("\r\n", "\n").strip()
    return value


def build():
    import search_settings

    path = Path(db.DB_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(path, uri=True, timeout=2)) as conn:
        conn.execute("BEGIN")
        alerts = conn.execute(
            """SELECT query_id,sent_at FROM alert_outbox
            WHERE platform='vinted' AND sent_at>=? AND sent_at<?
            AND substr(content,1,1)!='🏠'""",
            (START, END),
        ).fetchall()
        snapshots = {}
        for query_id, rules in conn.execute(
            """SELECT query_id,rule_snapshot FROM search_match_log
            WHERE matched_at>=? AND matched_at<? ORDER BY matched_at""",
            (START, END),
        ):
            snapshots[query_id] = rules
        checks = dict(conn.execute(
            "SELECT query_id,COUNT(*) FROM vinted_keyword_variants GROUP BY query_id"
        ))
        runs = [
            [row[0], datetime.fromtimestamp(row[1], UTC).isoformat() if row[1] else None]
            for row in conn.execute("SELECT id,applied_at FROM search_audit_runs ORDER BY started_at")
        ]
    counts = Counter(query_id for query_id, _ in alerts if query_id is not None)
    days = Counter(datetime.fromtimestamp(at, LONDON).date().isoformat() for _, at in alerts)
    rows = []
    for query_id in sorted(set(counts) | set(snapshots)):
        current = search_settings.get_search(query_id)
        changed = None  # Unknown when the October settings were not recorded.
        if current and query_id in snapshots:
            old = json.loads(snapshots[query_id])
            changed = [k for k in COMPARED if _normal(old.get(k)) != _normal(current.get(k))]
        state = "missing" if not current else "archived" if current["archived"] else (
            "paused" if current["paused"] else "active")
        rows.append([query_id, counts[query_id], max(1, checks.get(query_id, 0)), state, changed])
    rows.sort(key=lambda row: (-row[1] / row[2], row[0]))
    return {"runs": runs, "days": dict(sorted(days.items())), "total": len(alerts),
            "unassigned": sum(q is None for q, _ in alerts), "rows": rows}


def emit():
    if os.environ.get(SETTING) != "1":
        return None
    try:
        report = build()
        header = {key: value for key, value in report.items() if key != "rows"}
        logger.info("October searches summary: %s searches=%s",
                    json.dumps(header, separators=(",", ":")), len(report["rows"]))
        # Columns: id, alerts sent, checks used now, state now, fields edited since.
        for start in range(0, len(report["rows"]), 40):
            logger.info("October searches rows from %s: %s", start,
                        json.dumps(report["rows"][start:start + 40], separators=(",", ":")))
        return report
    except Exception as exc:  # noqa: BLE001 -- a report must never stop startup
        logger.warning("October searches report unavailable: %s", type(exc).__name__)
        return None
