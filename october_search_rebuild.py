"""One-time rebuild of weak saved searches from proven October rules.

MSJ_OCTOBER_REBUILD holds a private JSON list of [slot, source, keyword, label].
Each slot keeps its own ID, keyword-variant ID and proxy assignment, and takes
the filters, price limit, blocked words and example photos that the source used
on 21-24 October 2026. Runs in the parent before workers start. It makes no
requests; one verified backup is saved first and all edits commit together.
"""

import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import db
import vinted_keywords
from ebay_store import DEFAULTS
from october_search_report import END, START
from search_cohort_activation import COMMIT_KEY
from search_draft_import import _active, _backup
from search_settings import excluded_by

SETTING = "MSJ_OCTOBER_REBUILD"
MARKER = "october_search_rebuild_v1"
REWORD_SETTING = "MSJ_OCTOBER_REWORD"
REWORD_MARKER = "october_search_reword_v1"
SWAP_SETTING = "MSJ_SEARCH_SWAP"
SWAP_MARKER = "saved_search_swap_v1"  # The first swap; later ones add their plan's hash.
FILTERS = {f"{name}[]" for name in (
    "brand_ids", "catalog", "size_ids", "status_ids", "color_ids", "material_ids")} | {
    f"attribute_ids[{name}]" for name in ("brand", "catalog", "size", "status", "color", "material")}
# The oldest searches had no blocked words. These only drop obvious non-matches.
BLOCKED = ["mens", "men's", "kids", "children", "children's", "bundle", "job lot",
           "replica", "dupe", "inspired"]
logger = logging.getLogger(__name__)


def _source(conn, source, keyword):
    row = conn.execute("""SELECT rule_snapshot FROM search_match_log WHERE query_id=?
        AND matched_at>=? AND matched_at<? ORDER BY matched_at DESC LIMIT 1""",
                       (source, START, END)).fetchone()
    if not row:
        raise ValueError(f"Search #{source} has no saved October rules.")
    rules = json.loads(row[0])
    params = parse_qsl(urlsplit(rules["query"]).query)
    words = rules.get("shared_keywords") or []
    if words:
        if keyword.casefold() not in {w.casefold() for w in words}:
            raise ValueError(f"Search #{source} did not use that keyword in October.")
    elif [v for k, v in params if k == "search_text"] != [keyword]:
        raise ValueError(f"Search #{source} did not use that search text in October.")
    prices = [v for k, v in params if k == "price_to"]
    kept = [(k, v) for k, v in params if k in FILTERS]
    if len(prices) != 1 or not any(k in ("brand_ids[]", "attribute_ids[brand]") for k, _ in kept):
        raise ValueError(f"Search #{source} needs one price limit and a brand.")
    kept += [("currency", "GBP"), ("order", "newest_first"), ("price_to", prices[0])]
    url = "https://www.vinted.co.uk/catalog?" + urlencode(kept)
    exclusions = rules.get("exclusions") or []
    if not words:
        exclusions = list(dict.fromkeys([*exclusions, *BLOCKED]))
    if excluded_by(keyword, exclusions):
        raise ValueError(f"Search #{source} would block its own keyword.")
    config = dict(DEFAULTS)
    maximum = rules.get("vinted_max_total")
    if words:
        # October required the phrase in the listing text for these searches.
        config.update(shared_alert_version=1, shared_keywords=[keyword],
                      max_price=maximum, include_shipping=True)
        if maximum is None:
            raise ValueError(f"Search #{source} has no October buying limit.")
    return dict(url=url, exclusions=exclusions, config=config, maximum=maximum,
                postage=rules.get("vinted_postage_estimate") or 220)


def _identity(url, keyword):
    ids = {}
    for key, values in parse_qs(urlsplit(url).query).items():
        if key in FILTERS:
            name = key.removeprefix("attribute_ids[").rstrip("[]").removesuffix("_ids")
            ids[name] = tuple(sorted(v for value in values for v in value.split(",")))
    return tuple(sorted(ids.items())), keyword.casefold()


