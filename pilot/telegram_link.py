"""Link a hosted buyer's private Telegram chat from the app or Telegram Web."""
import hashlib
import time
from urllib.parse import quote, urlencode

from flask import abort, flash, g, jsonify, redirect, render_template, request, url_for

from . import buyer_access, flow, telegram_poll
from .db import get_db, transaction
from .flow_worker import TelegramRetry, telegram


PAIR_COOKIE = "finder_telegram_pairing"


def pending_code(db, uid):
    code = request.cookies.get(PAIR_COOKIE, "")
    if len(code) != 32:
        return None
    row = db.execute("SELECT 1 FROM pilot_link_codes WHERE user_id=? AND code_hash=? AND expires>?",
                     (uid, hashlib.sha256(code.encode()).hexdigest(), int(time.time()))).fetchone()
    return code if row else None


def link_tag(code):
    # Tabs can recognise a replaced link without sending the one-time message in a URL.
    return hashlib.sha256(code.encode()).hexdigest()[:16] if code else None


def register(app, csrf):
    with app.app_context():
        get_db().execute("""CREATE TABLE IF NOT EXISTS private_chat_checks (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, chat_id INTEGER NOT NULL,
            started REAL NOT NULL, next_try REAL NOT NULL, message_id INTEGER)""")

    @app.post("/admin/buyers/<int:uid>/test-telegram", endpoint="admin_telegram_check")
    @app.post("/setup/telegram/test")
    def test_telegram_delivery(uid=None):
        requested_by_admin = uid is not None
        db, now = get_db(), time.time()
        if uid is None:
            uid = g.user["id"]
        if not 0 < uid < 2**63:
            abort(404)
        with transaction(db):
            row = db.execute("SELECT chat_id,username FROM pilot_chats JOIN users ON users.id=pilot_chats.user_id WHERE user_id=? AND chat_id>0",
                             (uid,)).fetchone()
            if not row or not buyer_access.active(db, uid):
                abort(403)
            chat = row["chat_id"]
            claim = db.execute("""INSERT INTO private_chat_checks VALUES(?,?,?,?,NULL)
                ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id,started=excluded.started,
                    next_try=excluded.next_try,message_id=NULL
                WHERE private_chat_checks.next_try<=? OR private_chat_checks.chat_id!=excluded.chat_id""",
                (uid, chat, now, now + 60, now))
        status = "A test was recently requested. Check the private chat before trying again."
        if claim.rowcount:
            message_id, next_try = None, now + 60
            try:
                result = telegram("sendMessage", {"chat_id":chat, "text":"Finder test alert. Your private Telegram chat is connected."})
                if (isinstance(result, dict) and type(result.get("message_id")) is int and result["message_id"] > 0
                        and isinstance(result.get("chat"), dict) and result["chat"].get("id") == chat):
                    message_id = result["message_id"]
            except TelegramRetry as retry:
                next_try = max(next_try, time.time() + retry.seconds)
            except ValueError:
                pass  # A timeout can follow delivery, so leave the receipt unconfirmed.
            db.execute("""UPDATE private_chat_checks SET message_id=?,next_try=?
                WHERE user_id=? AND chat_id=? AND started=?""", (message_id, next_try, uid, chat, now))
            status = "Telegram accepted the test alert." if message_id else "Telegram delivery is unconfirmed."
        if requested_by_admin:
            flash(f"{row['username']} · {status}", "team")
            return redirect(url_for("admin_dashboard"), code=303)
        return redirect(url_for("setup_telegram"), code=303)

    @app.route("/setup/telegram", methods=["GET", "POST"])
    def setup_telegram():
        db, uid = get_db(), g.user["id"]
        unavailable = flow.telegram_unavailable_reason(db)
        if request.method == "POST":
            destination = url_for("setup_telegram")
            response = redirect(destination, code=303)
            with transaction(db):
                if not buyer_access.active(db, uid):
                    abort(403)
                if not unavailable and not flow.telegram_linked(db, uid) and not pending_code(db, uid):
                    code = flow.issue_chat_code(db, uid)
                    response.set_cookie(PAIR_COOKIE, code, max_age=600, path=destination,
                                        secure=app.config["SESSION_COOKIE_SECURE"], httponly=True, samesite="Strict")
            return response

        linked = flow.telegram_linked(db, uid)
        code = None if linked else pending_code(db, uid)
        name = flow.tg_config("TELEGRAM_BOT_USERNAME").lstrip("@")
        app_url = web_url = None
        if code and not unavailable:
            app_url = f"https://t.me/{name}?" + urlencode({"start": code})
            deep_link = "tg://resolve?" + urlencode({"domain": name, "start": code})
            web_url = "https://web.telegram.org/k/#?tgaddr=" + quote(deep_link, safe="")
        listening = (not unavailable and flow.tg_config("TELEGRAM_MODE") == "polling"
                     and telegram_poll.polling_status(db) == "Listening for private Telegram updates.")
        check = db.execute("""SELECT t.message_id FROM private_chat_checks t JOIN pilot_chats c
                              ON c.user_id=t.user_id AND c.chat_id=t.chat_id WHERE t.user_id=?""", (uid,)).fetchone() if linked else None
        return render_template("telegram_link.html", username=g.user["username"], bot_name=name, check=check,
                               linked=linked, unavailable=unavailable, listening=listening, code=code,
                               app_url=app_url, web_url=web_url, tag=link_tag(code), csrf_token=csrf())

    @app.get("/setup/telegram/status")
    def telegram_link_status():
        db, uid = get_db(), g.user["id"]
        return jsonify(linked=flow.telegram_linked(db, uid), pending=link_tag(pending_code(db, uid)))
