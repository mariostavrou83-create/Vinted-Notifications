"""Single-owner dashboard. Every search/photo route requires authentication."""

import hashlib
import io
import json
import os
import secrets
import threading
import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

import dashboard_store as store
import db
from vinted_budget import tap_shipping_maximum
import ebay_privacy
import vinted_home_activity as home_activity
import ebay_store
import resource_controls
import search_settings
import vinted_pickup_policy


def auth_row():
    with closing(search_settings.connection()) as conn:
        return dict(conn.execute("SELECT * FROM dashboard_auth WHERE id=1").fetchone())


def initialize_auth():
    with closing(search_settings.connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM dashboard_auth WHERE id=1").fetchone():
            code = secrets.token_urlsafe(24)
            path = Path(db.DB_PATH).resolve().parent / "dashboard-setup-code.txt"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(code + "\n")
            conn.execute(
                "INSERT INTO dashboard_auth(id,setup_hash,session_key) VALUES (1,?,?)",
                (hashlib.sha256(code.encode()).hexdigest(), secrets.token_hex(32)),
            )


def create_app(test_config=None):
    initialize_auth()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=auth_row()["session_key"],
        MAX_CONTENT_LENGTH=65 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=100_000,
        MAX_FORM_PARTS=50,
        SESSION_COOKIE_NAME="msj_session",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    )
    if test_config:
        app.config.update(test_config)
    asset_version = (
        os.environ.get("RAILWAY_GIT_COMMIT_SHA")
        or hashlib.sha256(
            b"".join(
                path.read_bytes()
                for path in sorted(Path(app.static_folder).glob("msj*"))
                if path.is_file()
            )
        ).hexdigest()[:16]
    )
    import supabase_backend

    hosted_auth = supabase_backend.install_dashboard(app, lambda: db.DB_PATH)

    @app.before_request
    def protect():
        if request.endpoint in {"home_companion_pair", "home_companion_events"}:
            # These write-only endpoints require their own owner-issued capability in their handler.
            request.max_content_length = 65536
            return None
        if request.endpoint == "research_feed":
            from research_trial_bridge import worker_authorized

            if not worker_authorized():
                abort(401)
            return None
        if request.endpoint == "static":
            return None
        if request.endpoint in {"search_review_apply", "search_draft_import"}:
            request.max_content_length = 600_000
            request.max_form_memory_size = 600_000
        # This single callback uses eBay's cryptographic signature instead of
        # an owner cookie/CSRF form. All dashboard routes stay protected.
        if request.endpoint == "ebay_account_deletion":
            return None
        from finder_connections import SERVICE_TARGETS
        destination = request.args.get("reconnect") if request.endpoint == "connections" and request.method == "GET" else None
        reconnect_api = (request.endpoint or "").startswith(
            "vinted_reconnect."
        ) and request.endpoint != "vinted_reconnect.page"
        if reconnect_api:
            request.max_content_length = 8192
            # Consume the bounded body before parsing a chunked form.
            if request.method == "POST" and len(request.get_data(cache=True)) >= 8192:
                return {
                    "state": "stopped",
                    "message": "This private browser input is too large.",
                }, 413
        if reconnect_api and request.content_length and request.content_length > 8192:
            return {
                "state": "stopped",
                "message": "This private browser input is too large.",
            }, 413
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST" and not secrets.compare_digest(
            session["csrf"], request.form.get("csrf", "")
        ):
            abort(400, "This form expired. Reload the page and try again.")
        # CSRF-protected local logout must work even when hosted Auth is down.
        public = ("login", "setup", "static", "health", "supabase.login", "logout")
        if hosted_auth and request.endpoint not in public:
            if not hosted_auth.is_authenticated():
                if hosted_auth.temporarily_unavailable():
                    requires_sign_in = bool(
                        (hosted_auth.auth_failure() or {}).get("requires_sign_in")
                    )
                    message = (
                        "The dashboard could not confirm its refresh after two interrupted exchanges. Sign in again to restore access. Your searches and buying settings were kept."
                        if requires_sign_in
                        else "Your dashboard login is saved. Its connection check is temporarily unavailable. Try again shortly."
                    )
                    if reconnect_api:
                        return (
                            {"state": "waiting", "message": message},
                            503,
                            {"Retry-After": "3"},
                        )
                    return (
                        render_template(
                            "msj_session_retry.html",
                            requires_sign_in=requires_sign_in,
                            login_path=url_for(hosted_auth.login_endpoint),
                            retry_path=(
                                url_for("connections", reconnect=destination) if destination in SERVICE_TARGETS else
                                url_for(request.endpoint, **(request.view_args or {}))
                                if request.method == "GET" and request.endpoint
                                else url_for("dashboard")
                            ),
                            message=message,
                        ),
                        503,
                        {"Retry-After": "3"},
                    )
                if reconnect_api:
                    reconnect.cancel_current()
                    return {
                        "state": "stopped",
                        "message": "Sign into your private dashboard again before reconnecting.",
                    }, 401
                if destination in SERVICE_TARGETS:
                    session["after_login_connection"] = destination
                return redirect(url_for(hosted_auth.login_endpoint))
            return None
        if request.endpoint not in public and not session.get("owner"):
            if reconnect_api:
                reconnect.cancel_current()
                return {
                    "state": "stopped",
                    "message": "Sign into your private dashboard before reconnecting.",
                }, 401
            if destination in SERVICE_TARGETS:
                session["after_login_connection"] = destination
            return redirect(url_for("login"))
        if request.endpoint not in public and not auth_row()["password_hash"]:
            session.clear()
            return redirect(url_for("setup"))

    from vinted_reconnect_routes import install_reconnect

    reconnect = install_reconnect(app)

    from vinted_offer_routes import install as install_offers

    install_offers(app)

    from vinted_order_message_routes import install as install_order_messages

    install_order_messages(app)

    @app.after_request
    def headers(response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' blob: https://*.vinted.net https://vinted.net https://i.ebayimg.com; style-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                "Strict-Transport-Security": "max-age=31536000",
            }
        )
        # Only versioned public assets may be shared-cached. Dashboard HTML,
        # account responses and private images keep the no-store policy.
        if request.endpoint == "static" and request.args.get("v") == asset_version:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    @app.context_processor
    def common():
        return {
            "csrf": session.get("csrf"),
            "autobuy_shipping_maximum": tap_shipping_maximum(),
            "loads": json.loads,
            "money": lambda cents: "" if cents is None else f"{cents/100:.2f}",
            "supabase_enabled": hosted_auth is not None,
            "asset_version": asset_version,
        }

    def count_attempt():
        # A persistent global limit cannot be bypassed by changing IPs/cookies or restarting.
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT attempts,window_start FROM dashboard_auth WHERE id=1"
            ).fetchone()
            now = time.time()
            attempts, start = row
            if now - start > 900:
                attempts, start = 0, now
            if attempts >= 15:
                abort(429, "Too many sign-in attempts. Please try again in 15 minutes.")
            conn.execute(
                "UPDATE dashboard_auth SET attempts=?,window_start=? WHERE id=1",
                (attempts + 1, start),
            )

    def signed_in():
        from finder_connections import SERVICE_TARGETS
        selected = session.get("after_login_connection")
        session.clear()
        session["owner"] = True
        session["csrf"] = secrets.token_urlsafe(32)
        session.permanent = True
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE dashboard_auth SET attempts=0,window_start=0 WHERE id=1"
            )
        return redirect(url_for("connections", reconnect=selected) if selected in SERVICE_TARGETS else url_for("dashboard"))

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if hosted_auth:
            return redirect(url_for(hosted_auth.login_endpoint))
        if auth_row()["password_hash"]:
            return redirect(url_for("login"))
        if request.method == "POST":
            count_attempt()
            code = hashlib.sha256(
                request.form.get("code", "").strip().encode()
            ).hexdigest()
            password = request.form.get("password", "")
            if not secrets.compare_digest(auth_row()["setup_hash"], code):
                flash("The setup code is incorrect.", "error")
            elif not 12 <= len(password) <= 128 or password != request.form.get(
                "confirm"
            ):
                flash(
                    "Use 12–128 characters and enter the same password twice.", "error"
                )
            else:
                with closing(search_settings.connection()) as conn, conn:
                    updated = conn.execute(
                        """UPDATE dashboard_auth SET password_hash=?,setup_hash=''
                        WHERE id=1 AND password_hash IS NULL""",
                        (generate_password_hash(password),),
                    ).rowcount
                if not updated:
                    return redirect(url_for("login"))
                (Path(db.DB_PATH).resolve().parent / "dashboard-setup-code.txt").unlink(
                    missing_ok=True
                )
                return signed_in()
        return render_template("msj_auth.html", setup=True)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if hosted_auth:
            return redirect(url_for(hosted_auth.login_endpoint))
        if not auth_row()["password_hash"]:
            return redirect(url_for("setup"))
        if request.method == "POST":
            count_attempt()
            password = request.form.get("password", "")
            if len(password) <= 128 and check_password_hash(
                auth_row()["password_hash"], password
            ):
                return signed_in()
            flash("Incorrect password. Please try again.", "error")
        return render_template("msj_auth.html", setup=False)

    @app.post("/logout")
    def logout():
        reconnect.cancel_current()
        if hosted_auth:
            hosted_auth.logout()
        session.clear()
        return redirect(url_for("login"))

    @app.route(ebay_privacy.PATH, methods=["GET", "POST"])
    def ebay_account_deletion():
        try:
            if request.method == "GET":
                return {
                    "challengeResponse": ebay_privacy.challenge(
                        request.args.get("challenge_code", "")
                    )
                }
            if not request.is_json:
                abort(415)
            if request.content_length is not None and request.content_length > 16384:
                abort(413)
            body = request.stream.read(16385)
            if len(body) > 16384:
                abort(413)
            payload = ebay_privacy.verify(
                body, request.headers.get("X-EBAY-SIGNATURE", "")
            )
            ebay_privacy.process(payload)
            return "", 204
        except ValueError as exc:
            known = {
                "missing_signature",
                "unsupported_key_id",
                "unsupported_algorithm",
                "digest_mismatch",
                "signature_mismatch",
            }
            reason = str(exc) if str(exc) in known else "malformed_notification"
            app.logger.warning("eBay notification rejected: %s", reason)
            return {"error": "Invalid eBay notification or signature"}, 412
        except ebay_privacy.VerificationUnavailable:
            return {"error": "eBay verification temporarily unavailable"}, 503

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/operations.json")
    def operations_audit():
        import runtime_audit

        return runtime_audit.snapshot()

    @app.get("/search-match-audit.json")
    def search_match_audit_export():
        import search_match_audit

        return (
            {
                "summary": search_match_audit.summary(),
                "matches": search_match_audit.export_rows(),
                "method": "Observed marketplace matches; one notification per listing. Unobserved matches are unknown.",
            },
            200,
            {
                "Cache-Control": "no-store",
                "Content-Disposition": "attachment; filename=search-match-audit.json",
            },
        )

    @app.get("/search-review/photos")
    def search_photo_review():
        from flask import render_template_string
        page = max(0, request.args.get("page", 0, type=int))
        rows = [row for row in store.list_searches(False) if row.get("reference_id")]
        rows.sort(key=lambda row: row["id"])
        selected = [{"id": row["id"], "name": row["query_name"],
                     "photos": store.reference_photos(row["id"])} for row in rows[page*12:(page+1)*12]]
        return render_template_string('''<!doctype html><title>Reference photo review</title>
        
        <h1>Reference photo review</h1><p><a href="/search-review/buying-guides">Import buying guides</a></p><p>Page {{page+1}} · {{total}} searches with examples</p>
        {% for row in rows %}<section><h2>#{{row.id}} · {{row.name}}</h2>
        <table><tr>{% for photo in row.photos %}<td><img width="110" height="125" src="/reference/{{photo.media_id}}" alt="Search {{row.id}} photo {{photo.position+1}}"><br>{{photo.position+1}}</td>{% endfor %}</tr></table></section>{% endfor %}
        <a href="?page={{page+1}}">Next page</a>''', rows=selected, page=page, total=len(rows))

    @app.get("/buying-guides")
    def buying_guides():
        from contextlib import closing
        from search_settings import connection

        term = request.args.get("q", "").strip()[:100]
        page = min(10000, max(1, request.args.get("page", 1, type=int)))
        with closing(connection()) as conn:
            rows = conn.execute("""SELECT q.id, vg.display_name name, vg.guidance,
                COALESCE(d.reference_id,vg.reference_id) ref
                FROM finder_buy_guides vg JOIN queries q ON q.id=vg.query_id
                LEFT JOIN search_dashboard d ON d.query_id=q.id
                WHERE COALESCE(d.paused,0)=0 AND COALESCE(d.archived,0)=0
                AND (instr(lower(vg.display_name),lower(?))>0 OR CAST(q.id AS TEXT)=?)
                ORDER BY q.id DESC LIMIT 13 OFFSET ?""", (term,term.lstrip("#"),(page-1)*12)).fetchall()
        return render_template("msj_buying_guides.html",term=term,page=page,rows=rows[:12],has_next=len(rows)>12)

    @app.route("/search-review/buying-guides", methods=["GET", "POST"])
    def import_buying_guides():
        import zipfile
        from flask import render_template_string
        from finder_buy_guides import save_pack

        if request.method == "POST":
            upload = request.files.get("guides")
            if not upload:
                return "Choose a buying guide pack.", 400
            try:
                count = save_pack(upload.stream)
            except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
                return "Could not import the guide pack: " + str(exc)[:130], 400, {"Content-Type": "text/plain"}
            return render_template_string("<h1>Buying guides saved</h1><p>{{count}} active search guides updated.</p><a href='/finds'>Recent Finds</a>", count=count)
        return render_template_string("""<h1>Import buying guides</h1>
          <p>Choose the comparison photos and buying limits prepared for your active searches.</p>
          <form method="post" enctype="multipart/form-data"><input name="csrf" type="hidden" value="{{csrf}}">
          <label>Buying guides ZIP <input type="file" name="guides" accept=".zip" required></label>
          <button>Save buying guides</button></form>""", csrf=session.get("csrf"))

    @app.route("/search-review/apply", methods=["GET", "POST"])
    def search_review_apply():
        if request.method == "POST":
            import json
            from search_review_release import apply_once
            try:
                manifest = json.loads(request.form.get("manifest", ""))
                if isinstance(manifest, dict) and manifest.get("id") == "msj-search-quality-20261101-v1":
                    from search_quality_review import apply_once as apply_quality
                    result = apply_quality(manifest)
                else:
                    result = apply_once(manifest_data=manifest)
            except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                return {"error": str(exc)}, 409
            return {"result": result}, 200, {"Cache-Control": "no-store"}
        from flask import render_template_string
        return render_template_string('''<!doctype html><title>Private search repair</title>
        <h1>Apply reviewed search repair</h1><p>Exact expected settings are checked before any change. A backup is saved first.</p>
        <form method="post"><input type="hidden" name="csrf" value="{{csrf}}">
        <label>Reviewed changes<textarea name="manifest" rows="20" cols="100" required></textarea></label>
        <button>Apply reviewed changes</button></form>''', csrf=session.get("csrf"))

    @app.route("/search-review/drafts", methods=["GET", "POST"])
    def search_draft_import():
        import sqlite3
        from search_draft_import import apply

        if request.method == "POST":
            raw = request.form.get("manifest", "")
            try:
                result = apply(raw)
            except ValueError as exc:
                return render_template("msj_search_drafts.html", error=str(exc), manifest=raw), 409
            except sqlite3.OperationalError:
                return render_template("msj_search_drafts.html", error="The database is busy. Try saving the same collection again.", manifest=raw), 503
            return render_template("msj_search_drafts.html", result=result)
        return render_template("msj_search_drafts.html")

    @app.get("/search-history")
    def search_history_page():
        import sqlite3
        from search_history import export_csv, report

        start, end = request.args.get("start", ""), request.args.get("end", "")
        data, error = None, ""
        if start or end:
            try:
                data = report(Path(db.DB_PATH), start, end)
            except (ValueError, TypeError, OverflowError, OSError, sqlite3.Error):
                error = ("Choose up to 31 days with a compatible backup within the dates "
                         "and another after them for the send history.")
        if data and request.args.get("format") == "csv":
            return send_file(io.BytesIO(export_csv(data)), mimetype="text/csv",
                             download_name=f"Vinted-{data['start']}-to-{data['end']}.csv",
                             as_attachment=True)
        return render_template("msj_search_history.html", report=data, error=error,
                               start=start, end=end), 400 if error else 200

    @app.get("/search-review.json")
    def search_review_export():
        from search_review_export import bounded_view, collect

        section = request.args.get("section")
        if section:
            try:
                data = bounded_view(Path(db.DB_PATH), section,
                    offset=int(request.args.get("offset", 0)),
                    limit=int(request.args.get("limit", 100)),
                    backup=request.args.get("backup"))
            except (ValueError, TypeError):
                abort(400)
            return data, 200, {"Cache-Control": "no-store"}

        return (
            collect(Path(db.DB_PATH)),
            200,
            {
                "Cache-Control": "no-store",
                "Content-Disposition": ("inline" if request.args.get("view") == "inline" else "attachment; filename=search-review.json"),
            },
        )

    @app.get("/")
    def dashboard():
        import alert_controls

        archived = request.args.get("view") == "archive"
        rows = store.list_searches(archived)
        folder = request.args.get("folder", "")
        if folder == "unfiled":
            rows = [row for row in rows if row["folder_id"] is None]
        elif folder.isdigit():
            rows = [row for row in rows if str(row["folder_id"]) == folder]
        now = time.time()
        ebay_connection = ebay_store.connection_summary()
        for row in rows:
            age = now - (row["last_success"] or 0)
            row["status"] = (
                "Archived"
                if archived
                else (
                    "Paused"
                    if row["paused"]
                    else (
                        "Checking"
                        if row["last_success"] and age < 90 and not row["failures"]
                        else "Waiting" if not row["last_success"] else "Retrying"
                    )
                )
            )
            eh = row["ebay_health"]
            row["ebay_status"] = (
                "Off"
                if not row["ebay_enabled"]
                else (
                    "Paused"
                    if row["paused"] or archived
                    else (
                        "Setup needed"
                        if ebay_connection["missing"]
                        else (
                            "Retrying"
                            if eh.get("error")
                            else (
                                "Waiting"
                                if not eh.get("last_success")
                                else (
                                    "Checking"
                                    if now - eh["last_success"]
                                    < max(90, ebay_connection["interval"] * 2)
                                    else "Delayed"
                                )
                            )
                        )
                    )
                )
            )
            if (
                row["ebay_enabled"]
                and not row["paused"]
                and not archived
                and row["id"] not in ebay_connection["live_ids"]
            ):
                row["ebay_status"] = "Standby"
            row["ebay_ago"] = (
                "Not checked yet"
                if not eh.get("last_success")
                else f"Checked {max(0,int(now-eh['last_success']))}s ago"
            )
            row["ago"] = (
                "Not checked yet"
                if not row["last_success"]
                else (
                    "Checked just now" if age < 60 else f"Checked {int(age/60)} min ago"
                )
            )
        return render_template(
            "msj_dashboard.html",
            home_marker=home_marker_value() if not archived else "",
            home_panel=home_activity.panel() if not archived else None,
            match_audit=__import__("search_match_audit").summary(),
            rows=rows,
            archived=archived,
            resources=resource_controls.summary() if not archived else None,
            listing_alerts={scope: alert_controls.state(scope) for scope in ("home", "search")} if not archived else None,
            folders=store.list_folders(),
            folder=folder,
            ebay_connection=ebay_connection,
        )

    @app.post("/alerts")
    def control_listing_alerts():
        from alert_controls import COMMANDS, set_paused

        command = COMMANDS.get(request.form.get("command"))
        if command is None:
            abort(400, "Choose an alert control.")
        scope, paused, _ = command
        set_paused(scope, paused)
        return redirect(url_for("dashboard", _anchor="telegram-alerts"), code=303)

    @app.route("/search/new", methods=["GET", "POST"])
    @app.route("/search/<int:query_id>", methods=["GET", "POST"])
    def edit(query_id=None):
        original = (
            search_settings.get_search(query_id) if query_id is not None else None
        )
        if query_id is not None and original is None:
            abort(404)
        row = (
            dict(original)
            if original
            else {
                "id": None,
                "query_name": "",
                "query": "",
                "reminder": "",
                "exclusions": [],
                "vinted_keywords": [],
                "vinted_variants": [],
                "reference_id": None,
                "revision": 0,
                "max_buy": None,
                "resale_low": None,
                "resale_high": None,
                "vinted_max_total": None,
                "vinted_postage_estimate": 220,
                "must_have": "",
                "folder_id": None,
            }
        )
        if not original:
            row.update(ebay_store.platform_details(None))
            row["shared_alert_version"] = 1
            row["shared_keywords"] = []
        prices = {
            key: "" if row[key] is None else f"{row[key]/100:.2f}"
            for key in (
                "max_buy",
                "resale_low",
                "resale_high",
                "vinted_max_total",
                "vinted_postage_estimate",
            )
        }
        if request.method == "POST":
            try:
                uploads = [
                    file for file in request.files.getlist("photo") if file.filename
                ]
                if len(uploads) > store.MAX_REFERENCE_PHOTOS:
                    raise ValueError("Choose up to eight example photos in total.")
                photos = [store.normalize_photo(file.stream) for file in uploads]
                store.save_search(query_id, request.form, photos=photos)
                flash("Search saved. Changes apply automatically.", "success")
                return redirect(url_for("dashboard"))
            except ValueError as exc:
                flash(str(exc), "error")
                for key in (
                    "query_name",
                    "query",
                    "reminder",
                    "revision",
                    "must_have",
                    "folder_id",
                ):
                    row[key] = request.form.get(key, "")
                row["exclusions"] = request.form.get("exclusions", "").splitlines()
                row["vinted_keywords"] = [request.form.get("vinted_keywords", "")]
                if row.get("shared_alert_version") == 1:
                    row["shared_keywords"] = [request.form.get("shared_keywords", "")]
                prices = {key: request.form.get(key, "") for key in prices}
                row["platform_mode"] = request.form.get(
                    "platform_mode", row["platform_mode"]
                )
                for key in (
                    "keywords",
                    "category",
                    "buying",
                    "condition",
                    "filter_mode",
                    "search_url",
                ):
                    row["ebay"][key] = request.form.get("ebay_" + key, row["ebay"][key])
                for key in ("min_price", "max_price"):
                    row["ebay"][key + "_input"] = request.form.get("ebay_" + key, "")
                for key in ("uk_only", "include_shipping"):
                    row["ebay"][key] = request.form.get("ebay_" + key) == "yes"
        from ebay_search_link import describe, parse_link

        imported_summary = []
        if row["ebay"].get("filter_mode") == "url":
            try:
                imported_summary = describe(parse_link(row["ebay"]["search_url"]))
            except ValueError:
                imported_summary = [
                    "This link could not be imported. Check the filters before saving."
                ]
        return render_template(
            "msj_edit.html",
            imported_summary=imported_summary,
            row=row,
            prices=prices,
            folders=store.list_folders(),
            reference_photos=store.reference_photos(query_id),
            ebay_connection=ebay_store.connection_summary(),
        )

    @app.post("/ebay/import-search")
    def import_ebay_search():
        from ebay_browse_link import import_link
        from ebay_search_link import describe, shared_keyword_query

        try:
            shared = request.form.get("shared_alert_version") == "1"
            keywords = None
            if shared:
                from vinted_keywords import parse

                keywords = shared_keyword_query(
                    parse(request.form.get("shared_keywords", ""))
                )
            config = import_link(
                request.form.get("search_url", ""),
                keywords=keywords,
                ignore_prices=shared,
            )
            summary = describe(config)
            if shared:
                summary = [
                    (
                        "Price: your dashboard complete budget applies when saved."
                        if line.startswith("Item price: ")
                        else line
                    )
                    for line in summary
                ]
            return {
                "summary": summary,
                "search_url": config["search_url"],
                "message": "Filters read successfully. Category links are converted automatically. Save search to apply them. Preview uses no eBay API calls.",
            }
        except ValueError as exc:
            return {"error": str(exc)}, 400

    @app.post("/search/<int:query_id>/check-ebay")
    def check_saved_ebay_search(query_id):
        from ebay_connections import check_saved_search

        row = search_settings.get_search(query_id)
        if not row:
            abort(404)
        try:
            return check_saved_search(row)
        except ValueError as exc:
            return {"error": str(exc)}, 400

    @app.post("/search/<int:query_id>/preview-ebay")
    def preview_ebay_layout(query_id):
        import asyncio

        from telegram.error import TelegramError

        import ebay_alerts

        try:
            phone_mode = request.form.get("preview_mode")
            if phone_mode in (
                "rich_first",
                "native_then_rich",
                "native_album",
                "working_photo",
            ):
                message = asyncio.run(
                    ebay_alerts.preview(query_id, phone_mode=phone_mode)
                )
            else:
                message = asyncio.run(ebay_alerts.preview(query_id))
            flash(message, "success")
        except ValueError as exc:
            flash(str(exc), "error")
        except TelegramError:
            flash(
                "Telegram could not confirm this preview. Check your bot before retrying.",
                "error",
            )
        return redirect(url_for("edit", query_id=query_id, platform="ebay"))

    @app.get("/connections/payment-window")
    def payment_window():
        import vinted_autobuy
        return render_template("msj_payment_window.html", autobuy_msj=vinted_autobuy.selected())

    @app.get("/connections/payment-window/status")
    def payment_window_status():
        from vinted_payment_watch import browser_checkout
        return {"checkout": browser_checkout(time.time())}

    @app.get("/connections/vinted-cookie-helper.zip")
    def vinted_cookie_helper_download():
        # Package only reviewed source files. Never read account state, cookie
        # records, environment settings, arbitrary paths, or runtime data.
        base = Path(__file__).resolve().parent.parent / "browser_cookie_helper"
        names = ("manifest.json", "popup.html", "popup.js", "cookie_records.mjs", "README.md")
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in names:
                path = base / name
                if not path.is_file() or path.is_symlink():
                    abort(503, "The browser cookie helper is not available in this deployment.")
                archive.writestr("msj-vinted-cookie-helper/" + name, path.read_bytes())
        payload.seek(0)
        response = send_file(
            payload, mimetype="application/zip", as_attachment=True,
            download_name="msj-vinted-cookie-helper.zip", max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/connections", methods=["GET", "POST"])
    def connections():
        import vinted_autobuy
        import vinted_buyer
        from finder_connections import SERVICE_TARGETS, SERVICES, gate

        autobuy_msj = vinted_autobuy.selected()
        selected = request.args.get("reconnect") or ("offers" if request.args.get("account") == "selling" else None)
        if selected is not None and selected not in SERVICE_TARGETS:
            abort(404)
        if request.method == "POST" and selected and request.args.get("reconnect"):
            role = SERVICE_TARGETS[selected][1]
            if request.form.get("action") not in {role + suffix for suffix in
                                                  ("_recheck", "_session_records", "_signin", "_code")}:
                abort(400)
        if request.method == "POST":
            try:
                action = request.form.get("action", "save")
                if selected and request.args.get("reconnect") and action in {role + "_signin", role + "_code"}:
                    import vinted_seller

                    account = vinted_seller if role == "seller" else vinted_buyer
                    if action.endswith("_signin"):
                        account.start_login("", request.form.get("password", ""), reconnect=True)
                        if account.settings()["reconnect_code"]:
                            flash("Enter the sign-in code Vinted sent you.", "success")
                            return redirect(url_for("connections", reconnect=selected), code=303)
                    else:
                        account.verify_code(request.form.get("code", "").strip(), reconnect=True)
                    flash("Vinted verified your MSJ account." if role == "seller" else
                          "Vinted verified your Home account." if autobuy_msj else
                          "Vinted verified your Autobuy account.", "success")
                    return redirect(url_for("connections"), code=303)
                if action == "save":
                    ebay_store.save_configuration(request.form)
                    flash(
                        "eBay connection details saved. They apply automatically.",
                        "success",
                    )
                elif action == "home_discovery":
                    import vinted_home_controls

                    vinted_home_controls.configure(request.form.get("home_enabled", ""))
                    flash("Home discovery setting saved.", "success")
                elif action == "home_sources":
                    import vinted_home_controls

                    vinted_home_controls.configure_sources(request.form.get("include_buying_home", "0"))
                    flash("Home feeds updated.", "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "home_rate":
                    import vinted_home_controls

                    vinted_home_controls.save_target(request.form.get("home_interval", ""))
                    flash("Home refresh target saved.", "success")
                elif action == "live_searches":
                    ebay_store.save_live_selection(request.form.getlist("live_search"))
                    flash(
                        "Live eBay selection saved. Newly selected searches first record existing results silently, then alert on new listings.",
                        "success",
                    )
                elif action == "vinted_rate":
                    resource_controls.save_rate(
                        request.form.get("request_rate", ""),
                        request.form.get("repeat_interval"),
                    )
                    flash(
                        "Vinted checking mode saved. It applies automatically to all searches.",
                        "success",
                    )
                elif action in ("test_vinted_photos", "test_ebay_photos"):
                    import asyncio

                    from telegram.error import TelegramError

                    import photo_cards

                    try:
                        flash(
                            asyncio.run(
                                photo_cards.test_controls(
                                    "vinted"
                                    if action == "test_vinted_photos"
                                    else "ebay"
                                )
                            ),
                            "success",
                        )
                    except TelegramError:
                        raise ValueError(
                            "Telegram could not confirm the photo test. Check the test message before retrying."
                        ) from None
                elif action == "buyer_check":
                    flash(vinted_buyer.check_signin(), "success")
                elif action == "buyer_recheck":
                    message = (vinted_buyer.check_saved_connection(solve_challenges=False)
                               if request.args.get("reconnect") else vinted_buyer.check_saved_connection())
                    flash(message, "success")
                elif action == "buyer_failed_checkout_check":
                    import vinted_failed_checkout_check

                    flash(vinted_failed_checkout_check.check(
                        request.form.get("buyer_item_id", ""),
                        request.form.get("buyer_attempt_updated", ""),
                    ), "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_telegram_review_latest":
                    import vinted_telegram_review

                    result = vinted_telegram_review.review_latest()
                    flash(
                        (
                            "Checkout reviewed. Review the exact item, delivery, payment method and total below. No payment was sent."
                            if result["outcome"] == "quoted"
                            else "Telegram checkout review stopped at "
                            + result["stage"]
                            + ". No payment was sent."
                        ),
                        "success" if result["outcome"] == "quoted" else "error",
                    )
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_telegram_reconcile":
                    import vinted_telegram_review

                    result = vinted_telegram_review.reconcile_selected()
                    flash(
                        "Preserved item status checked: "
                        + result["stage"]
                        + ". No checkout or payment was submitted.",
                        (
                            "success"
                            if result.get("listing_availability") == "available"
                            else "error"
                        ),
                    )
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_telegram_review_approve":
                    import vinted_telegram_review

                    vinted_telegram_review.approve(
                        request.form.get("buyer_review_item", ""),
                        int(request.form.get("buyer_review_maximum", "0")),
                    )
                    flash(
                        "This item and maximum total are approved. Tap Autobuy on this item's Telegram alert to submit payment. Other items remain blocked.",
                        "success",
                    )
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_listing_check":
                    import vinted_buying

                    flash(
                        vinted_buying.check_listing(
                            request.form.get("buyer_item_id", "")
                        ),
                        "success",
                    )
                elif action == "buyer_checkout_check":
                    import vinted_buying

                    flash(
                        vinted_buying.check_checkout(
                            request.form.get("buyer_checkout_url", "")
                        ),
                        "success",
                    )
                elif action == "buyer_checkout_prepare":
                    import vinted_buying

                    prepared = vinted_buying.check_checkout(
                        request.form.get("buyer_checkout_url", ""), prepare_test=True
                    )
                    session["buyer_test_quote"] = {
                        key: prepared[key]
                        for key in (
                            "token",
                            "title",
                            "item_id",
                            "item_price",
                            "total",
                            "pickup_name",
                            "payment_label",
                        )
                    }
                    flash(prepared["message"], "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_checkout_pay":
                    import vinted_buying

                    quoted = session.get("buyer_test_quote") or {}
                    token = request.form.get("buyer_test_quote", "")
                    if not token or token != quoted.get("token"):
                        raise ValueError("Prepare a fresh test checkout before buying.")
                    outcome = vinted_buying.buy_checkout_quote(token)
                    if outcome["state"] != "failed_before_payment":
                        session.pop("buyer_test_quote", None)
                    flash(
                        outcome["message"],
                        "success" if outcome["state"] == "paid" else "error",
                    )
                    return redirect(url_for("connections"), code=303)
                elif action in ("buyer_payment_failed", "buyer_payment_owned"):
                    import vinted_buying

                    if request.form.get("buyer_failed_confirm") != "yes":
                        raise ValueError(
                            "Confirm the result of this exact purchase before releasing its block."
                        )
                    decision = (
                        "miss"
                        if action == "buyer_payment_failed"
                        else request.form.get("buyer_purchase_decision", "")
                    )
                    outcome = vinted_buying.resolve_owned(
                        request.form.get("buyer_item_id", ""),
                        request.form.get("buyer_attempt_updated", ""),
                        decision,
                    )
                    flash(outcome["message"], "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_payment_check":
                    import vinted_buying

                    outcome = vinted_buying.check_payment(
                        request.form.get("buyer_item_id", "")
                    )
                    flash(
                        outcome["message"],
                        "success" if outcome["state"] == "paid" else "error",
                    )
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_switch_account":
                    reconnect.cancel_current()
                    raw_records = request.form.get("new_buyer_session_records", "").strip()
                    records = vinted_buyer.parse_browser_session_records(raw_records) if raw_records else None
                    flash(vinted_buyer.connect_separate_buyer(
                        request.form.get("new_buyer_username", ""),
                        cookie_records=records,
                        access_token=request.form.get("new_buyer_access_token", ""),
                        refresh_token=request.form.get("new_buyer_refresh_token", ""),
                    ), "success")
                    session.pop("buyer_test_quote", None)
                    return redirect(url_for("connections"), code=303)
                elif action == "seller_recheck":
                    import vinted_seller
                    if request.args.get("reconnect"):
                        vinted_seller.check_saved_connection(solve_challenges=False)
                    else:
                        vinted_seller.check_saved_connection()
                    flash("Vinted verified your saved MSJ account for Autobuy." if selected == "autobuy"
                          else "Vinted verified your saved selling account.", "success")
                    if request.args.get("reconnect"):
                        return redirect(url_for("connections"), code=303)
                    return redirect(url_for("connections", account="selling", _anchor="vinted-selling"), code=303)
                elif action == "seller_session_records":
                    import vinted_seller
                    records = vinted_buyer.parse_browser_session_records(request.form.get("seller_session_records", ""))
                    vinted_seller.link_browser_session_records(records)
                    flash("Vinted reconnected your MSJ account. Your Autobuy settings were kept." if autobuy_msj
                          else "Vinted verified and reconnected your existing selling account. Your buying account and buying settings were kept.", "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_session":
                    flash(
                        vinted_buyer.link_session(
                            request.form.get("buyer_access_token", ""),
                            request.form.get("buyer_refresh_token", ""),
                        ),
                        "success",
                    )
                elif action == "buyer_session_records":
                    records = vinted_buyer.parse_browser_session_records(
                        request.form.get("buyer_session_records", "")
                    )
                    flash(vinted_buyer.link_browser_session_records(records), "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_connection_notice_test":
                    import asyncio

                    from vinted_connection_notices import send_test

                    flash(asyncio.run(send_test()), "success")
                    return redirect(url_for("connections"), code=303)
                elif action == "buyer_login":
                    flash(
                        vinted_buyer.start_login(
                            request.form.get("buyer_email", "").strip(),
                            request.form.get("buyer_password", ""),
                        ),
                        "success",
                    )
                elif action == "buyer_verify":
                    flash(
                        vinted_buyer.verify_code(
                            request.form.get("buyer_code", "").strip()
                        ),
                        "success",
                    )
                elif action == "buyer_limits":
                    # A tab from before an account switch must never enable
                    # payment or overwrite card preferences on another account.
                    if request.form.get("autobuy_role", "buyer") != SERVICE_TARGETS["autobuy"][1]:
                        raise ValueError("The Autobuy account changed. Reload Connections and check the account before saving.")
                    vinted_autobuy.save_limits(request.form)
                    session.pop("buyer_test_quote", None)
                    flash(
                        "MSJ Autobuy settings saved." if autobuy_msj else
                        "Buyer settings saved. Tap Autobuy to purchase within the search's total budget, or its URL item-price limit plus fees and delivery when no total budget is saved.",
                        "success",
                    )
                elif action == "buyer_network":
                    vinted_buyer.save_network(request.form)
                    flash(
                        "Vinted connection settings saved privately. Check the buyer connection before enabling Autobuy again.",
                        "success",
                    )
                elif action == "buyer_proxy_check":
                    import vinted_network_check

                    result = vinted_network_check.check_proxy_transport()
                    flash(
                        vinted_network_check.proxy_transport_summary(result),
                        "success" if result["outcome"] == "verified" else "error",
                    )
                elif action == "buyer_network_check":
                    import vinted_network_check

                    result = vinted_network_check.check_connection()
                    flash(
                        vinted_network_check.summary(result),
                        "success" if result["outcome"] == "verified" else "error",
                    )
                elif action in ("buyer_alert_check", "buyer_alert_examples_check"):
                    import vinted_alert_check

                    result = (
                        vinted_alert_check.check_latest_alert(require_examples=True)
                        if action == "buyer_alert_examples_check"
                        else vinted_alert_check.check_latest_alert()
                    )
                    flash(
                        vinted_alert_check.summary(result),
                        "success" if result["outcome"] == "matched" else "error",
                    )
                elif action == "buyer_disconnect":
                    reconnect.cancel_current()
                    vinted_buyer.disconnect()
                    flash("Separate Home account disconnected. MSJ Autobuy settings were kept." if autobuy_msj
                          else "Vinted buyer disconnected. Autobuy is off.", "success")
                else:
                    from ebay_connections import test_connection

                    flash(test_connection(action), "success")
                if action in ("buyer_login", "buyer_session", "buyer_verify"):
                    # These actions return only after account verification or
                    # an explicit pending code. A concurrent saved-session
                    # check must not replace this attempt's own result.
                    needs_code = (
                        action == "buyer_login"
                        and vinted_buyer.settings()["pending_code"]
                    )
                    vinted_buyer.record_connection_result(
                        action,
                        "verification_code" if needs_code else "connected",
                        "sign_in" if needs_code else "identity",
                        401 if needs_code else 200,
                    )
                return redirect(
                    url_for("connections"),
                    code=(
                        303
                        if action
                        in (
                            "buyer_network",
                            "buyer_network_check",
                            "buyer_alert_check",
                            "buyer_alert_examples_check",
                        )
                        else 302
                    ),
                )
            except ValueError as exc:
                if action in (
                    "buyer_login",
                    "buyer_session",
                    "buyer_verify",
                ) and isinstance(exc, vinted_buyer.BuyerError):
                    vinted_buyer.record_connection_result(
                        action, exc.reason, exc.stage, exc.status
                    )
                if selected and request.args.get("reconnect") and getattr(exc, "reason", None) == "security_challenge":
                    flash("Vinted requires a check on its website. Complete it on Vinted, then use the Chrome option below.", "error")
                else:
                    flash(str(exc), "error")
                if selected and request.args.get("reconnect"):
                    return redirect(url_for("connections", reconnect=selected), code=303)
                if action == "seller_recheck":
                    return redirect(url_for("connections", account="selling", _anchor="vinted-selling"), code=303)
                if action.startswith(("buyer_", "seller_")):
                    # Refreshing an error page must never resubmit credentials.
                    return redirect(url_for("connections"), code=303)
        buyer_settings = vinted_buyer.settings()
        return render_template(
            "msj_connections.html",
            autobuy_msj=autobuy_msj,
            autobuy=vinted_autobuy.settings() if autobuy_msj else buyer_settings,
            connection_services=SERVICES,
            selected_service=selected,
            connection_targets=SERVICE_TARGETS,
            blocked_accounts=gate()[0],
            home_routing=__import__("home_routing_web").view_state(),
            home_pairing=session.pop("home_pairing", None),
            home_destination_pairing=session.pop("home_destination_pairing", None),
            home_discovery=__import__("vinted_home_controls").summary(),
            info=ebay_store.connection_summary(),
            resources=resource_controls.summary(),
            deletion=ebay_privacy.setup_values(),
            photo_controls=__import__("photo_cards").health_summary(),
            required_inpost=vinted_pickup_policy.required_point(),
            seller=__import__("vinted_seller").settings(),
            accounts_separate=__import__("vinted_accounts").separated(),
            buyer=buyer_settings,
            buyer_connection_result=vinted_buyer.public_connection_result(),
            buyer_auth_results=vinted_buyer.public_auth_results(),
            buying=__import__("vinted_buying").history(),
            checkout_test=session.get("buyer_test_quote"),
            telegram_review=__import__("vinted_telegram_review").public_review(),
            telegram_review_mode=__import__("vinted_telegram_review").restricted(),
        )

    @app.route("/folders", methods=["GET", "POST"])
    def folders():
        if request.method == "POST":
            try:
                action = request.form.get("action", "save")
                folder_id = request.form.get("folder_id") or None
                if action == "delete" and folder_id:
                    store.delete_folder(folder_id)
                    flash("Folder removed. Its searches are now unfiled.", "success")
                elif action == "save":
                    store.save_folder(request.form.get("name", ""), folder_id)
                    flash("Folder saved. Choose it when editing a search.", "success")
                else:
                    raise ValueError("Unknown folder action.")
                return redirect(url_for("folders"))
            except ValueError as exc:
                flash(str(exc), "error")
        return render_template("msj_folders.html", folders=store.list_folders())

    def find_filters(source):
        return {
            "q": source.get("q", "")[:100],
            "status": (
                source.get("status", "")
                if source.get("status", "") in store.FIND_STATUSES
                else ""
            ),
            "platform": (
                source.get("platform", "")
                if source.get("platform", "") in ("vinted", "ebay")
                else ""
            ),
            "folder": source.get("folder", "")[:20],
            "source": source.get("source", "") if source.get("source", "") in ("home","saved") else "",
            "page": min(100000, max(1, source.get("page", 1, type=int) or 1)),
        }

    @app.post("/search/<int:query_id>/preview-notification")
    def preview_notification(query_id):
        import asyncio

        from telegram.error import BadRequest, TelegramError

        from vinted_alerts import preview_and_enable

        if not search_settings.get_search(query_id):
            abort(404)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT value FROM delivery_runtime WHERE key='preview_at'"
            ).fetchone()
            if previous and previous[0] > time.time() - 30:
                flash("Please wait 30 seconds before sending another preview.", "error")
                return redirect(url_for("edit", query_id=query_id))
            conn.execute(
                "INSERT OR REPLACE INTO delivery_runtime VALUES ('preview_at', ?)",
                (time.time(),),
            )
        try:
            phone_mode = request.form.get("preview_mode")
            if phone_mode in (
                "rich_first",
                "native_then_rich",
                "native_album",
                "working_photo",
            ):
                preview = asyncio.run(
                    preview_and_enable(query_id, phone_mode=phone_mode)
                )
                flash(preview["phone_test"], "success")
                return redirect(url_for("edit", query_id=query_id))
            photo_first = request.form.get("preview_mode") == "photo_first"
            preview = asyncio.run(preview_and_enable(query_id, photo_first=photo_first))
            flash(
                (
                    "STANDARD PHOTO TEST sent. Press and hold its notification on your iPhone to check the listing picture. Your live alert layout is unchanged."
                    if photo_first
                    else "Telegram accepted the photo-notification preview with "
                    + str(preview["photo_count"])
                    + " listing photo(s). Separate listing and example panels, with readable notes, are now enabled for new Vinted alerts."
                ),
                "success",
            )
            if preview.get("gallery_state") not in ("ready", "catalogue"):
                flash(
                    "Vinted's full gallery is currently unavailable to the bot. This preview uses the available search photo.",
                    "error",
                )
        except ValueError as exc:
            flash(str(exc), "error")
        except TelegramError as exc:
            reason = (
                str(exc)[:200] if isinstance(exc, BadRequest) else type(exc).__name__
            )
            flash(
                "Telegram could not accept the new layout ("
                + reason
                + "). The current format is unchanged.",
                "error",
            )
        return redirect(url_for("edit", query_id=query_id))

    # Keep at least two of the four HTTP threads available for normal dashboard use.
    finds_watchers = threading.BoundedSemaphore(2)

    def home_marker_value(detail=False):
        with closing(search_settings.connection()) as conn:
            return home_activity.marker(conn, detail)

    @app.get("/vinted-home")
    def vinted_home_page():
        # Read the marker first so a concurrent new find can also wake this view.
        marker = home_marker_value(True)
        return render_template("msj_home_page.html", home_marker=marker, home_panel=home_activity.panel(True))

    @app.route("/vinted-home/comparison", methods=["GET", "POST"])
    def vinted_home_comparison():
        import vinted_home_comparison as comparison
        from finder_shortlist import buyer_comparison_picks

        if request.method == "POST":
            action = request.form.get("action")
            if action == "start":
                comparison.start()
            elif action == "stop":
                comparison.stop()
            else:
                abort(400)
            return redirect(url_for("vinted_home_comparison"))

        zone = ZoneInfo("Europe/London")

        def uk_time(value):
            return datetime.fromtimestamp(value, zone).strftime("%d %b at %H:%M") if value else None

        report = comparison.report()
        picks = buyer_comparison_picks(comparison.buyer_cards(limit=None, buyer_only=True))
        page_size = 24
        pages = max(1, (len(picks) + page_size - 1) // page_size)
        page = min(pages, max(1, request.args.get("page", 1, type=int)))
        offset = (page - 1) * page_size
        return render_template(
            "msj_home_comparison.html", report=report, picks=picks[offset:offset + page_size],
            page=page, pages=pages, total_picks=len(picks), uk_time=uk_time,
            sources={
                "seller": "MSJ Home", "buyer": "Buying account Home",
                **{name: data[0] for name, data in comparison.COHORTS.items()},
            },
        )

    @app.get("/vinted-home/updates")
    def vinted_home_updates():
        previous = request.args.get("after", "")
        if len(previous) != 24 or any(c not in "0123456789abcdef" for c in previous):
            abort(400)
        detail = request.args.get("detail") == "1"
        wait = finds_watchers.acquire(blocking=False)
        try:
            with closing(search_settings.connection()) as conn:
                end = time.monotonic() + (20 if wait else 0)
                while True:
                    current = home_activity.marker(conn, detail)
                    if current != previous:
                        break
                    left = end - time.monotonic()
                    if left <= 0:
                        return "", 204, {"Retry-After": "0" if wait else "2"}
                    time.sleep(min(.35, left))
        finally:
            if wait:
                finds_watchers.release()
        return {"marker": current, "html": render_template(
            "msj_home_results.html", home_panel=home_activity.panel(detail))}

    def find_cards(filters):
        rows, total = store.list_finds(
            filters["q"],
            filters["status"],
            filters["folder"],
            filters["page"],
            filters["platform"],
            filters["source"],
        )
        for row in rows:
            row["safe_photo"] = store.safe_photo_url(row["photo_url"])
            row["home_source"] = (
                "Home · photo match" if row["content"].startswith(("🏠 <b>Home photo match", "🏠 <b>Vinted Home · photo match"))
                else "Home feed" if row["content"].startswith("🏠") else "Saved search"
            )
            row["found_label"] = datetime.fromtimestamp(
                row["found_at"], ZoneInfo("Europe/London")
            ).strftime("%d %b · %H:%M")
            visible = (
                "item_id", "platform", "url", "safe_photo", "title", "user_status",
                "search_name", "currency", "price", "found_label", "status", "error",
                "attempts", "photo_status", "photo_attempts", "home_source",
            )
            row["card_key"] = hashlib.blake2s(
                json.dumps([row[k] for k in visible]).encode(), digest_size=8
            ).hexdigest()
        return rows, total

    @app.get("/finds")
    def finds():
        filters = find_filters(request.args)
        marker = ""
        if filters["page"] == 1:
            # Read the cursor first, so an insert during rendering is never missed.
            with closing(search_settings.connection()) as conn:
                marker = store.recent_finds_marker(conn)
        rows, total = find_cards(filters)
        return render_template(
            "msj_finds.html",
            rows=rows,
            total=total,
            marker=marker,
            filters=filters,
            folders=store.list_folders(),
            pages=max(1, (total + 35) // 36),
        )

    @app.get("/worth-a-look")
    def worth_a_look():
        from finder_shortlist import FILTERS, NOVEMBER_FILTERS, NOVEMBER_RESERVE, PREP_ALLOWANCE, review

        zone = ZoneInfo("Europe/London")
        historical = request.args.get("collection") == "november-picks"
        if historical:
            start = datetime(2026, 11, 22, tzinfo=zone)
            end = datetime(2026, 11, 28, tzinfo=zone)
            day = None
            day_label = "22–27 November 2026"
            filters = NOVEMBER_FILTERS
        else:
            today = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
            day = min(6, max(0, request.args.get("day", 0, type=int)))
            start = today - timedelta(days=day)
            end = start + timedelta(days=1)
            day_label = start.strftime("%a %d %b")
            filters = FILTERS
        selected = request.args.get("view", "all")
        if selected not in dict(filters):
            selected = "all"
        page = max(1, request.args.get("page", 1, type=int))
        with closing(search_settings.connection()) as conn:
            cards, counts, page, pages = review(
                conn, start.timestamp(), end.timestamp(), selected, page, historical=historical,
            )
        for card in cards:
            card["seen_label"] = datetime.fromtimestamp(card["seen"], zone).strftime(
                "%d %b · %H:%M" if historical else "%H:%M"
            )
        return render_template(
            "msj_worth_a_look.html", cards=cards, counts=counts, filters=filters, selected=selected,
            day=day, day_label=day_label, page=page, pages=pages,
            prep=NOVEMBER_RESERVE if historical else PREP_ALLOWANCE,
            collection="november-picks" if historical else None,
        )

    @app.get("/good-or-bad")
    def good_or_bad():
        import alert_taste
        from alert_images import safe_listing_photo
        from vinted_home_feed import item_url

        view = "skip" if request.args.get("view") == "skip" else "buy"
        with closing(search_settings.connection()) as conn, conn:
            cards, counts, told = alert_taste.page(conn, view)
            good, bad = alert_taste.lessons(conn)
        for card in cards:
            card["url"] = item_url(card["url"], card["item_id"])
            card["photo"] = safe_listing_photo(card["photo_url"])
        return render_template(
            "msj_good_or_bad.html", cards=cards, counts=counts, told=told, view=view,
            good=good, bad=bad, filtering=alert_taste.enabled(), ready=bool(alert_taste.guide()),
        )

    @app.post("/good-or-bad")
    def good_or_bad_answers():
        import alert_taste

        saved = 0
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for name, value in list(request.form.items())[:100]:
                if name.startswith("item-") and value in ("yes", "no"):
                    saved += alert_taste.answer(conn, name[5:], value == "yes")
        flash(f"Saved {saved} answer{'s' if saved != 1 else ''}. New alerts use them straight away."
              if saved else "Tap Yes or No on an item first.", "success" if saved else "error")
        view = "skip" if request.form.get("view") == "skip" else "buy"
        return redirect(url_for("good_or_bad", view=view))

    @app.get("/finds/updates")
    def find_updates():
        filters = find_filters(request.args)
        previous = request.args.get("after", "")
        if filters["page"] != 1 or len(previous) != 24 or any(
            c not in "0123456789abcdef" for c in previous
        ):
            abort(400)
        known = set(request.args.get("known", "")[:611].split(","))
        wait = finds_watchers.acquire(blocking=False)
        try:
            with closing(search_settings.connection()) as conn:
                deadline = time.monotonic() + (20 if wait else 0)
                while True:
                    current = store.recent_finds_marker(conn)
                    if current != previous:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return "", 204, {"Retry-After": "0" if wait else "2"}
                    time.sleep(min(0.20, remaining))
        finally:
            if wait:
                finds_watchers.release()
        rows, total = find_cards(filters)
        return {
            "cursor": current,
            "total": total,
            "order": [r["card_key"] for r in rows],
            "cards": {
                r["card_key"]: render_template("msj_find_card.html", row=r, filters=filters)
                for r in rows if r["card_key"] not in known
            },
            "footer": render_template(
                "msj_find_pages.html", rows=rows, filters=filters,
                pages=max(1, (total + 35) // 36),
            ),
        }

    @app.post("/finds/<item_id>/status")
    def find_status(item_id):
        try:
            store.set_find_status(item_id, request.form.get("new_status"))
            flash("Find updated.", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("finds", **find_filters(request.form)))

    @app.post("/search/<int:query_id>/<action>")
    def state(query_id, action):
        try:
            store.change_state(query_id, action, request.form.get("revision"))
            flash(
                {
                    "pause": "Search paused.",
                    "resume": "Search resumed. New listings will alert after the first check.",
                    "archive": "Search archived. Its history is preserved.",
                    "restore": "Search restored, ready to edit or resume.",
                }[action],
                "success",
            )
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("dashboard"))

    @app.get("/reference/<media_id>")
    def reference(media_id):
        media = store.get_media(media_id)
        if not media:
            abort(404)
        return send_file(io.BytesIO(media["image"]), mimetype="image/jpeg")

    @app.errorhandler(413)
    def too_large(error):
        if (request.endpoint or "").startswith("vinted_reconnect."):
            return {
                "state": "stopped",
                "message": "This private browser input is too large.",
            }, 413
        return (
            render_template(
                "msj_error.html",
                message="That upload is too large. Choose up to eight photos, each smaller than 8 MB.",
            ),
            413,
        )

    @app.errorhandler(400)
    @app.errorhandler(429)
    def request_error(error):
        if (request.endpoint or "").startswith("vinted_reconnect."):
            return {"state": "stopped", "message": error.description}, error.code
        return render_template("msj_error.html", message=error.description), error.code

    from research_trial_bridge import install as install_research_trial

    install_research_trial(app)
    from home_routing_web import install as install_home_routing
    install_home_routing(app)
    return app


def web_ui_process():
    import signal

    from waitress import serve

    from vinted_reconnect_browser import MANAGER

    def stop_dashboard(_signum, _frame):
        MANAGER.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_dashboard)
    signal.signal(signal.SIGINT, stop_dashboard)

    try:
        serve(
            create_app(),
            host="0.0.0.0",
            port=8000,
            threads=4,
            max_request_body_size=65 * 1024 * 1024,
        )
    finally:
        MANAGER.shutdown()