def _current(conn, query_id):
    row = conn.execute("""SELECT q.query,q.query_name,COALESCE(d.paused,0),COALESCE(d.archived,0),
        d.reference_id,p.reminder,p.exclusions,b.max_total,b.postage_estimate,s.vinted_enabled,
        s.ebay_enabled,s.ebay_config FROM queries q JOIN search_dashboard d ON d.query_id=q.id
        JOIN search_platforms s ON s.query_id=q.id
        LEFT JOIN search_preferences p ON p.query_id=q.id
        LEFT JOIN vinted_search_budgets b ON b.query_id=q.id WHERE q.id=?""", (query_id,)).fetchone()
    variants = conn.execute(
        "SELECT id,keyword FROM vinted_keyword_variants WHERE query_id=?", (query_id,)).fetchall()
    if not row or row[2] or row[3] or not row[9] or row[10] or len(variants) != 1:
        raise ValueError(f"Search #{query_id} changed; nothing was rebuilt.")
    photos = [list(p) for p in conn.execute(
        "SELECT position,media_id FROM search_reference_photos WHERE query_id=? ORDER BY position", (query_id,))]
    return dict(url=row[0], name=row[1], reference=row[4], reminder=row[5] or "", exclusions=row[6],
                maximum=row[7], postage=row[8], config=row[11], photos=photos,
                variant=variants[0][0], keyword=variants[0][1])


def _start_quietly(conn, slot, variant, keyword, url, now):
    """Keep the row ID, so the fixed proxy assignment stays valid.

    The first check is a quiet baseline: existing listings are not replayed.
    """
    conn.execute("""UPDATE vinted_keyword_variants SET keyword=?,url=?,primed=0,last_item=NULL,
        max_item_id=0,last_check=NULL,last_success=NULL,failures=0,error='' WHERE id=?""",
                 (keyword, vinted_keywords.with_keyword(url, keyword), variant))
    conn.execute("DELETE FROM search_filtered_items WHERE query_id=?", (slot,))
    conn.execute("""UPDATE alert_outbox SET status='cancelled',error='Search rebuilt',
        lease_token=NULL,leased_until=0 WHERE query_id=? AND platform='vinted'
        AND status='pending' AND leased_until<=? AND telegram_message_id IS NULL
        AND substr(content,1,1)!='🏠'""", (slot, now))
    conn.execute("""UPDATE keyword_candidates SET status='cancelled',reason='Search rebuilt'
        WHERE query_id=? AND platform='vinted' AND status='pending'""", (slot,))


def _require_distinct(conn, cohort):
    seen = {}
    for query_id in cohort:
        for url, keyword in conn.execute("""SELECT q.query,v.keyword FROM queries q
                JOIN vinted_keyword_variants v ON v.query_id=q.id WHERE q.id=?""", (query_id,)):
            other = seen.setdefault(_identity(url, keyword), query_id)
            if other != query_id:
                raise ValueError(f"Searches #{other} and #{query_id} would be the same.")


def _cohort(conn):
    saved = conn.execute("SELECT value FROM parameters WHERE key=?", (COMMIT_KEY,)).fetchone()
    return set(json.loads(saved[0])["plan"]["new_ids"]) if saved else set()


def _plan(raw):
    plan = json.loads(raw)
    if (not isinstance(plan, list) or not 1 <= len(plan) <= 100
            or any(not isinstance(r, list) or len(r) != 4 or type(r[0]) is not int or type(r[1]) is not int
                   or not isinstance(r[2], str) or not r[2].strip()
                   or not isinstance(r[3], str) or not 0 < len(r[3].strip()) <= 90 for r in plan)
            or len({r[0] for r in plan}) != len(plan)):
        raise ValueError("Invalid rebuild plan.")
    return plan


