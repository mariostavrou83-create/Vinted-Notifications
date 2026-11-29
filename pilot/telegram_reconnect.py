"""Connect or renew a buyer account from its verified private Telegram chat."""
import hashlib
import hmac
import io
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl
from zipfile import ZIP_DEFLATED, ZipFile

from flask import (
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from itsdangerous import BadData, URLSafeTimedSerializer

from . import buyer_access, connection, flow
from .db import get_db, transaction


def first_link_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="finder-first-private-chat",
                                  signer_kwargs={"digest_method": hashlib.sha256})


def chat_proof(uid, chat):
    key = current_app.secret_key
    return hmac.new(key.encode() if isinstance(key, str) else key, f"first:{uid}:{chat}".encode(), "sha256").hexdigest()


def first_link(uid, chat, *, revision=None):
    # The URL contains no Telegram ID or marketplace credential. A signed-in Finder buyer must redeem it.
    fields = [uid, chat_proof(uid, chat), secrets.token_urlsafe(16)]
    if revision:
        fields.append(revision)
    return first_link_signer().dumps(fields)


def first_link_owner(ticket):
    try:
        fields = first_link_signer().loads(ticket, max_age=connection.LINK_TTL)
        if not isinstance(fields, list) or len(fields) not in (3, 4):
            return None
        uid, proof, _ = fields[:3]
    except (BadData, TypeError, ValueError):
        return None
    if type(uid) is not int or not isinstance(proof, str):
        return None
    db = get_db()
    row = db.execute("""SELECT c.chat_id,b.username,b.revoke_pending,h.revision,
        chrome.username AS chrome_username,chrome.revision AS chrome_revision FROM pilot_chats c
        LEFT JOIN pilot_buyer_link b USING(user_id) LEFT JOIN account_health h USING(user_id)
        LEFT JOIN chrome_buyer_links chrome USING(user_id)
        WHERE c.user_id=?""", (uid,)).fetchone()
    if not row or not hmac.compare_digest(proof, chat_proof(uid, row["chat_id"])) or not buyer_access.active(db, uid):
        return None
    if len(fields) == 3:
        return (uid, row["chat_id"], None, None, False) if row["revision"] is None else None
    revision = fields[3]
    if not isinstance(revision, str):
        return None
    if revision.startswith("chrome:"):
        if row["revision"] is not None or revision != "chrome:" + (row["chrome_revision"] or ""):
            return None
        return uid, row["chat_id"], row["chrome_revision"], row["chrome_username"], True
    if row["revoke_pending"] or revision != row["revision"]:
        return None
    return uid, row["chat_id"], revision, row["username"], False


def chrome_origin():
    origin = connection.setting("FINDER_PUBLIC_URL").rstrip("/")
    return origin if origin and connection._origin(origin) == origin else None


def private_reply(conn, chat_id, *, welcome=False, expired_revision=None):
    origin = chrome_origin()
    response = {"method": "sendMessage", "chat_id": chat_id}
    row = conn.execute("""SELECT c.user_id,b.username,b.revoke_pending,h.expired,h.revision,
        chrome.username AS chrome_username,chrome.revision AS chrome_revision FROM pilot_chats c
        LEFT JOIN pilot_buyer_link b USING(user_id) LEFT JOIN account_health h USING(user_id)
        LEFT JOIN chrome_buyer_links chrome USING(user_id)
        WHERE c.chat_id=?""", (chat_id,)).fetchone()
    if expired_revision and (not row or row["revision"] != expired_revision or not row["expired"] or row["revoke_pending"]):
        return None
    if not row:
        return dict(response, text="Open Set up Finder and tap Link Telegram. Open this private chat from that page "
                    "and press Start, or copy the one-time message from Finder and send it here.")

    if not origin:
        if row["username"] and welcome and not row["expired"] and not row["revoke_pending"]:
            return dict(response, text=f"Your private Telegram chat is connected. Finder uses @{row['username']} for Home alerts and AutoBuy.")
        return dict(response, text="Your private Telegram chat is connected. Open Set up Finder and choose Vinted in step 2.")
    setup_button = {"text": "Open Vinted setup", "url": origin + "/setup/vinted"}
    if not connection.connection_available():
        if row["username"]:
            message = "Your private Telegram chat is connected. Vinted sign-in is unavailable in Finder. You can choose your Home filters now."
        else:
            action = "Reconnect Vinted" if row["chrome_username"] else "Connect Vinted"
            ticket = first_link(row["user_id"], chat_id, revision="chrome:" + (row["chrome_revision"] or ""))
            setup_button = {"text": action, "url": origin + "/connect/from-chat/" + ticket}
            if row["chrome_username"]:
                message = f"Tap {action} in desktop Chrome and use your Vinted account @{row['chrome_username']}."
            else:
                message = "Your private Telegram chat is connected. Tap Connect Vinted in desktop Chrome and sign in on Vinted."
    elif row["revoke_pending"]:
        message = "Finder is still removing your old Vinted connection. In Finder, open Connected accounts and choose Finish disconnecting."
    elif not row["username"]:
        message = ("Your private Telegram chat is connected. Tap Connect Vinted and use your own buying account. "
                   "Finder will show its Vinted username when you’re connected.")
        setup_button = {"text": "Connect Vinted", "url": origin + "/connect/from-chat/" + first_link(row["user_id"], chat_id)}
    else:
        if welcome and not row["expired"]:
            message = (f"Your private Telegram chat is connected. Finder uses @{row['username']} for Home alerts and AutoBuy. "
                       "If Vinted signs you out, tap Reconnect Vinted here.")
        else:
            message = (f"Tap Reconnect Vinted and sign in again as @{row['username']}. " +
                       ("Your Home alerts and AutoBuy are paused until you sign in again." if row["expired"] else "")).strip()
        ticket = first_link(row["user_id"], chat_id, revision=row["revision"])
        setup_button = {"text": "Reconnect Vinted", "url": origin + "/connect/from-chat/" + ticket}
    response["reply_markup"] = {"inline_keyboard": [[setup_button]]}
    return dict(response, text=message)


