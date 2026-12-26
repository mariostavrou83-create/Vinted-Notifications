"""One-time, owner-requested selection of existing Vinted URL searches.

Run before workers start. No names, URLs or individual IDs are logged.
Leave the selection editable through the normal dashboard after applying it.
"""
import json
import os
import re
import time
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import search_settings

MARKER = "vinted_original_url_selection_v1"
SETTING = "MSJ_ORIGINAL_URL_SELECTION"


def _live(conn):
    # The buying guide can supply an automatic collage for a search with
    # no uploaded examples. Use original photo slots as in search_quality_review.
    return conn.execute("""
        SELECT q.id, q.query, COALESCE(d.revision,0) revision,
               COALESCE(s.ebay_enabled,0) ebay,
               COALESCE(d.reference_id,'') <> '' OR EXISTS (
                  SELECT 1 FROM search_reference_photos p WHERE p.query_id=q.id
               ) AS uploaded,
               (SELECT count(*) FROM vinted_keyword_variants v
                WHERE v.query_id=q.id) variants,
               LOWER(TRIM(COALESCE(f.name,'')))='searches i made' AS owner_folder
        FROM queries q
        LEFT JOIN search_dashboard d ON d.query_id=q.id
        LEFT JOIN search_platforms s ON s.query_id=q.id
        LEFT JOIN search_buying_guide g ON g.query_id=q.id
        LEFT JOIN search_folders f ON f.id=g.folder_id
        WHERE COALESCE(d.paused,0)=0 AND COALESCE(d.archived,0)=0
          AND COALESCE(s.vinted_enabled,1)=1
          AND NOT EXISTS (SELECT 1 FROM vinted_home_guides h WHERE h.query_id=q.id)
        ORDER BY q.id
    """).fetchall()


def _has_keyword(url):
    return any(v.strip() for v in parse_qs(urlsplit(url).query).get("search_text", ()))


def _pause(conn, row, now):
    key = row["id"]
    conn.execute("INSERT OR IGNORE INTO search_dashboard(query_id) VALUES (?)", (key,))
    if row["ebay"]:
        # The dashboard pause flag is shared, so keep the eBay side intact.
        conn.execute("UPDATE search_platforms SET vinted_enabled=0 WHERE query_id=?", (key,))
        conn.execute("""UPDATE keyword_candidates SET revision=revision+1
                        WHERE platform='ebay' AND query_id=? AND status='pending'
                        AND revision=?""", (key, row["revision"]))
    conn.execute("""UPDATE search_dashboard SET revision=revision+1, paused=?
                    WHERE query_id=?""", (int(not row["ebay"]), key))
    conn.execute("""UPDATE alert_outbox SET status='cancelled',error='Vinted search paused',
                    lease_token=NULL,leased_until=0
                    WHERE query_id=? AND platform='vinted' AND status='pending'
                    AND leased_until<=? AND substr(content,1,1)!='🏠'""", (key, now))
    conn.execute("""UPDATE keyword_candidates SET status='cancelled',reason='Vinted search paused'
                    WHERE query_id=? AND platform='vinted' AND status='pending'""", (key,))


def apply_once():
    request = os.environ.get(SETTING, "")
    if not request or os.environ.get("MSJ_INDIVIDUAL_SEARCHES") != "1":
        return None
    match = re.fullmatch(r"([1-9][0-9]*)-([1-9][0-9]*)", request)
    if not match:
        raise ValueError("Expected a live saved-search count range")
    low, high = map(int, match.groups())
    with closing(search_settings.connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (MARKER,)).fetchone():
            return None
        rows = _live(conn)
        settings = dict(conn.execute("""SELECT key,value FROM parameters
            WHERE key IN ('protected_original_search_ids','query_refresh_delay',
                          'vinted_requests_per_second','saved_search_alerts_paused')"""))
        protected = set(json.loads(settings.pop("protected_original_search_ids", "[]")))
        live = {r["id"] for r in rows}
        no_photo = {r["id"] for r in rows if not r["uploaded"]}
        words = {r["id"] for r in rows if _has_keyword(r["query"])}
        folder = {r["id"] for r in rows if r["owner_folder"]}
        keep = no_photo & words
        if folder:
            keep &= folder
        summary = {
            "live": len(rows), "checks": sum(max(1, r["variants"]) for r in rows),
            "no_upload": len(no_photo), "url_words": len(words),
            "both": len(no_photo & words), "folder": len(folder),
            "protected_live": len(live & protected), "protected_kept": len(keep & protected),
            "protected_words": len(protected & words),
            "no_variants": sum(not r["variants"] for r in rows),
            "selected": len(keep), "among_oldest_50": sum(r["id"] in keep for r in rows[:50]),
            "selected_checks": sum(max(1, r["variants"]) for r in rows if r["id"] in keep),
        }
        # Guard against a changed inventory or unexpectedly expanded URLs.
        # A mismatch only produces aggregate diagnostics, never a partial edit.
        if (not low <= len(keep) <= high or summary["selected_checks"] != len(keep)
                or settings.get("saved_search_alerts_paused") == "1"):
            return dict(summary, applied=False)
        now = time.time()
        changes = []
        for row in rows:
            if row["id"] not in keep:
                changes.append([row["id"], row["revision"], row["ebay"]])
                _pause(conn, row, now)
        if {r["id"] for r in _live(conn)} != keep:
            raise RuntimeError("Unexpected Vinted membership after selection")
        # Retain the original membership, old speeds and edit revisions only
        # in the private store, in the same transaction as the changes.
        record = json.dumps(dict(at=now, previous=settings, kept=sorted(keep), changed=changes))
        conn.executemany("""INSERT INTO parameters(key,value) VALUES (?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (
                ("vinted_requests_per_second", "0"), ("query_refresh_delay", "1"),
                (MARKER, record),
            ))
        return dict(summary, applied=True, paused=len(changes),
                    dual=sum(row[2] for row in changes), seconds=1)