def apply_once(raw=None):
    raw = os.environ.get(SETTING) if raw is None else raw
    if not raw:
        return None
    plan = _plan(raw)
    with closing(sqlite3.connect(db.DB_PATH, timeout=5)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (MARKER,)).fetchone():
            return None
        # Check every source first so a rejected plan leaves no backup behind.
        for slot, source, keyword, _ in plan:
            _current(conn, slot)
            _source(conn, source, keyword)
        backup = _backup(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            cohort = _cohort(conn)
            if not {r[0] for r in plan} <= cohort:
                raise ValueError("Only the current reviewed searches can be rebuilt.")
            schedulers, before, now = _active(conn), {}, time.time()
            for slot, source, keyword, label in plan:
                old = before[slot] = _current(conn, slot)
                new = _source(conn, source, keyword)
                origin = conn.execute("""SELECT COALESCE(d.reference_id,g.reference_id),p.reminder
                    FROM queries q LEFT JOIN search_dashboard d ON d.query_id=q.id
                    LEFT JOIN finder_buy_guides g ON g.query_id=q.id
                    LEFT JOIN search_preferences p ON p.query_id=q.id WHERE q.id=?""", (source,)).fetchone()
                reference, reminder = origin or (None, "")
                prefix = old["name"].split(" · ", 1)[0] + " · " if " · " in old["name"] else ""
                conn.execute("UPDATE queries SET query=?,query_name=?,last_item=NULL WHERE id=?",
                             (new["url"], prefix + label.strip(), slot))
                conn.execute("INSERT OR REPLACE INTO search_preferences(query_id,reminder,exclusions) VALUES(?,?,?)",
                             (slot, reminder or "", json.dumps(new["exclusions"], ensure_ascii=False)))
                conn.execute("INSERT OR REPLACE INTO vinted_search_budgets(query_id,max_total,postage_estimate) VALUES(?,?,?)",
                             (slot, new["maximum"], new["postage"]))
                conn.execute("UPDATE search_platforms SET ebay_config=? WHERE query_id=?",
                             (json.dumps(new["config"], sort_keys=True), slot))
                conn.execute("""UPDATE search_dashboard SET reference_id=?,rebaseline=1,revision=revision+1
                    WHERE query_id=?""", (reference, slot))
                conn.execute("DELETE FROM search_reference_photos WHERE query_id=?", (slot,))
                conn.execute("""INSERT INTO search_reference_photos(query_id,position,media_id)
                    SELECT ?,position,media_id FROM search_reference_photos WHERE query_id=?""", (slot, source))
                _start_quietly(conn, slot, old["variant"], keyword, new["url"], now)
            _require_distinct(conn, cohort)
            if _active(conn) != schedulers:
                raise ValueError("The proxy assignment would change; nothing was rebuilt.")
            conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)", (MARKER, json.dumps(
                dict(applied_at=now, backup=backup, plan=plan, before=before), ensure_ascii=False)))
    return dict(rebuilt=len(plan), active=len(schedulers))


def reword_once(raw=None):
    """Swap only the word of listed searches: [slot, old word, new word, label].

    For words that Vinted returns nothing for. Filters, limits, blocked words
    and photos stay as they are.
    """
    raw = os.environ.get(REWORD_SETTING) if raw is None else raw
    if not raw:
        return None
    plan = json.loads(raw)
    if (not isinstance(plan, list) or not 1 <= len(plan) <= 100
            or any(not isinstance(r, list) or len(r) != 4 or type(r[0]) is not int
                   or any(not isinstance(v, str) or not v.strip() for v in r[1:]) for r in plan)
            or len({r[0] for r in plan}) != len(plan)):
        raise ValueError("Invalid reword plan.")
    with closing(sqlite3.connect(db.DB_PATH, timeout=5)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (REWORD_MARKER,)).fetchone():
            return None
        cohort, schedulers, before, now = _cohort(conn), _active(conn), {}, time.time()
        for slot, expected, keyword, label in plan:
            old = before[slot] = _current(conn, slot)
            if slot not in cohort or old["keyword"] != expected:
                raise ValueError(f"Search #{slot} changed; nothing was reworded.")
            if excluded_by(keyword, json.loads(old["exclusions"] or "[]")):
                raise ValueError(f"Search #{slot} would block its own keyword.")
            config = json.loads(old["config"])
            if config.get("shared_keywords"):
                config["shared_keywords"] = [keyword]
            prefix = old["name"].split(" · ", 1)[0] + " · " if " · " in old["name"] else ""
            conn.execute("UPDATE queries SET query_name=?,last_item=NULL WHERE id=?", (prefix + label, slot))
            conn.execute("UPDATE search_platforms SET ebay_config=? WHERE query_id=?",
                         (json.dumps(config, sort_keys=True), slot))
            conn.execute("UPDATE search_dashboard SET rebaseline=1,revision=revision+1 WHERE query_id=?", (slot,))
            _start_quietly(conn, slot, old["variant"], keyword, old["url"], now)
        _require_distinct(conn, cohort)
        if _active(conn) != schedulers:
            raise ValueError("The proxy assignment would change; nothing was reworded.")
        conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)", (REWORD_MARKER, json.dumps(
            dict(applied_at=now, plan=plan, before=before), ensure_ascii=False)))
    return dict(reworded=len(plan), active=len(schedulers))


