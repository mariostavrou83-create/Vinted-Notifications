"""Explicit startup-only cutover from forty saved searches to 100 reviewed drafts.

Credentials stay in the pending environment value. No marketplace requests occur
here. Call startup only before child workers start, after the previous deployment
has stopped; never call it from a live dashboard mutation.
"""

import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import db
from search_draft_import import _active, _backup
from search_proxy_routes import ASSIGNMENT_KEY, ENVIRONMENT_KEY, HOLD_KEY, parse_routes

PENDING_ENV = "MSJ_SEARCH_PROXY_ROUTES_PENDING"
PLAN_ENV = "MSJ_SEARCH_COHORT_ACTIVATION"
PREVIEW_ENV = "MSJ_SEARCH_COHORT_PREVIEW"
BLOCKED_ENV = "MSJ_SEARCH_COHORT_BLOCKED"
COMMIT_KEY = "vinted_search_cohort_activation_v1"
HOME_KEY = "vinted_search_cohort_home_scope_v1"
PREFLIGHT_HOLDS_KEY = "vinted_search_cohort_preflight_holds_v1"
logger = logging.getLogger(__name__)


class ActivationDeferred(ValueError):
    def __init__(self, reason_code):
        self.reason_code = reason_code
        super().__init__(reason_code)


class PreflightFailed(ActivationDeferred):
    def __init__(self, proxy_holds=None, provider_until=0):
        self.proxy_holds = proxy_holds or {}
        self.provider_until = provider_until
        super().__init__("preflight_failed")


class RefusalStorageFailed(RuntimeError):
    pass


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(_encoded(value).encode()).hexdigest()


