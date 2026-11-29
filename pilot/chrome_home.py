"""Home alerts from a buyer's opted-in desktop Chrome tab."""

import hashlib
import re
import secrets
import time

from flask import g, jsonify, request

from . import flow
from .db import get_db, settings_for, transaction
from .home_watch import checked_item
from .manual_import import MAX_BODY, MAX_ITEMS

DEVICE_ENDPOINTS = {"chrome_home_watch", "chrome_home_items"}
ACCOUNT_PREFIX = "chrome-home:"
STALE_AFTER = 90
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
WATCH = """
    SELECT w.*,b.username FROM chrome_home_watches w
    JOIN chrome_buyer_links b ON b.user_id=w.user_id AND b.revision=w.revision
    JOIN pilot_chats c ON c.user_id=w.user_id AND c.chat_id=w.chat_id
    JOIN hosted_members m ON m.user_id=w.user_id AND m.paused=0
"""


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def active(conn, uid, account, chat_id, now):
    return bool(conn.execute(
        WATCH + """ WHERE w.user_id=? AND w.chat_id=? AND w.run_id=?
            AND w.expires>? AND w.last_seen>?""",
        (uid, chat_id, account.removeprefix(ACCOUNT_PREFIX), now, now - STALE_AFTER),
    ).fetchone())


def home_status(conn, uid, now):
    row = conn.execute(WATCH + " WHERE w.user_id=? AND w.expires>?", (uid, now)).fetchone()
    if not row:
        return None
    last_seen = row["last_seen"] or None
    if not row["run_id"]:
        message = "Start Home alerts from the extension on your Vinted Home tab."
    elif not last_seen or now - last_seen > STALE_AFTER:
        message = "Waiting for your visible Vinted Home tab in Chrome."
    elif flow.quiet(settings_for(conn, uid), now):
        message = "Paused during your quiet hours."
    else:
        message = "Chrome is watching your Vinted Home tab."
        delivery = conn.execute("""SELECT sent_at-created_at FROM pilot_alerts
            WHERE user_id=? AND account_ref=? AND origin='browser_home' AND delivery='sent' AND sent_at IS NOT NULL
            ORDER BY id DESC LIMIT 1""", (uid, ACCOUNT_PREFIX + row["run_id"])).fetchone()
        if delivery:
            message += f" The last match reached Telegram in {max(0, delivery[0]):.1f} seconds after Finder received it."
    return {"target_seconds": 1, "last_checked_at": last_seen, "message": message}


def register(app):
    get_db().execute("""CREATE TABLE IF NOT EXISTS chrome_home_watches(
        user_id INTEGER PRIMARY KEY REFERENCES chrome_buyer_links(user_id) ON DELETE CASCADE,
        revision TEXT NOT NULL, chat_id INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE,
        expires REAL NOT NULL, run_id TEXT, last_seen REAL)""")

    @app.post("/api/chrome/home/pair")
    def chrome_home_pair():
        conn, uid = get_db(), g.user["id"]
        token, now = secrets.token_urlsafe(32), time.time()
        with transaction(conn):
            link = conn.execute("""SELECT b.revision,b.username,c.chat_id FROM chrome_buyer_links b
                JOIN pilot_chats c USING(user_id) JOIN hosted_members m USING(user_id)
                WHERE b.user_id=? AND m.paused=0""", (uid,)).fetchone()
            if not link:
                return jsonify(error="Link Chrome and your private Telegram chat in Finder first."), 409
            if not flow.telegram_available(conn):
                return jsonify(error="Private Telegram delivery is unavailable."), 503
            conn.execute("""INSERT OR REPLACE INTO chrome_home_watches
                (user_id,revision,chat_id,token_hash,expires) VALUES(?,?,?,?,?)""",
                (uid, link["revision"], link["chat_id"], digest(token), now + 30 * 86400))
        return jsonify(token=token, vinted_username=link["username"], pilot_username=g.user["username"])

    @app.post("/connect/chrome/home/watch", endpoint="chrome_home_watch")
    @app.post("/connect/chrome/home/items", endpoint="chrome_home_items")
    def chrome_home_receive():
        request.max_content_length = MAX_BODY
        scheme, _, auth = request.headers.get("Authorization", "").partition(" ")
        body = request.get_json(silent=True)
        if scheme != "Bearer" or not TOKEN.fullmatch(auth) or not isinstance(body, dict):
            return jsonify(error="Pair this Chrome in Finder again."), 401
        conn, now = get_db(), time.time()
        with transaction(conn):
            row = conn.execute(WATCH + " WHERE w.token_hash=? AND w.expires>?", (digest(auth), now)).fetchone()
            username = body.get("username")
            if not row or not isinstance(username, str) or username.casefold() != row["username"].casefold():
                return jsonify(error="Pair the current buying profile in Chrome."), 401
            if request.endpoint == "chrome_home_watch":
                enabled = body.get("enabled")
                if type(enabled) is not bool:
                    return jsonify(error="Choose whether to watch Home."), 400
                if enabled:
                    run = secrets.token_hex(16)
                    conn.execute("UPDATE chrome_home_watches SET run_id=?,last_seen=NULL WHERE user_id=?",
                                 (run, row["user_id"]))
                    return jsonify(watch_id=run)
                if row["run_id"] and body.get("watch_id") == row["run_id"]:
                    conn.execute("UPDATE chrome_home_watches SET run_id=NULL WHERE user_id=?", (row["user_id"],))
                return jsonify(enabled=False)

            if not row["run_id"] or body.get("watch_id") != row["run_id"]:
                return jsonify(error="Start Home alerts from this Chrome tab."), 409
            items = body.get("items")
            if not isinstance(items, list) or len(items) > MAX_ITEMS:
                return jsonify(error="Send at most twelve visible listings."), 400
            if row["last_seen"] and now - row["last_seen"] < 0.4:
                return jsonify(error="Wait for the next Home check."), 429, {"Retry-After": "1"}
            uid = row["user_id"]
            prefs, accepted = settings_for(conn, uid), 0
            for raw in items:
                item = checked_item(raw, now)
                if item:
                    accepted += bool(flow.record_watched_home(conn, uid, row["run_id"], item, prefs, now))
            conn.execute("UPDATE chrome_home_watches SET last_seen=? WHERE user_id=?", (now, uid))
        return jsonify(accepted=accepted)