def signed_chat(init_data, token, now):
    if not token or not isinstance(init_data, str) or not 1 <= len(init_data) <= 8192:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=24)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            return None
        receipt = fields.pop("hash")
        if not re.fullmatch("[0-9a-f]{64}", receipt):
            return None
        if any(not re.fullmatch("[a-z_]+", key) or "\n" in val or "\r" in val for key, val in fields.items()):
            return None
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        signed = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        if not hmac.compare_digest(receipt, hmac.new(secret, signed.encode(), hashlib.sha256).hexdigest()):
            return None
        if not 0 <= now - int(fields["auth_date"]) < connection.LINK_TTL:
            return None
        uid = json.loads(fields["user"])["id"]
        if type(uid) is not int or not 0 < uid < 2**63 or fields.get("chat_type", "private") not in {"private", "sender"}:
            return None
        return uid, receipt
    except (KeyError, ValueError, TypeError):
        return None


def register(app):
    get_db().executescript("""
        CREATE TABLE IF NOT EXISTS telegram_reconnect_uses(
            receipt TEXT PRIMARY KEY, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS chrome_buyer_links(
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            username TEXT NOT NULL, revision TEXT NOT NULL);
    """)

    @app.get("/connect/from-chat/<ticket>")
    def open_first_chat_link(ticket):
        if len(ticket) > 512 or not first_link_owner(ticket):
            return render_template("telegram_first.html", state="expired"), 410
        session["first_chat_link"] = ticket
        return redirect(url_for("first_chat_connection") if g.user else url_for("login"), code=303)

    @app.route("/connect/from-chat", methods=["GET", "POST"])
    def first_chat_connection():
        ticket = session.get("first_chat_link", "")
        owner = first_link_owner(ticket) if ticket else None
        if owner is None:
            return render_template("telegram_first.html", state="expired"), 410
        uid, chat, revision, vinted_username, chrome = owner
        csrf = session.get("csrf_token")
        if g.user["id"] != uid:
            if request.method == "POST" and request.form.get("action") == "switch":
                session.clear()
                session["first_chat_link"] = ticket
                return redirect(url_for("login"), code=303)
            return render_template("telegram_first.html", state="wrong", username=g.user["username"], csrf=csrf), 403
        page = {"username": g.user["username"], "vinted_username": vinted_username, "csrf": csrf}
        receipt = hashlib.sha256(ticket.encode()).hexdigest()
        if chrome:
            if request.method != "GET":
                return jsonify(error="Open the Finder extension on this page to connect in Chrome."), 405
            return render_template("telegram_first.html", state="chrome", receipt=receipt, **page)
        if not connection.connection_available():
            return render_template("telegram_first.html", state="unavailable"), 503
        if request.method == "GET":
            return render_template("telegram_first.html", state="ready", **page)
        result = current_app.make_response(connection.start_authorization(
            uid, vinted_username or "", revision is not None, telegram_chat=chat, receipt=receipt, expected_revision=revision))
        if result.status_code != 200:
            state = "ready" if result.status_code == 502 else "failed"
            return render_template("telegram_first.html", state=state, detail=result.get_json()["error"], **page), result.status_code
        session.pop("first_chat_link", None)
        return redirect(result.get_json()["authorization_url"], code=303)

    @app.get("/connect/chrome/download")
    def chrome_download():
        origin = chrome_origin()
        if not origin:
            return jsonify(error="Chrome setup is unavailable."), 503
        directory = Path(__file__).with_name("chrome_extension")
        archive = io.BytesIO()
        with ZipFile(archive, "w", ZIP_DEFLATED) as packaged:
            packaged.writestr("finder-site.json", json.dumps({"origin": origin}))
            manifest = json.loads((directory / "manifest.json").read_text())
            manifest["optional_host_permissions"] = [
                origin + "/*", "https://www.vinted.co.uk/*", "https://vinted.co.uk/*"
            ]
            packaged.writestr("manifest.json", json.dumps(manifest))
            for name in ("popup.html", "popup.js", "home-popup.js", "home-worker.js"):
                packaged.write(directory / name, name)
            for name in ("profile.js", "capture.js", "home-observer.js", "home-watcher.js"):
                packaged.write(directory.parent / "extension" / name, name)
        archive.seek(0)
        return send_file(archive, mimetype="application/zip", as_attachment=True,
                         download_name="finder-vinted-chrome.zip")

    @app.post("/connect/chrome/finish")
    def chrome_finish():
        request.max_content_length = 2048
        data = request.get_json(silent=True)
        ticket = session.get("first_chat_link", "")
        name = data.get("username") if isinstance(data, dict) else None
        receipt = data.get("receipt") if isinstance(data, dict) else None
        if not isinstance(name, str) or not connection.USERNAME.fullmatch(name):
            return jsonify(error="Open your own account menu on Vinted before connecting."), 400
        if not ticket or not isinstance(receipt, str) or receipt != hashlib.sha256(ticket.encode()).hexdigest():
            return jsonify(error="Open a fresh connection link from your private Finder chat."), 410
        db = get_db()
        with transaction(db):
            owner = first_link_owner(ticket)
            if not owner or owner[0] != g.user["id"] or not owner[4]:
                return jsonify(error="This private link has expired or belongs to another Finder account."), 403
            expected = owner[3]
            if expected and expected.casefold() != name.casefold():
                return jsonify(error=f"Sign in to Vinted again as @{expected}."), 409
            db.execute("""INSERT INTO chrome_buyer_links(user_id,username,revision) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, revision=excluded.revision""",
                (owner[0], name, secrets.token_hex(20)))
        session.pop("first_chat_link", None)
        return jsonify(username=name)

    @app.get("/connect/telegram")
    def telegram_reconnect_page():
        return render_template("telegram_reconnect.html", outcome=None)

    @app.post("/connect/telegram/start")
    def telegram_reconnect_start():
        if not request.is_json or (request.content_length or 0) > 16000:
            return jsonify(error="Open Reconnect Vinted in your private chat."), 400
        data = request.get_json(silent=True)
        proof = signed_chat(data.get("init_data") if isinstance(data, dict) else None,
                            flow.tg_config("TELEGRAM_BOT_TOKEN"), time.time())
        if not proof:
            return jsonify(error="Reopen Reconnect Vinted in your private Finder chat."), 403
        chat, receipt = proof
        owner = get_db().execute("SELECT user_id FROM pilot_chats WHERE chat_id=?", (chat,)).fetchone()
        if not owner:
            return jsonify(error="Link your private Telegram chat in Finder first."), 403
        if not buyer_access.active(get_db(), owner[0]):
            return jsonify(error=buyer_access.paused_message()), 403
        return connection.start_authorization(owner[0], "", True, telegram_chat=chat, receipt=receipt)