def swap_once(raw=None):
    """Replace quiet searches: [slot, pattern, brand IDs, category ID, price, word, label].

    The pattern is an active search whose sizes and blocked words are copied.
    Its example photos and notes come too only when the brand is the same. The
    word must appear in the listing, and the price limit covers the item only.
    Each different plan is applied once, so searches can keep being improved.
    """
    raw = os.environ.get(SWAP_SETTING) if raw is None else raw
    if not raw:
        return None
    plan = json.loads(raw)
    if (not isinstance(plan, list) or not 1 <= len(plan) <= 100
            or any(not isinstance(r, list) or len(r) != 7 or type(r[0]) is not int or type(r[1]) is not int
                   or not isinstance(r[2], list) or not r[2] or type(r[4]) is not int or not 1 <= r[4] <= 200
                   or any(type(n) is not int or n <= 0 for n in [*r[2], r[3]])
                   or any(not isinstance(v, str) or not v.strip() for v in r[5:]) for r in plan)
            or len({r[0] for r in plan}) != len(plan)
            or {r[0] for r in plan} & {r[1] for r in plan}):
        raise ValueError("Invalid swap plan.")
    with closing(sqlite3.connect(db.DB_PATH, timeout=5)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        first = conn.execute("SELECT value FROM parameters WHERE key=?", (SWAP_MARKER,)).fetchone()
        digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]
        marker = f"{SWAP_MARKER}:{digest}" if first else SWAP_MARKER
        if first and (json.loads(first[0])["plan"] == plan
                      or conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone()):
            return None
        backup = _backup(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            cohort, schedulers, before, now = _cohort(conn), _active(conn), {}, time.time()
            if not {q for r in plan for q in r[:2]} <= cohort:
                raise ValueError("Only the current reviewed searches can be swapped.")
            for slot, source, brands, category, price, keyword, label in plan:
                old, pattern = _current(conn, slot), _current(conn, source)
                before[slot] = old
                exclusions = json.loads(pattern["exclusions"] or "[]")
                if excluded_by(keyword, exclusions):
                    raise ValueError(f"Search #{slot} would block its own keyword.")
                params = parse_qsl(urlsplit(pattern["url"]).query)
                own = {v for k, v in params if k in ("brand_ids[]", "attribute_ids[brand]")}
                sizes = [(k, v) for k, v in params if k in ("size_ids[]", "attribute_ids[size]")]
                url = "https://www.vinted.co.uk/catalog?" + urlencode(
                    [("brand_ids[]", b) for b in brands] + [("catalog[]", category), *sizes,
                     ("currency", "GBP"), ("order", "newest_first"), ("price_to", price)])
                same = own == {str(b) for b in brands}
                config = dict(DEFAULTS)
                config.update(shared_alert_version=1, shared_keywords=[keyword])
                prefix = old["name"].split(" · ", 1)[0] + " · " if " · " in old["name"] else ""
                conn.execute("UPDATE queries SET query=?,query_name=?,last_item=NULL WHERE id=?",
                             (url, prefix + label.strip(), slot))
                conn.execute("INSERT OR REPLACE INTO search_preferences(query_id,reminder,exclusions) VALUES(?,?,?)",
                             (slot, pattern["reminder"] if same else "", json.dumps(exclusions, ensure_ascii=False)))
                conn.execute("INSERT OR REPLACE INTO vinted_search_budgets(query_id,max_total,postage_estimate) VALUES(?,NULL,?)",
                             (slot, pattern["postage"] or 220))
                conn.execute("UPDATE search_platforms SET ebay_config=? WHERE query_id=?",
                             (json.dumps(config, sort_keys=True), slot))
                conn.execute("""UPDATE search_dashboard SET reference_id=?,rebaseline=1,revision=revision+1
                    WHERE query_id=?""", (pattern["reference"] if same else None, slot))
                conn.execute("DELETE FROM search_reference_photos WHERE query_id=?", (slot,))
                if same:
                    conn.execute("""INSERT INTO search_reference_photos(query_id,position,media_id)
                        SELECT ?,position,media_id FROM search_reference_photos WHERE query_id=?""", (slot, source))
                _start_quietly(conn, slot, old["variant"], keyword, url, now)
            _require_distinct(conn, cohort)
            if _active(conn) != schedulers:
                raise ValueError("The proxy assignment would change; nothing was swapped.")
            conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)", (marker, json.dumps(
                dict(applied_at=now, backup=backup, plan=plan, before=before), ensure_ascii=False)))
    return dict(swapped=len(plan), active=len(schedulers))


def startup():
    """Each step is independent, opt-in and applied once."""
    results = []
    for setting, step in ((SETTING, apply_once), (REWORD_SETTING, reword_once),
                          (SWAP_SETTING, swap_once)):
        if not os.environ.get(setting):
            continue
        try:
            result = step()
            logger.info("October search rebuild: %s", result or "already applied")
            results.append(result)
        except Exception as exc:  # noqa: BLE001 -- all edits roll back; keep monitoring
            detail = str(exc) if type(exc) is ValueError else ""
            logger.warning("October search rebuild not applied: %s %s", type(exc).__name__, detail)
    return results or None