def _parameter(conn, key):
    row = conn.execute("SELECT value FROM parameters WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _store(conn, key, value):
    conn.execute("INSERT INTO parameters(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, _encoded(value)))


def _definition(conn, query_id):
    fields = {
        "queries": "id query query_name",
        "search_preferences": "query_id reminder exclusions",
        "search_dashboard": "query_id paused archived reference_id revision rebaseline",
        "search_buying_guide": "query_id max_buy resale_low resale_high must_have folder_id",
        "vinted_search_budgets": "query_id max_total postage_estimate",
        "search_platforms": "query_id vinted_enabled ebay_enabled ebay_generation ebay_config",
        "finder_buy_guides": "query_id reference_id guidance display_name style_alert_cap",
        "vinted_home_guides": "query_id style_key",
        "vinted_keyword_variants": "id query_id position keyword url primed",
        "search_reference_photos": "query_id position media_id",
    }
    result = {}
    for table, columns in fields.items():
        key = "id" if table == "queries" else "query_id"
        result[table] = [list(row) for row in conn.execute(
            f"SELECT {','.join(columns.split())} FROM {table} WHERE {key}=? ORDER BY 1,2", (query_id,))]
    # Image objects/pages are immutable; guard their pointers without reading BLOBs.
    reference = conn.execute("""SELECT COALESCE(d.reference_id,g.reference_id) FROM queries q
        LEFT JOIN search_dashboard d ON d.query_id=q.id
        LEFT JOIN finder_buy_guides g ON g.query_id=q.id WHERE q.id=?""", (query_id,)).fetchone()
    result["reference_pages"] = [list(row) for row in conn.execute(
        "SELECT reference_id,page,media_id FROM dashboard_reference_pages WHERE reference_id=? ORDER BY page",
        (reference[0] if reference else None,))]
    return result


def _fingerprint(conn, identities):
    return _sha({str(q): _definition(conn, q) for q in sorted(identities)})


def _identity(route):
    proxy = urlsplit(route.proxy)
    # Never store user names/passwords or their hashes in a preview/commit record.
    return [route.name, proxy.scheme, proxy.hostname.lower(), proxy.port]


def _current_routes(conn, raw, active):
    routes = parse_routes(raw)
    if len(routes) != 2:
        raise ValueError("Activation requires the existing two-route configuration.")
    saved = json.loads(_parameter(conn, ASSIGNMENT_KEY) or "null")
    if (not isinstance(saved, dict) or set(saved) != {r.name for r in routes}
            or any(not isinstance(ids, list) or len(ids) != 20
                   or any(type(q) is not int or q == 0 for q in ids) for ids in saved.values())
            or sorted(q for ids in saved.values() for q in ids) != active):
        raise ValueError("The current forty-route assignment must match the active searches.")
    if any(r.searches and list(r.searches) != saved[r.name] for r in routes):
        raise ValueError("The current route configuration disagrees with its saved assignment.")
    return routes, saved


def _reviewed(conn, batch_id, folder_id):
    batch = conn.execute("SELECT manifest_sha,summary FROM search_draft_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if not batch:
        raise ValueError("The reviewed draft batch was not found.")
    summary = json.loads(batch[1])
    identities = summary.get("query_ids")
    if (summary.get("folder_id") != folder_id or summary.get("created") != 100
            or not isinstance(identities, list) or len(identities) != 100
            or any(type(q) is not int or q <= 0 for q in identities) or len(set(identities)) != 100):
        raise ValueError("The reviewed draft cohort does not match the selected folder.")
    folder_members = [r[0] for r in conn.execute("SELECT query_id FROM search_buying_guide WHERE folder_id=? ORDER BY query_id", (folder_id,))]
    if sorted(identities) != folder_members:
        raise ValueError("The review folder membership changed.")
    schedulers = []
    for query_id in identities:
        row = conn.execute("""SELECT d.paused,d.archived,s.vinted_enabled,s.ebay_enabled
            FROM queries q JOIN search_dashboard d ON d.query_id=q.id
            JOIN search_platforms s ON s.query_id=q.id WHERE q.id=?""", (query_id,)).fetchone()
        variants = conn.execute("SELECT id,primed FROM vinted_keyword_variants WHERE query_id=?", (query_id,)).fetchall()
        if (row != (1,0,1,0) or len(variants) != 1 or variants[0][1]
                or conn.execute("SELECT 1 FROM vinted_home_guides WHERE query_id=?", (query_id,)).fetchone()):
            raise ValueError("Every reviewed draft must still be paused, Vinted-only, and unprimed with one phrase.")
        schedulers.append(-variants[0][0])
    return identities, schedulers, batch[0]


def preview(batch_id, folder_id, route_names, *, environ=None):
    """Return the exact credential-free plan to review and arm in PLAN_ENV."""
    environ = os.environ if environ is None else environ
    if (not isinstance(batch_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", batch_id)
            or type(folder_id) is not int or folder_id <= 0
            or not isinstance(route_names, list) or len(route_names) != 5
            or any(not isinstance(n, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", n) for n in route_names)
            or len(set(route_names)) != 5):
        raise ValueError("Choose the reviewed batch, folder, and five distinct route names.")
    with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if _parameter(conn, COMMIT_KEY):
            raise ValueError("This saved-search cohort upgrade has already been applied.")
        active = _active(conn)
        if len(active) != 40 or any(q <= 0 for q in active):
            raise ValueError("Preview requires the forty original URL searches.")
        old_routes, old_assignment = _current_routes(conn, environ.get(ENVIRONMENT_KEY), active)
        if route_names[:2] != [r.name for r in old_routes]:
            raise ValueError("Keep the current two route names first and append three new names.")
        new_ids, schedulers, batch_sha = _reviewed(conn, batch_id, folder_id)
        if set(active) & set(new_ids):
            raise ValueError("The new cohort must be separate from the old searches.")
        home_ids = _home_ids(conn)
        return dict(schema_version=1, batch_id=batch_id, folder_id=folder_id,
                    batch_sha=batch_sha, old_ids=active, new_ids=new_ids,
                    old_sha=_fingerprint(conn, active), new_sha=_fingerprint(conn, new_ids),
                    old_assignment=old_assignment, old_routes=[_identity(r) for r in old_routes],
                    routes={name: schedulers[i*20:(i+1)*20] for i,name in enumerate(route_names)},
                    home_ids=home_ids)


def _pending(raw, plan):
    routes = parse_routes(raw)
    if (len(routes) != 5 or {r.name:list(r.searches) for r in routes} != plan["routes"]
            or [_identity(r) for r in routes[:2]] != plan["old_routes"]):
        raise ValueError("Pending credentials must retain the first two proxies and match all five explicit assignments.")
    return routes


def emit_startup_preview(*, environ=None):
    """Explicit read-only operations preview; logs no credentials or seller data."""
    environ = os.environ if environ is None else environ
    raw = environ.get(PREVIEW_ENV)
    if not raw:
        return None
    try:
        if not isinstance(raw,str) or len(raw) > 1000:
            raise ValueError
        request = json.loads(raw)
        if not isinstance(request,dict) or set(request) != {"batch_id","folder_id"}:
            raise ValueError
        routes = parse_routes(environ.get(ENVIRONMENT_KEY))
        names = [r.name for r in routes]
        suffix = 3
        while len(names) < 5:
            name = f"fixed{suffix}"
            suffix += 1
            if name not in names:
                names.append(name)
        plan = preview(request["batch_id"], request["folder_id"], names, environ=environ)
        result = dict(plan=plan, existing_routes=[dict(name=r.name, host=urlsplit(r.proxy).hostname,
                      port=urlsplit(r.proxy).port) for r in routes], pending_route_names=names)
        encoded = _encoded(result)
        if len(encoded.encode()) <= 12_000:
            logger.info("Search cohort preview: %s", encoded)
        else:
            chunks = [encoded[i:i+6000] for i in range(0,len(encoded),6000)]
            digest = hashlib.sha256(encoded.encode()).hexdigest()
            for index, chunk in enumerate(chunks,1):
                logger.info("Search cohort preview chunk %s/%s sha256=%s: %s", index,len(chunks),digest,chunk)
        return result
    except (ValueError,TypeError,KeyError,sqlite3.Error):
        logger.warning("Search cohort preview unavailable; existing configuration retained")
        return None


def _holds(conn, old_names, new_names):
    raw = _parameter(conn, HOLD_KEY)
    saved = json.loads(raw) if raw is not None else {name:0 for name in old_names}
    if (not isinstance(saved, dict) or set(saved) != set(old_names)
            or any(type(value) not in (int,float) or not math.isfinite(value)
                   or not 0 <= value <= 4102444800 for value in saved.values())):
        raise ValueError("The existing proxy holds require review before activation.")
    return {name:saved.get(name,0) for name in new_names}


def preflight(routes):
    """One bounded provider-owned IPv4 check per proxy; no account/catalogue calls."""
    import httpx
    from polling import retry_after_seconds

    def check(route):
        started = time.monotonic()
        try:
            with httpx.Client(proxy=route.proxy, trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(5, connect=2),
                              limits=httpx.Limits(max_connections=1, max_keepalive_connections=0)) as client:
                with client.stream("GET", "https://ipv4.webshare.io/") as response:
                    if response.status_code in (407,429):
                        until = time.time() + max(60,retry_after_seconds(response.headers.get("Retry-After")))
                        return dict(proxy_hold=until) if response.status_code == 407 else dict(provider_hold=until)
                    if response.status_code != 200:
                        return {}
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > 64 or time.monotonic() - started > 5:
                            return {}
                    return dict(ip=str(ipaddress.IPv4Address(bytes(body).decode("ascii").strip())))
        except httpx.ProxyError:
            # HTTPS CONNECT refusals can hide the response headers. Retain the
            # same conservative proxy-error floor as normal fixed clients.
            return dict(proxy_hold=time.time()+60)
        except Exception:
            return {}  # Never propagate exception text containing a proxy URL.

    try:
        with ThreadPoolExecutor(max_workers=len(routes), thread_name_prefix="proxy-activation-check") as pool:
            futures = [pool.submit(check, route) for route in routes]
            results = [future.result() for future in futures]
    except Exception:
        raise PreflightFailed() from None
    addresses = [result.get("ip") for result in results]
    if None in addresses or len(set(addresses)) != len(routes):
        raise PreflightFailed({route.name:result["proxy_hold"] for route,result in zip(routes,results)
                              if "proxy_hold" in result}, max((r.get("provider_hold",0) for r in results),default=0))
    return {"checked":len(routes), "distinct_ipv4":len(routes)}


def _preflight_holds(conn, names):
    raw = _parameter(conn,PREFLIGHT_HOLDS_KEY)
    saved = json.loads(raw) if raw else {"routes":{},"provider_until":0}
    if (not isinstance(saved,dict) or set(saved) != {"routes","provider_until"}
            or not isinstance(saved["routes"],dict) or set(saved["routes"]) - set(names)
            or any(type(v) not in (int,float) or not math.isfinite(v) or not 0 <= v <= 4102444800
                   for v in [*saved["routes"].values(), saved["provider_until"]])):
        raise ActivationDeferred("invalid_preflight_hold")
    return saved


def _record_preflight_refusal(conn, failure, names):
    if not failure.proxy_holds and not failure.provider_until:
        return
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            old = _holds(conn,names[:2],names[:2])
            staged = _preflight_holds(conn,names)
            for name,until in failure.proxy_holds.items():
                staged["routes"][name] = max(staged["routes"].get(name,0),until)
                if name in old:
                    old[name] = max(old[name],until)
            staged["provider_until"] = max(staged["provider_until"],failure.provider_until)
            _store(conn,PREFLIGHT_HOLDS_KEY,staged)
            if set(failure.proxy_holds) & set(old):
                _store(conn,HOLD_KEY,old)
    except (ValueError,sqlite3.Error):
        raise RefusalStorageFailed() from None


def _home_ids(conn):
    from home_search_scope import selection, for_home, cohort_exclusions
    selected, excluded = selection(conn), cohort_exclusions(conn)
    result = []
    for row in conn.execute("""SELECT q.id,COALESCE(d.paused,0),COALESCE(d.archived,0),
            COALESCE(d.revision,0),COALESCE(s.vinted_enabled,1) FROM queries q
            LEFT JOIN search_dashboard d ON d.query_id=q.id
            LEFT JOIN search_platforms s ON s.query_id=q.id ORDER BY q.id"""):
        search = for_home(dict(zip(("id","paused","archived","revision","vinted_enabled"), row)),
                          selected=selected, excluded=excluded)
        if not search["paused"] and not search["archived"] and search["vinted_enabled"]:
            result.append(search["id"])
    return result


def _validate_current(conn, plan, routes, current_raw):
    if _parameter(conn, COMMIT_KEY):
        raise ValueError("An activation was already committed; restart to load it.")
    old = _active(conn)
    current_routes, assignment = _current_routes(conn, current_raw, old)
    new_ids, new_schedulers, batch_sha = _reviewed(conn, plan["batch_id"], plan["folder_id"])
    if (old != plan["old_ids"] or new_ids != plan["new_ids"] or batch_sha != plan["batch_sha"]
            or _fingerprint(conn, old) != plan["old_sha"]
            or _fingerprint(conn, new_ids) != plan["new_sha"]
            or assignment != plan["old_assignment"]
            or [_identity(r) for r in current_routes] != plan["old_routes"]
            or sorted(new_schedulers) != sorted(q for r in routes for q in r.searches)
            or _home_ids(conn) != plan["home_ids"]):
        raise ActivationDeferred("stale_plan")
    if _parameter(conn, HOME_KEY):
        raise ValueError("An existing cohort Home scope requires review.")
    return old, new_ids, new_schedulers


def _activate(plan, pending_raw, current_raw):
    routes = _pending(pending_raw, plan)
    names = [r.name for r in routes]
    with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        _validate_current(conn, plan, routes, current_raw)
        old_holds = _holds(conn,names[:2],names)
        staged_holds = _preflight_holds(conn,names)
        if max([*old_holds.values(),*staged_holds["routes"].values(),staged_holds["provider_until"]],default=0) > time.time():
            raise ActivationDeferred("held_proxy_or_preflight_provider")
        # No write lock or transaction is held during these five provider checks.
        try:
            checked = preflight(routes)
        except PreflightFailed as failure:
            _record_preflight_refusal(conn,failure,names)
            raise
        backup = _backup(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            old, new_ids, new_schedulers = _validate_current(conn, plan, routes, current_raw)
            holds = _holds(conn, names[:2], names)
            now, keep = time.time(), []
            for query_id in old:
                row = conn.execute("""SELECT COALESCE(d.revision,0),COALESCE(s.ebay_enabled,0)
                    FROM queries q LEFT JOIN search_dashboard d ON d.query_id=q.id
                    LEFT JOIN search_platforms s ON s.query_id=q.id WHERE q.id=?""", (query_id,)).fetchone()
                revision, ebay = row
                if query_id in plan["home_ids"]:
                    keep.append([query_id,revision,ebay])
                conn.execute("INSERT OR IGNORE INTO search_dashboard(query_id) VALUES(?)", (query_id,))
                conn.execute("UPDATE search_dashboard SET paused=?,revision=revision+1 WHERE query_id=?", (int(not ebay),query_id))
                if ebay:
                    conn.execute("UPDATE search_platforms SET vinted_enabled=0 WHERE query_id=?", (query_id,))
                    conn.execute("""UPDATE keyword_candidates SET revision=revision+1
                        WHERE query_id=? AND platform='ebay' AND status='pending' AND revision=?""", (query_id,revision))
                conn.execute("""UPDATE alert_outbox SET status='cancelled',error='Saved-search cohort replaced',
                    lease_token=NULL,leased_until=0 WHERE query_id=? AND platform='vinted' AND status='pending'
                    AND leased_until<=? AND telegram_message_id IS NULL AND substr(content,1,1)!='🏠'
                    AND NOT EXISTS(SELECT 1 FROM vinted_alert_details v WHERE v.item_id=alert_outbox.item_id
                        AND json_valid(v.payload) AND json_type(v.payload,'$.home_discovery')='object')""", (query_id,now))
                conn.execute("UPDATE keyword_candidates SET status='cancelled',reason='Saved-search cohort replaced' WHERE query_id=? AND platform='vinted' AND status='pending'", (query_id,))
            for query_id in new_ids:
                conn.execute("UPDATE search_dashboard SET paused=0,rebaseline=1,revision=revision+1 WHERE query_id=?", (query_id,))
                conn.execute("UPDATE vinted_keyword_variants SET primed=0 WHERE query_id=?", (query_id,))
            _store(conn, HOME_KEY, dict(version=1, keep=keep, exclude=new_ids))
            _store(conn, ASSIGNMENT_KEY, plan["routes"])
            _store(conn, HOLD_KEY, holds)
            if _active(conn) != sorted(new_schedulers) or _home_ids(conn) != plan["home_ids"]:
                raise ValueError("Post-activation scope check failed; all changes rolled back.")
            committed = dict(version=1, plan=plan, plan_sha=_sha(plan), preflight=checked,
                             route_identities=[_identity(r) for r in routes], applied_at=now, backup=backup)
            _store(conn, COMMIT_KEY, committed)
        return committed


def _load_plan(raw):
    if not isinstance(raw, str) or len(raw.encode()) > 50_000:
        raise ValueError("Activation plan is missing or oversized.")
    plan = json.loads(raw)
    keys = {"schema_version","batch_id","folder_id","batch_sha","old_ids","new_ids",
            "old_sha","new_sha","old_assignment","old_routes","routes","home_ids"}
    if (not isinstance(plan, dict) or set(plan) != keys
            or type(plan["schema_version"]) is not int or plan["schema_version"] != 1):
        raise ValueError("Unknown activation plan.")
    for key, count in (("old_ids",40),("new_ids",100)):
        ids = plan[key]
        if (not isinstance(ids,list) or len(ids) != count or len(set(ids)) != count
                or any(type(q) is not int or q <= 0 for q in ids)):
            raise ValueError("Invalid activation cohort membership.")
    if set(plan["old_ids"]) & set(plan["new_ids"]):
        raise ValueError("Activation cohorts must be separate.")
    return plan


def startup(*, environ=None):
    """Choose two or five routes safely before any child process starts."""
    environ = os.environ if environ is None else environ
    environ.pop(BLOCKED_ENV, None)
    try:
        with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn:
            saved = _parameter(conn, COMMIT_KEY)
    except sqlite3.Error:
        environ[BLOCKED_ENV] = "1"
        return {"state":"blocked", "reason_code":"cohort_state_unavailable"}
    if saved:
        try:
            committed = json.loads(saved)
            plan = _load_plan(_encoded(committed["plan"]))
            routes = _pending(environ.get(PENDING_ENV), plan)
            if (committed.get("version") != 1 or committed.get("plan_sha") != _sha(plan)
                    or [_identity(r) for r in routes] != committed["route_identities"]):
                raise ValueError("The committed route identities changed.")
        except (ValueError, TypeError, KeyError):
            environ[BLOCKED_ENV] = "1"
            return {"state":"blocked", "reason_code":"committed_credentials_unavailable"}
        environ[ENVIRONMENT_KEY] = environ[PENDING_ENV]
        return {"state":"committed", "searches":100, "routes":5}
    if not environ.get(PLAN_ENV):
        return {"state":"not_requested"}
    try:
        plan = _load_plan(environ[PLAN_ENV])
        _activate(plan, environ.get(PENDING_ENV), environ.get(ENVIRONMENT_KEY))
    except RefusalStorageFailed:
        environ[BLOCKED_ENV] = "1"
        return {"state":"blocked", "reason_code":"proxy_refusal_storage_failed"}
    except ActivationDeferred as exc:
        return {"state":"deferred", "reason_code":exc.reason_code}
    except (ValueError, TypeError, KeyError):
        # _activate owns its complete transaction; validation/storage failure
        # cannot leave the new cohort paired with the original two clients.
        return {"state":"deferred", "reason_code":"invalid_plan_or_credentials"}
    except (sqlite3.Error,OSError):
        return {"state":"deferred", "reason_code":"storage_unavailable"}
    environ[ENVIRONMENT_KEY] = environ[PENDING_ENV]
    return {"state":"activated", "searches":100, "routes":5}