def notify(conn, now):
    if not connection.connection_available() or not flow.tg_config("TELEGRAM_BOT_TOKEN"):
        return False
    with transaction(conn):
        row = conn.execute("""SELECT h.user_id,h.revision,c.chat_id FROM account_health h
            JOIN pilot_buyer_link b USING(user_id) JOIN pilot_chats c USING(user_id) JOIN hosted_members m USING(user_id)
            WHERE m.paused=0 AND b.revoke_pending=0 AND h.expired=1 AND h.notice_after BETWEEN 0 AND ?
            ORDER BY h.notice_after,h.user_id LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE account_health SET notice_after=? WHERE user_id=?", (now + 300, row["user_id"]))
    from .flow_worker import TelegramRetry, private_message_id, telegram
    reply = private_reply(conn, row["chat_id"], expired_revision=row["revision"])
    if not reply or "reply_markup" not in reply or not buyer_access.active(conn, row["user_id"]):
        return True
    reply.pop("method")
    try:
        receipt = telegram("sendMessage", reply)
    except TelegramRetry as retry:
        conn.execute("""UPDATE account_health SET notice_after=max(notice_after,?)
            WHERE user_id=? AND revision=? AND expired=1 AND notice_after>=0""",
            (time.time() + retry.seconds, row["user_id"], row["revision"]))
        return True
    if private_message_id(receipt, row["chat_id"]) is not None:
        conn.execute("""UPDATE account_health SET notice_after=-1 WHERE user_id=? AND revision=? AND expired=1
            AND EXISTS (SELECT 1 FROM pilot_chats WHERE user_id=account_health.user_id AND chat_id=?)""",
            (row["user_id"], row["revision"], row["chat_id"]))
    return True
